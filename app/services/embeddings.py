import asyncio
import logging
import re
import time

import httpx
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.exc import DBAPIError, OperationalError

from app.core.safe_error import describe_exception
from app.models.database import Document, DocumentChunk
from app.services.ai_config import config_host_key, get_embed_config
from app.services.ai_inflight import track_ai_call_async
from app.services.ai_run_index import record_run
from app.services.content_text import condense_image_descriptions
from app.services.model_gate import model_gate
from app.services.request_slots import request_slot, request_slot_async

logger = logging.getLogger(__name__)

# Longest text sent to the embedding model in one request. Chunks longer than
# this are split (never truncated: the tail of a long section must stay
# searchable). Kept well under the ~4000 chars at which Ollama 0.40's
# qwen3-embedding runner was seen to crash ("EOF" / segfault), and far below
# the models' context windows (nomic-embed-text:v1.5: 8192 tokens, ~3
# chars/token for German legal text).
_CHUNK_EMBED_MAX_CHARS = 3000

# A provider that rejects a chunk (400) or fails on it (500) is retried once
# with the chunk split in half, after a pause long enough for a crashed
# runner to restart. Splitting stops below this size.
_SPLIT_RETRY_STATUSES = frozenset({400, 500})
_SPLIT_RETRY_DELAY_SECONDS = 3.0
_SPLIT_RETRY_MIN_CHARS = 400

# A document's matching passage may not be its only high-ranked chunk, and
# several chunks from the same document can appear before a different
# document's best chunk — oversample so grouping/deduping by document still
# yields k distinct documents.
_CHUNK_RETRIEVAL_OVERSAMPLE = 5

from app.services.ai_provider import embed_provider, is_external_endpoint


def _split_text(text: str, limit: int) -> list[str]:
    """Split ``text`` into pieces of at most ``limit`` chars, concatenating back
    to the original (modulo whitespace-only pieces, which are dropped).

    Cuts at the last paragraph break, line break, sentence end or space in the
    back half of the window, so a cut rarely lands mid-sentence; falls back to a
    hard cut for unbroken text.
    """
    pieces: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        floor = limit // 2
        cut = limit
        for sep in ("\n\n", "\n", ". ", " "):
            idx = window.rfind(sep)
            if idx >= floor:
                cut = idx + len(sep)
                break
        pieces.append(rest[:cut])
        rest = rest[cut:]
    pieces.append(rest)
    return [p for p in pieces if p.strip()]


def _chunks_to_embed(doc) -> list[str]:
    """Return the chunk texts to embed for `doc`, each at most
    _CHUNK_EMBED_MAX_CHARS (longer chunks are split, not truncated).

    Falls back to fixed-size windows over doc.content when the document has
    no chunk metadata (e.g. an extraction path that doesn't populate
    doc.meta['chunks']), so passage-level retrieval still works.
    """
    raw_chunks = doc.meta.get("chunks", []) if doc.meta else []
    texts: list[str] = []
    for chunk in raw_chunks:
        t = condense_image_descriptions(chunk.get("text") or "").strip()
        if t:
            texts.extend(_split_text(t, _CHUNK_EMBED_MAX_CHARS))

    if not texts:
        texts = _split_text(doc.content or "", _CHUNK_EMBED_MAX_CHARS)

    return texts


async def _post_embedding(text: str, cfg, label: str) -> list[float]:
    """One embedding request. Raises httpx.HTTPStatusError on a provider error
    and ValueError on a missing or wrongly-sized vector."""
    async with track_ai_call_async(label):
        # The embedding host's request limit, in place like the chat tasks;
        # provider detection probes the same host, so it counts too.
        async with (
            request_slot_async(config_host_key(cfg), role="embed", label=label),
            httpx.AsyncClient(timeout=60.0) as client,
        ):
            params = await embed_provider.get_embedding_params(cfg.embed_model, text)
            response = await client.post(
                params["url"], json=params["json"], headers=params["headers"]
            )
            response.raise_for_status()
            data = response.json()

    embedding = None
    if "embedding" in data:
        embedding = data["embedding"]
    elif "data" in data and isinstance(data["data"], list) and len(data["data"]) > 0:
        embedding = data["data"][0].get("embedding")

    if not embedding:
        raise ValueError(f"Embedding provider returned no vector for {label}")
    if len(embedding) != cfg.embed_dim:
        raise ValueError(
            f"Embedding dim mismatch for {label}: provider "
            f"returned {len(embedding)}, config embed_dim={cfg.embed_dim}. "
            "Check AI_EMBED_DIM matches the embedding model."
        )
    return embedding


def _split_in_half(text: str) -> list[str]:
    return _split_text(text, max(1, (len(text) + 1) // 2))


async def _embed_resilient(
    text: str, cfg, label: str, *, may_split: bool = True
) -> list[tuple[str, list[float]]]:
    """Embed ``text``; if the provider rejects or chokes on it, retry once as
    two halves. Returns (text, vector) pairs covering the whole input.

    An embedding runner that dies on a long or odd chunk answers 400/500 for a
    few seconds while it restarts; halving the input both shrinks the trigger
    and keeps every part of the chunk searchable.
    """
    try:
        return [(text, await _post_embedding(text, cfg, label))]
    except httpx.HTTPStatusError as exc:
        if (
            not may_split
            or exc.response.status_code not in _SPLIT_RETRY_STATUSES
            or len(text) < 2 * _SPLIT_RETRY_MIN_CHARS
        ):
            raise
        logger.warning(
            "%s: provider answered %d for a %d-char chunk — retrying as halves",
            label,
            exc.response.status_code,
            len(text),
        )
    await asyncio.sleep(_SPLIT_RETRY_DELAY_SECONDS)
    out: list[tuple[str, list[float]]] = []
    for part_no, part in enumerate(_split_in_half(text)):
        out.extend(
            await _embed_resilient(
                part, cfg, f"{label}:part:{part_no}", may_split=False
            )
        )
    return out


async def _embed_document_chunks(doc: Document, db, cfg) -> int:
    """Embed and store every chunk for `doc`. Returns the number of chunks written.

    Idempotent: clears any existing chunk rows for this document first, so
    re-embedding on retry/re-ingestion never hits a UNIQUE conflict or leaves
    stale rows behind. This function itself only commits once, after every
    chunk succeeds — but that guarantee only holds if the caller rolls back
    the session on any exception raised here. Without that, this doc's
    pending DELETE (and any doc processed after it, sharing the same open
    transaction) can be silently flushed by a *later* doc's successful
    commit in the same loop, wiping this doc's chunks with no replacement.
    """
    texts = _chunks_to_embed(doc)
    if not texts:
        return 0

    db.query(DocumentChunk).filter(DocumentChunk.document_id == doc.id).delete()

    written = 0
    with model_gate("embed", host=config_host_key(cfg), label=f"embed:doc:{doc.id}"):
        for idx, chunk_text in enumerate(texts):
            for part_text, embedding in await _embed_resilient(
                chunk_text, cfg, f"embed:doc:{doc.id}:chunk:{idx}"
            ):
                db.add(
                    DocumentChunk(
                        document_id=doc.id,
                        chunk_index=written,
                        text=part_text,
                        embedding=embedding,
                    )
                )
                written += 1

    db.commit()
    return written


async def generate_embedding(doc_id: int):
    """Generate and store chunk-level embeddings for a document.

    Raises on any failure (network error, JSON parse, dim mismatch, no vector) —
    the caller (`generate_embedding_task`) catches and marks the stage failed.
    Silent failure here was previously masking docs that never got an embedding
    written but were still flagged COMPLETED, so search would miss them.
    """
    from app.config import SessionLocal

    db = SessionLocal()
    # Only recorded once a provider call is actually attempted — a doc with
    # no content (early return below) never called a model, so nothing to log.
    attempted = False
    run_started = time.perf_counter()
    run_status = "error"
    run_error: str | None = None
    resp_len = 0
    cfg = None
    doc = None
    ptype = None
    try:
        embed_provider.reload_from_db(db)
        cfg = get_embed_config(db)
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if not doc or not doc.content or doc.content.startswith("Conversion failed:"):
            return

        attempted = True
        ptype = await embed_provider.get_type()
        written = await _embed_document_chunks(doc, db, cfg)
        resp_len = written
        run_status = "ok"
    except Exception as exc:
        # A failed flush leaves the session unusable until rolled back; the
        # `finally` below still reads `doc`.
        db.rollback()
        if isinstance(exc, DBAPIError):
            # str(exc) embeds the whole statement and every bound vector;
            # the driver's message is the part worth surfacing.
            run_error = str(exc.orig)
            raise RuntimeError(run_error) from exc
        else:
            run_error = str(exc)
            raise
    finally:
        if attempted and cfg is not None:
            record_run(
                kind="doc",
                scope_id=str(doc_id),
                stage="embed",
                doc_id=doc_id,
                batch_id=doc.ingest_batch_id if doc else None,
                case_id=doc.case_id if doc else None,
                model=cfg.embed_model,
                # ptype is only None if get_type() raised before assigning it
                # (attempted=True is set first) — fall back to the configured
                # provider string so the run is still logged.
                provider=ptype.value if ptype is not None else cfg.provider,
                duration_ms=int((time.perf_counter() - run_started) * 1000),
                response_len=resp_len,
                status=run_status,
                error=run_error[:200] if run_error else None,
                external=is_external_endpoint(cfg.base_url),
            )
        db.close()


def embed_query(query_text: str, db) -> list[float] | None:
    """Embed a search query; ``None`` when empty, the provider is down or the
    vector width does not match the index. Unexpected errors propagate."""
    from app.core.async_utils import run_async

    if not query_text:
        return None
    try:
        embed_provider.reload_from_db(db)
        cfg = get_embed_config(db)
        # A person waits for the answer: counted, never waits for a slot.
        with (
            request_slot(
                config_host_key(cfg),
                role="embed",
                interactive=True,
                label="embed:query",
            ),
            httpx.Client(timeout=10.0) as client,
        ):
            params = run_async(
                embed_provider.get_embedding_params(cfg.embed_model, query_text)
            )
            resp = client.post(
                params["url"], json=params["json"], headers=params["headers"]
            )
            resp.raise_for_status()
            data = resp.json()
        embedding = data.get("embedding") or (
            data.get("data", [{}])[0].get("embedding") if data.get("data") else None
        )
        if not embedding or len(embedding) != cfg.embed_dim:
            return None
        return embedding
    except (httpx.HTTPError, RuntimeError, OperationalError) as e:
        # RuntimeError: detect_provider / get_embedding_params raise this when
        # no AI endpoint responds — see ai_provider.py.
        logger.warning("embed_query unavailable: %s", describe_exception(e))
        return None


def knn_chunks(
    db, embedding: list[float], *, k: int, document_filter=None
) -> list[dict]:
    """Up to `k` chunk hits nearest to `embedding`, closest first.

    ``document_filter`` is an SQL condition on ``Document`` (e.g. the rows a
    caller may see); hits of other documents are never returned.

    Each hit is {chunk_id, document_id, chunk_index, text, distance}. ``[]``
    on a pgvector query failure.
    """
    try:
        distance = DocumentChunk.embedding.l2_distance(embedding)
        query = db.query(
            DocumentChunk.id,
            DocumentChunk.document_id,
            DocumentChunk.chunk_index,
            DocumentChunk.text,
            distance.label("distance"),
        ).filter(DocumentChunk.embedding.isnot(None))
        if document_filter is not None:
            query = query.join(
                Document, Document.id == DocumentChunk.document_id
            ).filter(document_filter)
        rows = query.order_by(distance).limit(k).all()
    except OperationalError as e:
        logger.warning("knn_chunks unavailable: %s", describe_exception(e))
        return []
    return [
        {
            "chunk_id": row.id,
            "document_id": row.document_id,
            "chunk_index": row.chunk_index,
            "text": row.text,
            "distance": row.distance,
        }
        for row in rows
    ]


def nearest_chunks(query_text: str, db, *, k: int) -> list[dict]:
    """Return up to `k` chunk hits ranked by vector similarity, closest first.

    Each hit is {chunk_id, document_id, chunk_index, text, distance}.
    Synchronous, best-effort: returns ``[]`` on provider-down or a pgvector
    query failure so callers can fall back gracefully. Dim-mismatch and
    empty-result are handled by explicit early returns, not this fallback.
    Any other exception is an unexpected bug and propagates.
    """
    embedding = embed_query(query_text, db)
    if embedding is None:
        return []
    return knn_chunks(db, embedding, k=k)


def nearest_document_ids(query_text: str, db, *, k: int) -> list[int]:
    """Return up to `k` document_ids ranked by their best-matching chunk,
    closest first (deduped — a document may own several high-ranked chunks).

    Synchronous, best-effort: returns ``[]`` on any failure. Mirrors the
    embed+pgvector KNN pattern in ``SearchService._semantic_document_ids``;
    lives here so the document-vector KNN has one home.
    """
    hits = nearest_chunks(query_text, db, k=k * _CHUNK_RETRIEVAL_OVERSAMPLE)
    seen: set[int] = set()
    ordered: list[int] = []
    for hit in hits:
        doc_id = hit["document_id"]
        if doc_id in seen:
            continue
        seen.add(doc_id)
        ordered.append(doc_id)
        if len(ordered) >= k:
            break
    return ordered


_REINDEX_BATCH_SIZE = 50


async def reindex_all_docs(db, progress_cb=None) -> dict:
    """Regenerate chunk embeddings for all documents. Returns {total, reindexed, failed}.

    Paginated in batches of _REINDEX_BATCH_SIZE so a corpus of N thousand
    documents doesn't all sit in Python memory at once. Each doc still
    commits independently (idempotent re-embed: existing chunk rows for the
    doc are cleared before the new ones are written).

    progress_cb(reindexed: int, failed: int) is called at each batch
    boundary; the Celery wrapper uses this to update UserSettings so the
    HTMX polling UI advances. Best-effort: callback exceptions are
    swallowed so a transient DB hiccup doesn't kill the reindex.
    """
    # The user typically triggers reindex right after changing the embedding
    # model in settings — reload the provider config from DB so we use the
    # new model, not whatever was bound at app boot.
    embed_provider.reload_from_db(db)

    cfg = get_embed_config(db)

    base_query = db.query(Document).filter(Document.content.isnot(None))
    total = base_query.count()
    reindexed = 0
    failed = 0

    offset = 0
    while offset < total:
        batch = (
            base_query.order_by(Document.id)
            .limit(_REINDEX_BATCH_SIZE)
            .offset(offset)
            .all()
        )
        if not batch:
            break
        for doc in batch:
            try:
                if not doc.content or doc.content.startswith("Conversion failed:"):
                    continue
                written = await _embed_document_chunks(doc, db, cfg)
                if written:
                    reindexed += 1
                else:
                    failed += 1
            except SoftTimeLimitExceeded:
                # An Exception subclass — must come before the generic branch
                # below, or a soft time limit would be swallowed as an
                # ordinary per-doc failure instead of stopping the task so
                # Celery's hard limit doesn't kill it mid-write.
                raise
            except Exception as e:
                logger.warning(
                    f"Reindex failed for doc {doc.id}: {describe_exception(e)}"
                )
                # _embed_document_chunks's DELETE-then-add-then-commit for
                # this doc may be mid-transaction when it raised — without
                # rolling back, that orphaned DELETE stays pending and gets
                # silently flushed by whichever later doc in this batch next
                # commits successfully, wiping this doc's chunks with no
                # replacement. A real DB-level error would also otherwise
                # poison the session for every doc processed after it.
                db.rollback()
                failed += 1
        offset += _REINDEX_BATCH_SIZE
        logger.info(
            f"reindex_all_docs: {min(offset, total)}/{total} processed "
            f"({reindexed} ok, {failed} failed)"
        )
        if progress_cb is not None:
            try:
                progress_cb(reindexed=reindexed, failed=failed)
            except Exception as cb_err:
                logger.debug(
                    f"reindex progress_cb failed (continuing): {describe_exception(cb_err)}"
                )

    return {"total": total, "reindexed": reindexed, "failed": failed}


_VECTOR_DIM_RE = re.compile(r"vector\((\d+)\)", re.IGNORECASE)


def verify_embedding_dim(db, expected_dim: int) -> tuple[bool, int | None]:
    """Read document_chunks.embedding's declared pgvector dimension and compare
    it to expected_dim.

    Returns (matches, actual_dim). actual_dim is None if the column can't be
    introspected (e.g. table missing). Used by the lifespan startup hook to
    catch a stale AI_EMBED_DIM/embed model: a pgvector column can only change
    dimension once it's empty (see app/api/v1/settings_ai.py rebuild_index),
    so a mismatch here means every embedding write is about to fail the
    per-write dim guard until Settings → Rebuild Index runs.
    """
    from sqlalchemy import text

    row = db.execute(
        text(
            "SELECT format_type(a.atttypid, a.atttypmod) "
            "FROM pg_attribute a "
            "WHERE a.attrelid = 'document_chunks'::regclass "
            "AND a.attname = 'embedding' AND NOT a.attisdropped"
        )
    ).fetchone()
    if not row or not row[0]:
        return False, None
    match = _VECTOR_DIM_RE.search(row[0])
    if not match:
        return False, None
    actual = int(match.group(1))
    return actual == expected_dim, actual
