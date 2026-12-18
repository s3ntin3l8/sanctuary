"""The verifier's automatic checks as Anthropic message batches.

Nobody waits for an automatic check, and a batch costs half. With
``verifier_batch`` on and an Anthropic endpoint, the automatic paths and "Verify"
on a case only record a ``VerifierBatchCheck`` (one open row per document or
brief); ``POST /documents/{id}/verify`` still sends at once. A beat task
(``app/tasks/verify_batch.py``, one run at a time) then calls ``run``:

1. **Submit.** Waiting rows are claimed (``waiting`` → ``submitting``, committed
   before any request), every one is checked again with ``verifier_for_case``
   (out of scope → the row is removed, no request), its prompt is built from the
   current data (an unchanged document is skipped) and the requests go out as
   batches of at most ``BATCH_MAX_REQUESTS`` / ``BATCH_MAX_BYTES``. The batch id
   is stored right after the request (``submitted``); a row that stays
   ``submitting`` for ``SUBMITTING_STALE`` is sent again.
2. **Collect.** Every ended batch is read line by line (any order) and recorded
   with the direct path's ``_record_all`` and ``check_answer``, for the items
   whose value still is the one that was sent. ``errored`` and ``expired`` go
   back to waiting once (a new row), then count as failed. The row turns
   ``collected`` and keeps its batch id,
3. **Delete.** until the batch is deleted at Anthropic (results stay there for
   29 days, outside zero data retention); a failed delete is tried again on the
   next runs.

Requests here take no ``model_gate`` and no ``request_slot``: they wait nowhere
and the answer comes within a day. Nothing identifying is sent as ``custom_id``
(``vc-<row id>``) and no document text or prompt is stored in the table.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.core.async_utils import run_async
from app.core.safe_error import describe_exception, sanitize_error_text
from app.models.database import Case, Document, VerifierBatch, VerifierBatchCheck
from app.services.ai_config import (
    DOCUMENT_VERIFIER_GROUPS,
    VerifierConfig,
    get_instance,
    get_verifier_config,
    get_verifier_settings,
    verifier_for_case,
)
from app.services.ai_provider import (
    AIProvider,
    ProviderType,
    anthropic_headers,
    normalize_base_url,
)
from app.services.ai_run_index import record_run
from app.services.intelligence.verifier import (
    VerifierFindings,
    _Offer,
    _record_all,
    check_answer,
    collect_brief_offer,
    collect_document_offer,
    prepare_brief,
    prepare_document,
    request_params,
)

logger = logging.getLogger(__name__)

OPEN_STATES = ("waiting", "submitting", "submitted")
# Anthropic takes 100,000 requests or 256 MB; one request stays well below.
BATCH_MAX_REQUESTS = 1000
BATCH_MAX_BYTES = 100 * 1024 * 1024
# A row claimed for sending that never got a batch id (the process died around
# the request) is sent again after this long.
SUBMITTING_STALE = timedelta(minutes=15)
# The first errored or expired answer sends the check again, the second fails it.
MAX_RETRIES = 1
_CUSTOM_ID = re.compile(r"^vc-(\d+)$")
_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=300.0, pool=10.0)
_AUTH_REFUSED = (401, 403)

_provider_types: dict[tuple[str, str], bool] = {}


def _now() -> datetime:
    return datetime.now(UTC)


# --- Is batch mode on, and for whom -----------------------------------------------


def _is_anthropic(cfg: VerifierConfig) -> bool:
    """The endpoint's provider is Anthropic (detected once per endpoint for
    ``auto``; a detection that failed counts as no and is not remembered)."""
    if cfg.provider == "anthropic":
        return True
    if cfg.provider != "auto":
        return False
    key = (cfg.base_url, cfg.provider)
    if key not in _provider_types:
        try:
            provider = AIProvider.for_endpoint(
                "verifier",
                base_url=cfg.base_url,
                provider=cfg.provider,
                api_key=cfg.api_key,
            )
            _provider_types[key] = (
                run_async(provider.get_type()) == ProviderType.ANTHROPIC
            )
        except Exception as exc:
            logger.info("Verifier provider not detected: %s", describe_exception(exc))
            return False
    return _provider_types[key]


def batch_supported(db: Session) -> bool:
    """The chosen verifier endpoint is Anthropic's (the only one with batches)."""
    cfg = get_verifier_config(db)
    return cfg is not None and _is_anthropic(cfg)


def pending_count(db: Session) -> int:
    """Documents and briefs waiting for an answer from a batch."""
    return int(
        db.query(func.count(VerifierBatchCheck.id))
        .filter(VerifierBatchCheck.state.in_(OPEN_STATES))
        .scalar()
        or 0
    )


def _gate(
    db: Session, case_id: str | None, groups: tuple[str, ...]
) -> tuple[VerifierConfig, tuple[str, ...]] | None:
    """The verifier for a batch check of ``case_id``, or None: the batch switch
    first, then ``verifier_for_case`` (switch, endpoint, scope, groups), then the
    provider. Asked right before a check is recorded and again right before it
    is sent."""
    if not get_verifier_settings(db).batch:
        return None
    gate = verifier_for_case(db, case_id, groups)
    if gate is None or not _is_anthropic(gate[0]):
        return None
    return gate


# --- Recording a pending check ----------------------------------------------------


def _record_open(db: Session, case_id: str, document_id: int | None) -> None:
    """One open check per target: a second one changes nothing. A failed row of
    the same target is replaced."""
    target = (
        VerifierBatchCheck.document_id.is_(None)
        if document_id is None
        else VerifierBatchCheck.document_id == document_id
    )
    db.query(VerifierBatchCheck).filter(
        VerifierBatchCheck.case_id == case_id,
        target,
        VerifierBatchCheck.state == "failed",
    ).delete(synchronize_session=False)
    if (
        db.query(VerifierBatchCheck.id)
        .filter(
            VerifierBatchCheck.case_id == case_id,
            target,
            VerifierBatchCheck.state.in_(OPEN_STATES),
        )
        .first()
        is not None
    ):
        db.commit()
        return
    try:
        with db.begin_nested():
            db.add(
                VerifierBatchCheck(
                    case_id=case_id,
                    document_id=document_id,
                    state="waiting",
                    created_at=_now(),
                    state_changed_at=_now(),
                )
            )
    except IntegrityError:
        pass  # a concurrent writer recorded it first
    db.commit()


def enqueue_document(db: Session, doc_id: int) -> bool:
    """Record the document's check for the next batch run. False when batch mode
    does not apply (off, out of scope, another provider): the caller goes on as
    before."""
    doc = db.get(Document, doc_id)
    if doc is None or not (doc.content or "").strip():
        return False
    if _gate(db, doc.case_id, DOCUMENT_VERIFIER_GROUPS) is None:
        return False
    assert doc.case_id is not None
    _record_open(db, doc.case_id, doc.id)
    return True


def enqueue_brief(db: Session, case_id: str) -> bool:
    """The same for a case brief."""
    case = db.get(Case, case_id)
    if case is None or not case.ai_brief:
        return False
    if _gate(db, case_id, ("brief",)) is None:
        return False
    _record_open(db, case_id, None)
    return True


# --- Offers as stored --------------------------------------------------------------


def _store_offer(offer: _Offer) -> dict[str, Any]:
    return {
        "items": offer.items,
        "keys": {str(n): list(key) for n, key in offer.keys.items()},
    }


def _normal(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _still_current(stored: dict[str, Any], fresh: _Offer) -> _Offer:
    """The stored items whose value is still the one that was sent, under their
    original numbers (the answer refers to those)."""
    now_value = {fresh.keys[item["n"]]: _normal(item["value"]) for item in fresh.items}
    kept = _Offer()
    for item in stored.get("items") or []:
        n = item["n"]
        raw = (stored.get("keys") or {}).get(str(n))
        if raw is None:
            continue
        key = (raw[0], raw[1], raw[2])
        if now_value.get(key) == _normal(item["value"]):
            kept.keys[n] = key
            kept.items.append(item)
    return kept


# --- Rows and their endpoint -------------------------------------------------------


def _drop(
    db: Session, row: VerifierBatchCheck, why: str, *, marker: bool = True
) -> None:
    row_id, doc_id = row.id, row.document_id
    db.delete(row)
    db.commit()
    logger.info("Verifier batch check #%d removed: %s", row_id, why)
    if marker and doc_id is not None:
        _clear_marker(doc_id)


def _clear_marker(doc_id: int) -> None:
    from app.tasks.verify import _clear_queued_marker

    _clear_queued_marker(doc_id)


def _fail(db: Session, rows: list[VerifierBatchCheck], why: str) -> None:
    """The checks get no answer: kept as failed so the reason stays visible, and
    the document may be queued again by its next CLAIMS run."""
    doc_ids = []
    for row in rows:
        row.state = "failed"
        row.outcome = None
        row.error = why[:200]
        row.state_changed_at = _now()
        if row.document_id is not None:
            doc_ids.append(row.document_id)
    db.commit()
    logger.warning("Verifier batch: %d check(s) failed: %s", len(rows), why)
    for doc_id in doc_ids:
        _clear_marker(doc_id)


@dataclass
class _Endpoint:
    base_url: str
    api_key: str

    @property
    def headers(self) -> dict[str, str]:
        return anthropic_headers(self.api_key)


def _endpoint(db: Session, endpoint_id: str | None) -> _Endpoint | None:
    inst = get_instance(db, endpoint_id) if endpoint_id else None
    if inst is None or not (inst.get("base_url") or "").strip():
        return None
    return _Endpoint(
        normalize_base_url(inst["base_url"]), (inst.get("api_key") or "").strip()
    )


# --- Submit ------------------------------------------------------------------------


@dataclass
class _Built:
    row: VerifierBatchCheck
    cfg: VerifierConfig
    entry: dict[str, Any]
    size: int


@dataclass
class _Stats:
    submitted: int = 0
    batches: int = 0
    removed: int = 0
    recorded: int = 0
    failed: int = 0
    deleted: int = 0
    notes: list[str] = field(default_factory=list)


def _release_stale_submitting(db: Session) -> int:
    """Rows claimed long ago that never got a batch id: sent again."""
    result = db.execute(
        update(VerifierBatchCheck)
        .where(
            VerifierBatchCheck.state == "submitting",
            VerifierBatchCheck.batch_id.is_(None),
            VerifierBatchCheck.state_changed_at < _now() - SUBMITTING_STALE,
        )
        .values(state="waiting", state_changed_at=_now())
    )
    db.commit()
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


def _drop_when_off(db: Session) -> int:
    """Switched off (the verifier or its batch mode): nothing more is sent, the
    checks not yet submitted are dropped. Batches already submitted stay."""
    vs = get_verifier_settings(db)
    if vs.enabled and vs.batch:
        return 0
    rows = (
        db.query(VerifierBatchCheck)
        .filter(
            VerifierBatchCheck.state.in_(("waiting", "submitting")),
            VerifierBatchCheck.batch_id.is_(None),
        )
        .all()
    )
    doc_ids = [r.document_id for r in rows if r.document_id is not None]
    for row in rows:
        db.delete(row)
    db.commit()
    for doc_id in doc_ids:
        _clear_marker(doc_id)
    return len(rows)


def _claim(db: Session, limit: int) -> list[int]:
    """Take up to ``limit`` waiting rows for this run (atomic: a second run, or
    a task delivered twice, gets other rows)."""
    ids = [
        i
        for (i,) in db.query(VerifierBatchCheck.id)
        .filter(VerifierBatchCheck.state == "waiting")
        .order_by(VerifierBatchCheck.id)
        .limit(limit)
        .all()
    ]
    if not ids:
        return []
    claimed = db.execute(
        update(VerifierBatchCheck)
        .where(VerifierBatchCheck.id.in_(ids), VerifierBatchCheck.state == "waiting")
        .values(state="submitting", state_changed_at=_now())
        .returning(VerifierBatchCheck.id)
    ).all()
    db.commit()
    return sorted(i for (i,) in claimed)


def _build(db: Session, row: VerifierBatchCheck) -> _Built | None:
    """The request for one claimed row from the data as it is now; None when
    nothing is sent for it (the row is removed)."""
    doc: Document | None = None
    if row.document_id is not None:
        doc = db.get(Document, row.document_id)
        if doc is None or doc.case_id != row.case_id:
            _drop(db, row, "the document left the case")
            return None
        gate = _gate(db, row.case_id, DOCUMENT_VERIFIER_GROUPS)
    else:
        gate = _gate(db, row.case_id, ("brief",))
    if gate is None:
        _drop(db, row, "out of scope")
        return None
    cfg, groups = gate
    if doc is not None:
        if not (doc.content or "").strip():
            _drop(db, row, "no text")
            return None
        prepared = prepare_document(db, doc, cfg, groups)
    else:
        case = db.get(Case, row.case_id)
        prepared = (
            prepare_brief(db, case, cfg, groups)
            if case is not None and case.ai_brief
            else None
        )
    if prepared is None:
        _drop(db, row, "nothing to check")
        return None
    if doc is not None and (doc.meta or {}).get("verified_request") == prepared.digest:
        _drop(db, row, "unchanged", marker=False)
        return None
    provider = AIProvider.for_endpoint(
        "verifier", base_url=cfg.base_url, provider=cfg.provider, api_key=cfg.api_key
    )
    provider._detected_type = ProviderType.ANTHROPIC  # known: no probe per row
    params = run_async(
        request_params(
            provider,
            cfg,
            ProviderType.ANTHROPIC,
            prepared.system_prompt,
            prepared.user_prompt,
            False,
        )
    )
    body = {k: v for k, v in params["json"].items() if k != "stream"}
    entry = {"custom_id": f"vc-{row.id}", "params": body}
    row.endpoint_id = cfg.id
    row.model = cfg.model
    row.offered = _store_offer(prepared.offer)
    row.request_hash = prepared.digest
    db.commit()  # what was offered is stored before the request
    return _Built(row, cfg, entry, len(json.dumps(entry, ensure_ascii=False)))


def _still_allowed(db: Session, b: _Built, stats: _Stats) -> bool:
    row = db.get(VerifierBatchCheck, b.row.id)
    if row is None or row.state != "submitting":
        return False  # dropped meanwhile (switched off, document deleted)
    if row.document_id is not None:
        doc = db.get(Document, row.document_id)
        if doc is None or doc.case_id != row.case_id:
            _drop(db, row, "the document left the case")
            stats.removed += 1
            return False
    groups = DOCUMENT_VERIFIER_GROUPS if row.document_id is not None else ("brief",)
    gate = _gate(db, row.case_id, groups)
    if gate is None or gate[0] != b.cfg:
        _drop(db, row, "out of scope")
        stats.removed += 1
        return False
    return True


def _send(db: Session, built: list[_Built], stats: _Stats) -> bool:
    """One batch request for the built rows. False when the run should stop (the
    endpoint is down for now); a refused request fails its rows."""
    # The rows were built over a while: ask again right before the request, so a
    # switch turned off or a case that left the scope meanwhile sends nothing.
    built = [b for b in built if _still_allowed(db, b, stats)]
    if not built:
        return True
    cfg = built[0].cfg
    rows = [b.row for b in built]
    headers = anthropic_headers(cfg.api_key)
    batch_id: str | None = None
    problem: str | None = None
    transient = False
    try:
        with httpx.Client(timeout=_TIMEOUT) as client:
            response = client.post(
                f"{cfg.base_url}/v1/messages/batches",
                json={"requests": [b.entry for b in built]},
                headers=headers,
            )
        if response.is_success:
            batch_id = str(response.json().get("id") or "") or None
            if batch_id is None:
                problem, transient = "the endpoint gave no batch id", True
        elif response.status_code in _AUTH_REFUSED:
            problem = "the endpoint refused the key"
        elif response.status_code == 429 or response.status_code >= 500:
            problem, transient = f"HTTP {response.status_code}", True
        else:
            problem = f"the batch was refused (HTTP {response.status_code})"
    except (httpx.HTTPError, ValueError) as exc:
        problem, transient = describe_exception(exc), True
    if batch_id is not None:
        db.merge(VerifierBatch(batch_id=batch_id, endpoint_id=cfg.id))
        for row in rows:
            row.batch_id = batch_id
            row.state = "submitted"
            row.state_changed_at = _now()
        db.commit()
        stats.submitted += len(rows)
        stats.batches += 1
        return True
    assert problem is not None
    if transient:
        # Not sent (or not known to be): back to waiting, the next run tries again.
        for row in rows:
            row.state = "waiting"
            row.state_changed_at = _now()
        db.commit()
        logger.warning("Verifier batch not sent, will retry: %s", problem)
        return False
    _fail(db, rows, problem)
    stats.failed += len(rows)
    return True


def submit(db: Session, stats: _Stats) -> None:
    while True:
        ids = _claim(db, BATCH_MAX_REQUESTS)
        if not ids:
            return
        pending: list[_Built] = []
        size = 0
        for row_id in ids:
            row = db.get(VerifierBatchCheck, row_id)
            if row is None or row.state != "submitting":
                continue
            try:
                built = _build(db, row)
            except Exception as exc:
                db.rollback()
                logger.error(
                    "Verifier batch check #%d could not be built: %s",
                    row_id,
                    describe_exception(exc),
                )
                row = db.get(VerifierBatchCheck, row_id)
                if row is not None:
                    _fail(db, [row], "could not be prepared")
                    stats.failed += 1
                continue
            if built is None:
                stats.removed += 1
                continue
            same = not pending or pending[0].cfg == built.cfg
            if pending and (not same or size + built.size > BATCH_MAX_BYTES):
                if not _send(db, pending, stats):
                    _requeue(db, ids)
                    return
                pending, size = [], 0
            pending.append(built)
            size += built.size
        if not _send(db, pending, stats):
            _requeue(db, ids)
            return


def _requeue(db: Session, ids: list[int]) -> None:
    """After a transient failure: what this run claimed but did not send waits
    for the next run."""
    db.execute(
        update(VerifierBatchCheck)
        .where(
            VerifierBatchCheck.id.in_(ids),
            VerifierBatchCheck.state == "submitting",
            VerifierBatchCheck.batch_id.is_(None),
        )
        .values(state="waiting", state_changed_at=_now())
    )
    db.commit()


# --- Collect -----------------------------------------------------------------------


def _result_lines(
    client: httpx.Client, url: str, headers: dict[str, str]
) -> Iterator[dict[str, Any]]:
    with client.stream("GET", url, headers=headers) as response:
        if not response.is_success:
            response.read()
            raise httpx.HTTPStatusError(
                f"HTTP {response.status_code}",
                request=response.request,
                response=response,
            )
        for line in response.iter_lines():
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                logger.warning("Verifier batch: a result line is not JSON")
                continue
            if isinstance(parsed, dict):
                yield parsed


def _message_text(message: dict[str, Any]) -> str:
    return "".join(
        block.get("text") or ""
        for block in message.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text"
    )


def _usage(message: dict[str, Any]) -> dict[str, int]:
    usage = message.get("usage") or {}
    fresh = usage.get("input_tokens") or 0
    cache_read = usage.get("cache_read_input_tokens") or 0
    cache_write = usage.get("cache_creation_input_tokens") or 0
    return {
        "prompt_tokens": fresh + cache_read + cache_write,
        "completion_tokens": usage.get("output_tokens") or 0,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
    }


def _log_run(
    row: VerifierBatchCheck,
    *,
    provider: str,
    error: str | None,
    usage: dict[str, int] | None = None,
    stop_reason: str | None = None,
    refusal_category: str | None = None,
    response_len: int = 0,
) -> None:
    """One ``runs.jsonl`` row per result."""
    usage = usage or {}
    started = row.state_changed_at
    duration = int((_now() - started).total_seconds() * 1000) if started else 0
    record_run(
        kind="doc" if row.document_id is not None else "case",
        scope_id=str(row.document_id) if row.document_id is not None else row.case_id,
        stage="verifier",
        doc_id=row.document_id,
        case_id=row.case_id,
        model=row.model or "",
        provider=provider,
        duration_ms=duration,
        response_len=response_len,
        status="error" if error else "ok",
        error=sanitize_error_text(error, 200) if error else None,
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        stop_reason=stop_reason,
        cache_read_tokens=usage.get("cache_read_tokens"),
        cache_write_tokens=usage.get("cache_write_tokens"),
        refusal_category=refusal_category,
        external=True,
        batch=True,
    )


def _apply(db: Session, row: VerifierBatchCheck, answer: VerifierFindings) -> int:
    """Record the answer for the items whose value still is the one sent. A
    document that left the case gets nothing and no ``verified_request``."""
    stored = row.offered or {}
    doc: Document | None = None
    if row.document_id is not None:
        doc = db.get(Document, row.document_id)
        if doc is None or doc.case_id != row.case_id:
            logger.info("Verifier batch check #%d: the document left the case", row.id)
            return 0
        fresh = collect_document_offer(db, doc, DOCUMENT_VERIFIER_GROUPS)
    else:
        case = db.get(Case, row.case_id)
        if case is None:
            return 0
        fresh = collect_brief_offer(case)
    kept = _still_current(stored, fresh)
    recorded, dropped, left_out = _record_all(
        db,
        kept,
        answer,
        document_id=doc.id if doc is not None else None,
        case_id=row.case_id,
    )
    changed = len(stored.get("keys") or {}) - len(kept.keys)
    if doc is not None and row.request_hash:
        doc.meta = {**(doc.meta or {}), "verified_request": row.request_hash}
        flag_modified(doc, "meta")
    db.commit()
    logger.info(
        "Verifier batch check #%d: recorded %d, dropped %d, left out %d, "
        "changed since sent %d",
        row.id,
        recorded,
        dropped,
        left_out,
        changed,
    )
    return recorded


def _finish(
    db: Session, row: VerifierBatchCheck, outcome: str, error: str | None = None
) -> None:
    row.state = "collected"
    row.outcome = outcome
    row.error = error[:200] if error else None
    row.state_changed_at = _now()
    db.commit()


def _retry_or_fail(db: Session, row: VerifierBatchCheck, kind: str) -> None:
    """``errored``/``expired``/``canceled``: once back to waiting (a new row, the
    old one keeps the batch id until the delete), then failed."""
    if row.attempts >= MAX_RETRIES:
        _finish(db, row, "failed", f"the batch result was {kind}")
        _clear_row_marker(row)
        return
    _finish(db, row, "retry")
    db.add(
        VerifierBatchCheck(
            case_id=row.case_id,
            document_id=row.document_id,
            state="waiting",
            attempts=row.attempts + 1,
            created_at=_now(),
            state_changed_at=_now(),
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # a newer check of the same target is already open


def _clear_row_marker(row: VerifierBatchCheck) -> None:
    if row.document_id is not None:
        _clear_marker(row.document_id)


def _handle_result(db: Session, row: VerifierBatchCheck, line: dict[str, Any]) -> None:
    result = line.get("result") or {}
    kind = str(result.get("type") or "")
    if kind != "succeeded":
        reason = kind or "errored"
        if kind == "errored":
            err = (result.get("error") or {}).get("error") or {}
            reason = f"errored ({str(err.get('type') or 'unknown')[:40]})"
        _log_run(row, provider="anthropic", error=reason)
        _retry_or_fail(db, row, kind or "errored")
        return
    message = result.get("message") or {}
    text = _message_text(message)
    stop_reason = (
        str(message["stop_reason"])[:40] if message.get("stop_reason") else None
    )
    details = message.get("stop_details")
    category = (
        str(details["category"])[:40]
        if isinstance(details, dict) and details.get("category")
        else None
    )
    answer, error = check_answer(
        text, stop_reason, category, f"batch_{row.id}_verifier"
    )
    _log_run(
        row,
        provider="anthropic",
        error=error,
        usage=_usage(message),
        stop_reason=stop_reason,
        refusal_category=category,
        response_len=len(text),
    )
    if answer is None:
        _finish(db, row, "failed", error)
        _clear_row_marker(row)
        return
    try:
        _apply(db, row, answer)
    except Exception as exc:
        db.rollback()
        logger.error(
            "Verifier batch check #%d could not be recorded: %s",
            row.id,
            describe_exception(exc),
        )
        row = db.get(VerifierBatchCheck, row.id) or row
        _finish(db, row, "failed", "could not be recorded")
        _clear_row_marker(row)
        return
    _finish(db, row, "recorded")


def _collect_batch(
    db: Session, batch_id: str, rows: list[VerifierBatchCheck], stats: _Stats
) -> None:
    endpoint = _endpoint(db, rows[0].endpoint_id)
    if endpoint is None:
        _fail(db, rows, "the endpoint was removed")
        stats.failed += len(rows)
        return
    by_id = {r.id: r for r in rows}
    with httpx.Client(timeout=_TIMEOUT) as client:
        status = client.get(
            f"{endpoint.base_url}/v1/messages/batches/{batch_id}",
            headers=endpoint.headers,
        )
        if status.status_code in _AUTH_REFUSED:
            _fail(db, rows, "the endpoint refused the key")
            stats.failed += len(rows)
            return
        if status.status_code == 404:
            _fail(db, rows, "the batch is gone at the endpoint")
            stats.failed += len(rows)
            return
        status.raise_for_status()
        info = status.json()
        if info.get("processing_status") != "ended":
            return
        url = info.get("results_url") or (
            f"{endpoint.base_url}/v1/messages/batches/{batch_id}/results"
        )
        for line in _result_lines(client, url, endpoint.headers):
            match = _CUSTOM_ID.match(str(line.get("custom_id") or ""))
            row = by_id.get(int(match.group(1))) if match else None
            if row is None or row.state != "submitted":
                continue  # not ours any more, or handled before
            try:
                _handle_result(db, row, line)
                stats.recorded += 1
            except Exception as exc:
                db.rollback()
                logger.error(
                    "Verifier batch check #%d: result not handled: %s",
                    row.id,
                    describe_exception(exc),
                )
    # The stream ended: a check that got no line is as good as errored.
    for row in rows:
        db.refresh(row)
        if row.state == "submitted":
            _log_run(row, provider="anthropic", error="no result")
            _retry_or_fail(db, row, "errored")


def collect(db: Session, stats: _Stats) -> None:
    rows = (
        db.query(VerifierBatchCheck)
        .filter(
            VerifierBatchCheck.state == "submitted",
            VerifierBatchCheck.batch_id.isnot(None),
        )
        .order_by(VerifierBatchCheck.id)
        .all()
    )
    groups: dict[str, list[VerifierBatchCheck]] = {}
    for row in rows:
        groups.setdefault(row.batch_id or "", []).append(row)
    for batch_id, batch_rows in groups.items():
        try:
            _collect_batch(db, batch_id, batch_rows, stats)
        except Exception as exc:
            db.rollback()
            logger.error(
                "Verifier batch %s could not be collected: %s",
                batch_id,
                describe_exception(exc),
            )


# --- Delete at Anthropic -----------------------------------------------------------


def _finalize(db: Session, batch_id: str) -> None:
    """The batch is gone: a recorded or retried check is done, a failed one stays
    visible without the batch id."""
    rows = (
        db.query(VerifierBatchCheck)
        .filter(VerifierBatchCheck.batch_id == batch_id)
        .all()
    )
    for row in rows:
        if row.state == "failed" or row.outcome == "failed":
            row.state = "failed"
            row.batch_id = None
        else:
            db.delete(row)
    registry = db.get(VerifierBatch, batch_id)
    if registry is not None:
        db.delete(registry)
    db.commit()


def delete_collected(db: Session, stats: _Stats) -> None:
    """Delete every batch whose results are no longer needed. The registry
    (``verifier_batches``) drives it, not the check rows: those are removed with
    their document or case, fail, or lose the endpoint, and the batch must be
    deleted all the same. A batch is kept (and tried again next run) when the
    endpoint is missing, refuses the key or fails; one whose results are not all
    read yet (a check still ``submitted``) waits."""
    unread = {
        b
        for (b,) in db.query(VerifierBatchCheck.batch_id)
        .filter(VerifierBatchCheck.state == "submitted")
        .distinct()
        .all()
    }
    for batch in db.query(VerifierBatch).order_by(VerifierBatch.created_at).all():
        batch_id = batch.batch_id
        if batch_id in unread:
            continue
        try:
            endpoint = _endpoint(db, batch.endpoint_id)
            if endpoint is None:
                logger.warning(
                    "Verifier batch %s cannot be deleted: the endpoint was removed, "
                    "will retry",
                    batch_id,
                )
                continue
            with httpx.Client(timeout=_TIMEOUT) as client:
                response = client.delete(
                    f"{endpoint.base_url}/v1/messages/batches/{batch_id}",
                    headers=endpoint.headers,
                )
            if response.is_success or response.status_code == 404:
                stats.deleted += 1
                _finalize(db, batch_id)
            else:
                reason = (
                    "the endpoint refused the key"
                    if response.status_code in _AUTH_REFUSED
                    else f"HTTP {response.status_code}"
                )
                logger.warning(
                    "Verifier batch %s not deleted (%s), will retry", batch_id, reason
                )
        except Exception as exc:
            db.rollback()
            logger.warning(
                "Verifier batch %s not deleted, will retry: %s",
                batch_id,
                describe_exception(exc),
            )


# --- One run -----------------------------------------------------------------------


def run(db: Session) -> dict[str, Any]:
    """Everything one beat run does. One failing batch or row never stops the
    others; each step commits on its own."""
    stats = _Stats()
    steps = (
        ("stale", lambda: _release_stale_submitting(db)),
        ("dropped", lambda: _drop_when_off(db)),
        ("submit", lambda: submit(db, stats)),
        ("collect", lambda: collect(db, stats)),
        ("delete", lambda: delete_collected(db, stats)),
    )
    result: dict[str, Any] = {}
    for name, step in steps:
        try:
            result[name] = step()
        except Exception as exc:
            db.rollback()
            logger.error(
                "Verifier batch run: %s step failed: %s", name, describe_exception(exc)
            )
            result[name] = "failed"
    result.update(
        submitted=stats.submitted,
        batches=stats.batches,
        removed=stats.removed,
        handled=stats.recorded,
        failed=stats.failed,
        deleted=stats.deleted,
    )
    return result


__all__ = [
    "run",
    "enqueue_document",
    "enqueue_brief",
    "batch_supported",
    "pending_count",
]
