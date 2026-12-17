"""The processing queue: which documents the workers are handling, for the
SPA's queue popover (app/api/v1/worker_queue.py) and the shell badge."""

import logging
from datetime import timedelta

from sqlalchemy import func, or_
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Query, Session, joinedload, selectinload

from app.core.timezone import now_utc
from app.models.database import Document, DocumentPipelineStage, IngestBatch, User
from app.models.enums import (
    DocumentStatus,
    IngestBatchStatus,
    PipelineStage,
    PipelineState,
    StageStatus,
)
from app.services import access_service, model_gate, request_slots
from app.services.pipeline_status import STAGE_REGISTRY, stages_dict

logger = logging.getLogger(__name__)

# Bounds on the listed rows; the failed *count* is queried separately so it stays true.
ACTIVE_DOC_LIMIT = 200
FAILED_DOC_LIMIT = 100
RECENT_LIMIT = 30
RECENT_WINDOW = timedelta(hours=24)
_UNFINISHED = (PipelineState.RUNNING, PipelineState.PARTIAL, PipelineState.PENDING)


def _visible_to(
    query: Query, owner_id: int | None, visible_case_ids: set[str] | None
) -> Query:
    """Restrict a Document query to docs owned by `owner_id` or whose case is
    in `visible_case_ids`. No-ops when `owner_id` is None (unrestricted
    context) or when `visible_case_ids` is None (admin)."""
    if owner_id is None or visible_case_ids is None:
        return query
    return query.filter(
        or_(Document.owner_id == owner_id, Document.case_id.in_(visible_case_ids))
    )


def _get_queue_docs(
    db: Session, owner_id: int | None = None
) -> tuple[list[Document], list[Document], list[Document]]:
    """Return (running_docs, pending_docs, failed_docs) ordered for display,
    restricted to what `owner_id` may see (None = unrestricted).

    PARTIAL docs (some stages done, some pending/running) are included in the
    running bucket so their active stages are visible in the panel.  Without
    this, a doc whose pipeline_state flips to PARTIAL mid-processing (e.g.
    between stage transitions) disappears from the queue entirely.
    """
    visible_case_ids = (
        access_service.visible_case_ids(db, db.get(User, owner_id))
        if owner_id is not None
        else None
    )
    active = (
        _visible_to(
            db.query(Document)
            .options(
                selectinload(Document.stage_rows), joinedload(Document.ingest_batch)
            )
            .filter(Document.pipeline_state.in_(_UNFINISHED)),
            owner_id,
            visible_case_ids,
        )
        .order_by(Document.pipeline_state)
        .limit(ACTIVE_DOC_LIMIT)
        .all()
    )
    running = [
        d
        for d in active
        if d.pipeline_state in (PipelineState.RUNNING, PipelineState.PARTIAL)
    ]
    pending = [d for d in active if d.pipeline_state == PipelineState.PENDING]
    failed = (
        _visible_to(
            db.query(Document)
            .options(selectinload(Document.stage_rows))
            .filter(Document.pipeline_state == PipelineState.FAILED),
            owner_id,
            visible_case_ids,
        )
        .limit(FAILED_DOC_LIMIT)
        .all()
    )
    return running, pending, failed


def _ordered_stages(doc: Document):
    """Return stage items sorted descending by pipeline order (highest first)."""
    return sorted(
        stages_dict(doc).items(),
        key=lambda kv: STAGE_REGISTRY[kv[0]].order if kv[0] in STAGE_REGISTRY else -1,
        reverse=True,
    )


def _active_stages(doc: Document) -> list[str]:
    """Return every stage currently running or retrying, highest pipeline order first.

    A doc can have multiple concurrent active stages — e.g. ENTITIES and CLAIMS
    both run in parallel after ENRICH completes.
    """
    return [
        key
        for key, rec in _ordered_stages(doc)
        if isinstance(rec, dict) and rec.get("status") in ("running", "retrying")
    ]


def _executing_stages(doc: Document) -> list[str]:
    """Stages a worker is processing right now: running and really started.

    A claim already sets the status to running when the task is queued (to stop
    a second dispatch); only ``mark_started`` stamps ``started_at``."""
    return [
        key
        for key, rec in _ordered_stages(doc)
        if isinstance(rec, dict)
        and rec.get("status") == "running"
        and rec.get("started_at")
    ]


def _waiting_stages(doc: Document) -> list[str]:
    """Stages that wait for their turn: claimed but not started, or waiting for
    a retry countdown. Visible in the panel, classified as queued."""
    executing = set(_executing_stages(doc))
    return [key for key in _active_stages(doc) if key not in executing]


def _first_pending_stage(doc: Document) -> str:
    """Return the earliest (lowest-order) pending stage, or empty string."""
    for key, rec in reversed(_ordered_stages(doc)):
        if isinstance(rec, dict) and rec.get("status") == "pending":
            return key
    return ""


def waits_for_split(doc: Document, held_batches: set[int]) -> bool:
    """Whether ``doc`` can only go on once the user decides about a held PDF
    (``packet_hold``): it is held itself, or its email is and what it would run
    next is behind the hold. A claimed, running or retrying stage (and a pending
    EXTRACT) still happens by itself."""
    if _active_stages(doc):
        return False
    if doc.held_for_split_at is not None:
        return True
    return doc.ingest_batch_id in held_batches and _first_pending_stage(doc) not in (
        "",
        PipelineStage.EXTRACT.value,
    )


def split_decisions(
    db: Session, owner_id: int, held_batches: set[int]
) -> list[tuple[IngestBatch, list[Document], int]]:
    """The emails waiting for a split decision that ``owner_id`` may see, as
    ``(batch, held documents, number of documents waiting)``, newest first.

    Queried apart from the listed queue rows, which are capped. A dismissed
    email keeps its hold but asks for no decision, and a dismissed document
    waits for nothing.

    Every email with a waiting document gets a row, since ``queue_view`` takes
    that document out of the queue: the held documents are empty when the user
    may see a sibling but not the held PDF."""
    if not held_batches:
        return []
    visible_case_ids = access_service.visible_case_ids(db, db.get(User, owner_id))
    docs = (
        _visible_to(
            db.query(Document)
            .options(
                selectinload(Document.stage_rows), joinedload(Document.ingest_batch)
            )
            .filter(
                Document.ingest_batch_id.in_(held_batches),
                Document.status != DocumentStatus.DISMISSED,
            ),
            owner_id,
            visible_case_ids,
        )
        .order_by(Document.id)
        .all()
    )
    by_batch: dict[int, list[Document]] = {}
    for doc in docs:
        if doc.ingest_batch.status != IngestBatchStatus.DISMISSED:
            by_batch.setdefault(doc.ingest_batch_id, []).append(doc)
    rows = []
    for batch_id in sorted(by_batch, reverse=True):
        members = by_batch[batch_id]
        held = [d for d in members if d.held_for_split_at is not None]
        waiting = sum(
            1
            for d in members
            if (d.held_for_split_at is not None or d.pipeline_state in _UNFINISHED)
            and waits_for_split(d, held_batches)
        )
        if waiting:
            batch = members[0].ingest_batch
            assert batch is not None  # filtered by ingest_batch_id
            rows.append((batch, held, waiting))
    return rows


def failed_stages(doc: Document) -> list[dict]:
    """Every failed stage of the doc as ``{"stage", "error", "attempt"}``.

    Ordered by pipeline order so the root cause comes first, ahead of the
    downstream cascade whose error reads "upstream {stage} failed".
    """
    ordered = sorted(
        stages_dict(doc).items(),
        key=lambda kv: STAGE_REGISTRY[kv[0]].order if kv[0] in STAGE_REGISTRY else 99,
    )
    return [
        {"stage": key, "error": rec.get("error") or "", "attempt": rec.get("attempt")}
        for key, rec in ordered
        if isinstance(rec, dict) and rec.get("status") == "failed"
    ]


def count_failed_docs(db: Session, owner_id: int | None = None) -> int:
    """How many FAILED docs `owner_id` may see (the listed rows are capped)."""
    visible_case_ids = (
        access_service.visible_case_ids(db, db.get(User, owner_id))
        if owner_id is not None
        else None
    )
    return _visible_to(
        db.query(func.count(Document.id)).filter(
            Document.pipeline_state == PipelineState.FAILED
        ),
        owner_id,
        visible_case_ids,
    ).scalar()


def recent_completed_stages(
    db: Session, owner_id: int | None = None
) -> list[tuple[DocumentPipelineStage, Document]]:
    """The most recently completed stages in the last day, newest first."""
    visible_case_ids = (
        access_service.visible_case_ids(db, db.get(User, owner_id))
        if owner_id is not None
        else None
    )
    query = (
        db.query(DocumentPipelineStage, Document)
        .join(Document, Document.id == DocumentPipelineStage.document_id)
        .filter(
            DocumentPipelineStage.status == StageStatus.COMPLETED.value,
            DocumentPipelineStage.completed_at >= now_utc() - RECENT_WINDOW,
        )
    )
    return (
        _visible_to(query, owner_id, visible_case_ids)
        .order_by(DocumentPipelineStage.completed_at.desc())
        .limit(RECENT_LIMIT)
        .all()
    )


def _build_queue_items(running: list[Document], pending: list[Document]) -> list[dict]:
    """Build display items for the queue panel.

    Each item carries an `executing` flag — True when the stage is RUNNING and
    started (a worker is processing it right now), False when it's
    claimed/queued/retrying/waiting on a gate. The flag drives both the badge
    counts and the executing/queued split in the panel template.

    Running docs: emit one item per started stage (executing=True) and one per
    claimed or retrying stage (queued). If the doc has neither but is in PARTIAL/RUNNING DB state, emit an
    item for the first retrying or pending stage as queued.
    Pending docs: one item per doc showing the next stage to run as queued.
    Batch-scoped stages (BATCH_ANALYSIS) are grouped into one item per batch.
    """
    items: list[dict] = []
    batch_buckets: dict[tuple, int] = {}

    def _add_stage(doc: Document, stage: str, executing: bool) -> None:
        spec = STAGE_REGISTRY.get(PipelineStage(stage)) if stage else None
        if spec and spec.dispatch_arg == "batch_id" and doc.ingest_batch_id is not None:
            key = (stage, doc.ingest_batch_id)
            if key in batch_buckets:
                items[batch_buckets[key]]["docs"].append(doc)
                # Upgrade to executing if any sibling is RUNNING — the
                # batch-level task either is or isn't running, no mixed state.
                if executing:
                    items[batch_buckets[key]]["executing"] = True
            else:
                batch_buckets[key] = len(items)
                items.append(
                    {
                        "type": "batch",
                        "batch": doc.ingest_batch,
                        "stage": stage,
                        "executing": executing,
                        "docs": [doc],
                    }
                )
        else:
            items.append(
                {"type": "doc", "doc": doc, "stage": stage, "executing": executing}
            )

    for doc in running:
        executing = _executing_stages(doc)
        waiting = _waiting_stages(doc)
        for stage in executing:
            _add_stage(doc, stage, executing=True)
        for stage in waiting:
            _add_stage(doc, stage, executing=False)
        if not executing and not waiting:
            # Fallback: doc is RUNNING/PARTIAL in DB but no stage has a
            # non-terminal status yet (transition window); show first
            # pending stage instead, as queued.
            stage = _first_pending_stage(doc)
            if stage:
                _add_stage(doc, stage, executing=False)

    for doc in pending:
        stage = _first_pending_stage(doc)
        if stage:
            _add_stage(doc, stage, executing=False)

    return items


WAITING_FOR_SLOT = "Waiting for a free slot"
WAITING_FOR_OCR = "Waiting for OCR"


def requeue_waiting(items: list[dict]) -> None:
    """Turn started items whose documents only wait for a free request slot or
    the GPU gate into queued ones (``executing`` False, ``wait_note`` set), in
    place. A document with a running request stays active, so Active matches
    the requests that run, plus the few tasks that are reading or saving.
    Nothing changes when Redis cannot be read."""
    usage = request_slots.usage_snapshot()
    gate_waiting = model_gate.waiting_documents()
    if usage is None or gate_waiting is None:
        return
    for item in items:
        if not item["executing"]:
            continue
        docs = item["docs"] if item["type"] == "batch" else [item["doc"]]
        ids = {d.id for d in docs}
        if ids & usage["running"]:
            continue
        if ids <= usage["waiting"]:
            item["executing"], item["wait_note"] = False, WAITING_FOR_SLOT
        elif ids <= usage["waiting"] | gate_waiting:
            item["executing"], item["wait_note"] = False, WAITING_FOR_OCR


def retry_failed_docs_for(db: Session, user: User) -> None:
    """Reset and re-dispatch every FAILED doc the user may see."""
    from app.services.pipeline_status import (
        _DOWNSTREAM,
        _UPSTREAM,
        STAGE_REGISTRY,
        reset_failed_stages_only,
        retry_on_db_locked,
        stages_dict,
    )
    from app.services.triage_retry import dispatch_pipeline_retry
    from app.tasks.dispatch import dispatch_task

    visible_case_ids = access_service.visible_case_ids(db, user)
    failed_docs = _visible_to(
        db.query(Document).filter(Document.pipeline_state == PipelineState.FAILED),
        user.id,
        visible_case_ids,
    ).all()
    for doc in failed_docs:
        doc_id = doc.id

        # Snapshot stage states BEFORE reset — reset turns FAILED → PENDING,
        # so we must read which stages were FAILED first.
        db.refresh(doc)
        pre_reset = stages_dict(doc)

        try:
            retry_on_db_locked(lambda _id=doc_id: reset_failed_stages_only(_id, db), db)
        except OperationalError:
            logger.warning(
                "retry-failed: doc %d still locked after retries; skipping", doc_id
            )
            continue

        # Find the lowest-order failed stage and dispatch its registered task,
        # so CLAIMS-only failures go straight to extract_claims_task instead of
        # re-running Docling from the beginning.
        failed_specs = [
            spec
            for stage, spec in STAGE_REGISTRY.items()
            if pre_reset.get(stage.value, {}).get("status") == "failed"
        ]
        if failed_specs:
            # earliest failed stage's own dispatch convention (self-claiming
            # vs. pre-claimed vs. batch-shared) is honored by
            # dispatch_pipeline_retry — in particular this dedupes
            # BATCH_ANALYSIS via claim_batch_for_analysis, so multiple docs
            # in the same batch sharing it as their earliest failed stage
            # don't each independently dispatch analyze_batch_task.
            earliest = min(failed_specs, key=lambda s: s.order)
            logger.info(
                "retry-failed: doc %d dispatching earliest failed stage: %s",
                doc_id,
                earliest.stage.value,
            )
            dispatch_pipeline_retry(doc_id, doc.ingest_batch_id, earliest.stage, db)
            # Sibling stages (e.g. RELATIONSHIPS and CLAIMS both fan out of
            # ENRICH) don't chain off each other, so a failed sibling whose
            # upstream is intact needs its own dispatch. Stages downstream of
            # `earliest` are re-run by it and are left alone.
            rerun = {earliest.stage, *_DOWNSTREAM.get(earliest.stage, ())}
            for spec in failed_specs:
                if spec.stage in rerun or spec.dispatch_arg != "doc_id":
                    continue
                if all(
                    pre_reset.get(dep.value, {}).get("status")
                    in ("completed", "skipped")
                    for dep in _UPSTREAM[spec.stage]
                ):
                    dispatch_pipeline_retry(doc_id, doc.ingest_batch_id, spec.stage, db)
        else:
            # No recognised failed stage — fall back to head task (EXTRACT).
            from app.tasks.document_processing import process_document_task

            logger.warning(
                "retry-failed: doc %d has no identifiable failed stage; "
                "dispatching head task",
                doc_id,
            )
            dispatch_task(process_document_task, doc_id)
