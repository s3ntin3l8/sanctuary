from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.config import AI_EMBED_DIM
from app.models.database import Document, DocumentChunk
from app.services.embeddings import (
    _CHUNK_EMBED_MAX_CHARS,
    _chunks_to_embed,
    _split_text,
    generate_embedding,
    nearest_chunks,
    nearest_document_ids,
)


def test_chunks_to_embed_uses_doc_meta_chunks():
    doc = MagicMock()
    doc.meta = {"chunks": [{"text": "  first section  "}, {"text": "second section"}]}
    doc.content = "unused when chunks are present"
    assert _chunks_to_embed(doc) == ["first section", "second section"]


def test_chunks_to_embed_condenses_image_descriptions():
    doc = MagicMock()
    doc.meta = {
        "chunks": [
            {"text": "![Crest]()A heraldic crest."},
            {"text": "![Eingang 28.08.2026]()Red stamp.\nBeschluss"},
        ]
    }
    doc.content = ""
    assert _chunks_to_embed(doc) == ["[Bild: Eingang 28.08.2026]\nBeschluss"]


def test_chunks_to_embed_skips_blank_chunks():
    doc = MagicMock()
    doc.meta = {"chunks": [{"text": "   "}, {"text": "real text"}]}
    doc.content = ""
    assert _chunks_to_embed(doc) == ["real text"]


def test_chunks_to_embed_falls_back_to_content_windows_when_no_chunks():
    doc = MagicMock()
    doc.meta = None
    doc.content = "x" * 9000
    chunks = _chunks_to_embed(doc)
    assert len(chunks) == 3  # 9000 chars / 4000-char windows
    assert sum(len(c) for c in chunks) == 9000


def _mock_embedding_response(embedding: list[float]):
    resp = MagicMock()
    resp.json.return_value = {"embedding": embedding}
    resp.raise_for_status = MagicMock()
    return resp


@pytest.mark.asyncio
@pytest.mark.unit
async def test_generate_embedding_success(db_session, sample_document):
    mock_embedding = [0.1] * AI_EMBED_DIM

    with (
        patch(
            "httpx.AsyncClient.post",
            new_callable=AsyncMock,
            return_value=_mock_embedding_response(mock_embedding),
        ),
        patch("app.config.SessionLocal", lambda: db_session),
    ):
        await generate_embedding(sample_document.id)

    chunks = (
        db_session.query(DocumentChunk)
        .filter(DocumentChunk.document_id == sample_document.id)
        .all()
    )
    assert len(chunks) == 1
    assert chunks[0].text == sample_document.content
    assert chunks[0].embedding is not None
    assert len(chunks[0].embedding) == AI_EMBED_DIM


@pytest.mark.asyncio
@pytest.mark.unit
async def test_generate_embedding_wrong_dim_raises(db_session, sample_document):
    """Embeddings with wrong dimension raise so the task can mark FAILED,
    and nothing is left committed for this document."""
    mock_embedding = [0.1] * 3  # wrong dim

    with (
        patch(
            "httpx.AsyncClient.post",
            new_callable=AsyncMock,
            return_value=_mock_embedding_response(mock_embedding),
        ),
        patch("app.config.SessionLocal", lambda: db_session),
    ):
        with pytest.raises(ValueError, match="dim mismatch"):
            await generate_embedding(sample_document.id)

    chunks = (
        db_session.query(DocumentChunk)
        .filter(DocumentChunk.document_id == sample_document.id)
        .all()
    )
    assert chunks == []


@pytest.mark.asyncio
@pytest.mark.unit
async def test_generate_embedding_failure_propagates(db_session, sample_document):
    """Provider failures propagate so the task can mark FAILED and retry."""
    with (
        patch(
            "httpx.AsyncClient.post",
            new_callable=AsyncMock,
            side_effect=Exception("Ollama offline"),
        ),
        patch("app.config.SessionLocal", lambda: db_session),
    ):
        with pytest.raises(Exception, match="Ollama offline"):
            await generate_embedding(sample_document.id)

    chunks = (
        db_session.query(DocumentChunk)
        .filter(DocumentChunk.document_id == sample_document.id)
        .all()
    )
    assert chunks == []


@pytest.mark.asyncio
@pytest.mark.unit
async def test_generate_embedding_is_idempotent_on_retry(db_session, sample_document):
    """Re-running generate_embedding for a doc that already has chunks must
    not leave duplicate/orphaned rows behind — the code clears existing
    chunk rows for the doc before re-embedding.
    """
    mock_embedding = [0.1] * AI_EMBED_DIM

    with (
        patch(
            "httpx.AsyncClient.post",
            new_callable=AsyncMock,
            return_value=_mock_embedding_response(mock_embedding),
        ),
        patch("app.config.SessionLocal", lambda: db_session),
    ):
        await generate_embedding(sample_document.id)
        await generate_embedding(sample_document.id)

    chunks = (
        db_session.query(DocumentChunk)
        .filter(DocumentChunk.document_id == sample_document.id)
        .all()
    )
    assert len(chunks) == 1  # not 2 — no duplicate chunk rows
    assert chunks[0].embedding is not None


@pytest.mark.unit
def test_nearest_chunks_empty_query_short_circuits(db_session):
    """No query text → no provider call, empty result."""
    with patch(
        "app.services.ai_provider.embed_provider.get_embedding_params",
        new_callable=AsyncMock,
    ) as mock_params:
        assert nearest_chunks("", db_session, k=5) == []
    mock_params.assert_not_called()


@pytest.mark.unit
def test_nearest_document_ids_empty_query_short_circuits(db_session):
    """No query text → no provider call, empty result."""
    with patch(
        "app.services.ai_provider.embed_provider.get_embedding_params",
        new_callable=AsyncMock,
    ) as mock_params:
        assert nearest_document_ids("", db_session, k=5) == []
    mock_params.assert_not_called()


@pytest.mark.unit
def test_nearest_document_ids_returns_match(db_session, sample_case):
    """Success path: embed the query, pgvector KNN returns the doc owning the
    chunk whose stored vector is identical (distance 0)."""
    doc = Document(title="Vektor", content="x", case_id=sample_case.id)
    db_session.add(doc)
    db_session.commit()
    db_session.refresh(doc)

    vec = [0.1] * AI_EMBED_DIM
    chunk = DocumentChunk(document_id=doc.id, chunk_index=0, text="x", embedding=vec)
    db_session.add(chunk)
    db_session.commit()

    resp = MagicMock()
    resp.json.return_value = {"embedding": vec}
    resp.raise_for_status = MagicMock()

    with (
        patch(
            "app.services.ai_provider.embed_provider.get_embedding_params",
            new_callable=AsyncMock,
            return_value={"url": "http://x", "json": {}, "headers": {}},
        ),
        patch("httpx.Client.post", return_value=resp),
    ):
        ids = nearest_document_ids("anything", db_session, k=5)

    assert doc.id in ids


@pytest.mark.unit
def test_nearest_document_ids_dedupes_multiple_chunk_hits_from_same_doc(
    db_session, sample_case
):
    """A document with several matching chunks appears once in the ranked
    document id list, not once per chunk."""
    doc = Document(title="Multi-chunk", content="x", case_id=sample_case.id)
    db_session.add(doc)
    db_session.commit()
    db_session.refresh(doc)

    vec = [0.1] * AI_EMBED_DIM
    for idx in range(3):
        chunk = DocumentChunk(
            document_id=doc.id, chunk_index=idx, text=f"chunk {idx}", embedding=vec
        )
        db_session.add(chunk)
    db_session.commit()

    resp = MagicMock()
    resp.json.return_value = {"embedding": vec}
    resp.raise_for_status = MagicMock()

    with (
        patch(
            "app.services.ai_provider.embed_provider.get_embedding_params",
            new_callable=AsyncMock,
            return_value={"url": "http://x", "json": {}, "headers": {}},
        ),
        patch("httpx.Client.post", return_value=resp),
    ):
        ids = nearest_document_ids("anything", db_session, k=5)

    assert ids.count(doc.id) == 1


@pytest.mark.unit
def test_nearest_chunks_propagates_unexpected_exception(db_session):
    """The narrowed except in nearest_chunks only degrades on provider-down
    (httpx.HTTPError / RuntimeError) or a pgvector OperationalError. An
    unrelated bug must propagate instead of silently returning []."""
    with patch(
        "app.services.ai_provider.embed_provider.get_embedding_params",
        new_callable=AsyncMock,
        side_effect=TypeError("simulated unexpected bug"),
    ):
        with pytest.raises(TypeError, match="simulated unexpected bug"):
            nearest_chunks("anything", db_session, k=5)


@pytest.mark.unit
def test_nearest_document_ids_dim_mismatch_returns_empty(db_session):
    """A wrong-dimension embedding is rejected (never reaches the vector query)."""
    resp = MagicMock()
    resp.json.return_value = {"embedding": [0.1, 0.2, 0.3]}  # wrong dim
    resp.raise_for_status = MagicMock()

    with (
        patch(
            "app.services.ai_provider.embed_provider.get_embedding_params",
            new_callable=AsyncMock,
            return_value={"url": "http://x", "json": {}, "headers": {}},
        ),
        patch("httpx.Client.post", return_value=resp),
    ):
        assert nearest_document_ids("anything", db_session, k=5) == []


@pytest.mark.asyncio
@pytest.mark.unit
async def test_generate_embedding_no_doc(db_session):
    with (
        patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post,
        patch("app.config.SessionLocal") as mock_session_local,
    ):
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = None
        mock_session_local.return_value = mock_db

        await generate_embedding(9999)

    mock_post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.unit
async def test_reindex_all_docs_failure_does_not_wipe_a_later_success(
    db_session, sample_case
):
    """Regression: reindex_all_docs previously had no db.rollback() on a
    per-doc failure. _embed_document_chunks issues a bulk DELETE of the
    doc's existing chunks *before* attempting to write new ones — if that
    doc's embed call then fails, the DELETE stays pending in the open
    transaction. Without a rollback, the next doc's successful commit
    flushes the whole transaction, including the failed doc's orphaned
    DELETE — silently wiping its pre-existing chunks even though its own
    reindex was reported as failed.

    A test that only checks the returned `failed` count would pass with or
    without the fix; this asserts doc A's original chunk survives.
    """
    from app.config import AI_EMBED_DIM
    from app.services.embeddings import reindex_all_docs

    doc_a = Document(title="A", content="content a", case_id=sample_case.id)
    doc_b = Document(title="B", content="content b", case_id=sample_case.id)
    db_session.add_all([doc_a, doc_b])
    db_session.commit()
    db_session.refresh(doc_a)
    db_session.refresh(doc_b)
    assert doc_a.id < doc_b.id  # reindex processes in Document.id order

    preexisting_chunk = DocumentChunk(
        document_id=doc_a.id,
        chunk_index=0,
        text="doc a's original chunk",
        embedding=[0.1] * AI_EMBED_DIM,
    )
    db_session.add(preexisting_chunk)
    db_session.commit()

    call_count = {"n": 0}

    async def _post_side_effect(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            # doc A's only chunk — fail it.
            raise httpx.HTTPStatusError(
                "boom", request=MagicMock(), response=MagicMock()
            )
        # doc B's chunk — succeed.
        return _mock_embedding_response([0.2] * AI_EMBED_DIM)

    with (
        patch("httpx.AsyncClient.post", side_effect=_post_side_effect),
        patch("app.config.SessionLocal", lambda: db_session),
    ):
        result = await reindex_all_docs(db_session)

    assert result["failed"] == 1
    assert result["reindexed"] == 1

    db_session.expire_all()
    remaining_a = (
        db_session.query(DocumentChunk)
        .filter(DocumentChunk.document_id == doc_a.id)
        .all()
    )
    assert len(remaining_a) == 1, (
        "doc A's pre-existing chunk was wiped by doc B's later commit"
    )
    assert remaining_a[0].text == "doc a's original chunk"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_reindex_all_docs_does_not_swallow_soft_time_limit(
    db_session, sample_case
):
    """A soft time limit must stop the task, not count as one failed doc."""
    from celery.exceptions import SoftTimeLimitExceeded

    from app.services.embeddings import reindex_all_docs

    db_session.add(Document(title="A", content="content a", case_id=sample_case.id))
    db_session.commit()

    with (
        patch(
            "app.services.embeddings._embed_document_chunks",
            side_effect=SoftTimeLimitExceeded(),
        ),
        patch("app.config.SessionLocal", lambda: db_session),
        pytest.raises(SoftTimeLimitExceeded),
    ):
        await reindex_all_docs(db_session)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_multi_chunk_embed_after_column_resized_to_other_dim(
    db_session, sample_case
):
    """Regression: the ORM type used to bake in AI_EMBED_DIM, so SQLAlchemy's
    batched multi-row INSERT cast every vector to vector(AI_EMBED_DIM) —
    "expected 768 dimensions, not 1024" for any doc with 2+ chunks once
    Rebuild Index had resized the column to the real model's width. The
    column's own declared width is the only one that may matter."""
    from sqlalchemy import text

    new_dim = AI_EMBED_DIM + 256
    tables = ("document_chunks", "claims")

    def _resize(dim: int) -> None:
        db_session.execute(text("DELETE FROM document_chunks"))
        db_session.execute(text("UPDATE claims SET embedding = NULL"))
        for table in tables:
            db_session.execute(
                text(f"ALTER TABLE {table} ALTER COLUMN embedding TYPE vector({dim})")
            )
        db_session.commit()

    doc = Document(
        title="multi",
        content="x",
        case_id=sample_case.id,
        meta={"chunks": [{"text": "first"}, {"text": "second"}]},
    )
    db_session.add(doc)
    db_session.commit()

    _resize(new_dim)
    try:
        cfg = MagicMock(
            embed_dim=new_dim,
            embed_model="m",
            base_url="http://localhost:11434",
            host_name="",
        )
        with (
            patch(
                "app.services.embeddings.embed_provider.get_embedding_params",
                new=AsyncMock(return_value={"url": "x", "json": {}, "headers": {}}),
            ),
            patch(
                "httpx.AsyncClient.post",
                new=AsyncMock(return_value=_mock_embedding_response([0.1] * new_dim)),
            ),
        ):
            from app.services.embeddings import _embed_document_chunks

            written = await _embed_document_chunks(doc, db_session, cfg)
        assert written == 2
        assert (
            db_session.query(DocumentChunk)
            .filter(DocumentChunk.document_id == doc.id)
            .count()
            == 2
        )
    finally:
        db_session.rollback()
        _resize(AI_EMBED_DIM)


@pytest.mark.unit
def test_reindex_task_persists_done_with_nothing_to_embed(db_session):
    """Regression: set_reindex_done only flushes, and with no documents/claims
    nothing else committed, so the job stayed "running" forever."""
    from app.services.user_settings_service import (
        get_reindex_job,
        set_reindex_running,
    )
    from app.tasks.generate_embedding import reindex_all_embeddings_task

    set_reindex_running(db_session, total=0, embed_dim=AI_EMBED_DIM)
    db_session.commit()

    empty = {"total": 0, "reindexed": 0, "failed": 0}
    with (
        patch(
            "app.services.embeddings.reindex_all_docs",
            new=AsyncMock(return_value=empty),
        ),
        patch(
            "app.services.claim_embedding.reindex_all_claims",
            new=AsyncMock(return_value=empty),
        ),
    ):
        reindex_all_embeddings_task.apply()

    db_session.expire_all()
    assert get_reindex_job(db_session)["status"] == "done"


@pytest.mark.unit
def test_reindex_task_persists_failure(db_session):
    from app.services.user_settings_service import (
        get_reindex_job,
        set_reindex_running,
    )
    from app.tasks.generate_embedding import reindex_all_embeddings_task

    set_reindex_running(db_session, total=1, embed_dim=AI_EMBED_DIM)
    db_session.commit()

    with (
        patch(
            "app.services.embeddings.reindex_all_docs",
            new=AsyncMock(side_effect=RuntimeError("provider down")),
        ),
        pytest.raises(RuntimeError, match="provider down"),
    ):
        reindex_all_embeddings_task.apply(throw=True)

    db_session.expire_all()
    job = get_reindex_job(db_session)
    assert job["status"] == "failed"
    assert "provider down" in job["error"]


def test_split_text_keeps_every_character_and_respects_the_limit():
    paragraph = "Der Antragsgegner trägt vor, dass die Frist gewahrt sei. " * 8
    text = "\n\n".join([paragraph] * 6)  # ~3k per paragraph, ~18k total
    pieces = _split_text(text, 3000)
    assert all(len(p) <= 3000 for p in pieces)
    assert "".join(pieces) == text
    # cuts land on paragraph breaks here, not mid-sentence
    assert all(p.endswith("\n\n") for p in pieces[:-1])


def test_split_text_hard_cuts_unbroken_text():
    pieces = _split_text("x" * 7000, 3000)
    assert [len(p) for p in pieces] == [3000, 3000, 1000]


def test_chunks_to_embed_splits_long_chunks_instead_of_truncating():
    long_chunk = ("Satz eins. Satz zwei. " * 400).strip()  # ~8.8k chars
    doc = MagicMock()
    doc.meta = {"chunks": [{"text": long_chunk}]}
    doc.content = ""
    texts = _chunks_to_embed(doc)
    assert len(texts) >= 3
    assert all(len(t) <= _CHUNK_EMBED_MAX_CHARS for t in texts)
    assert "".join(texts) == long_chunk  # nothing lost from retrieval


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://embed.test/v1/embeddings")
    return httpx.HTTPStatusError(
        f"{code}", request=request, response=httpx.Response(code, request=request)
    )


@pytest.mark.asyncio
@pytest.mark.unit
async def test_embed_resilient_retries_a_rejected_chunk_as_halves():
    from app.services import embeddings as emb

    calls: list[int] = []

    async def fake_post(text, cfg, label):
        calls.append(len(text))
        if len(text) > 1500:
            raise _status_error(400)
        return [0.1] * 4

    with (
        patch.object(emb, "_post_embedding", side_effect=fake_post),
        patch.object(emb, "_SPLIT_RETRY_DELAY_SECONDS", 0),
    ):
        out = await emb._embed_resilient("a" * 2900, object(), "embed:doc:1:chunk:0")

    assert calls[0] == 2900  # full chunk tried first
    assert len(out) == 2
    assert "".join(t for t, _ in out) == "a" * 2900


@pytest.mark.asyncio
@pytest.mark.unit
async def test_embed_resilient_gives_up_when_halves_also_fail():
    from app.services import embeddings as emb

    with (
        patch.object(emb, "_post_embedding", side_effect=_status_error(400)),
        patch.object(emb, "_SPLIT_RETRY_DELAY_SECONDS", 0),
    ):
        with pytest.raises(httpx.HTTPStatusError):
            await emb._embed_resilient("a" * 2900, object(), "embed:doc:1:chunk:0")


@pytest.mark.asyncio
@pytest.mark.unit
async def test_embed_resilient_does_not_split_on_auth_errors_or_tiny_chunks():
    from app.services import embeddings as emb

    with patch.object(emb, "_post_embedding", side_effect=_status_error(401)):
        with pytest.raises(httpx.HTTPStatusError):
            await emb._embed_resilient("a" * 2900, object(), "x")
    with patch.object(emb, "_post_embedding", side_effect=_status_error(400)):
        with pytest.raises(httpx.HTTPStatusError):
            await emb._embed_resilient("a" * 300, object(), "x")


@pytest.mark.unit
def test_knn_chunks_document_filter_excludes_hidden_documents(db_session, sample_case):
    from app.services.embeddings import knn_chunks

    shown = Document(title="Shown", content="x", case_id=sample_case.id)
    hidden = Document(title="Hidden", content="x", case_id="_TRIAGE")
    db_session.add_all([shown, hidden])
    db_session.flush()
    vec = [0.1] * AI_EMBED_DIM
    db_session.add_all(
        [
            DocumentChunk(document_id=d.id, chunk_index=0, text="x", embedding=vec)
            for d in (shown, hidden)
        ]
    )
    db_session.commit()

    everything = {h["document_id"] for h in knn_chunks(db_session, vec, k=50)}
    assert {shown.id, hidden.id} <= everything
    hits = knn_chunks(db_session, vec, k=50, document_filter=Document.id == shown.id)
    assert {h["document_id"] for h in hits} == {shown.id}
