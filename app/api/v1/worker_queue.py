"""The processing queue: what the workers are doing for this user's documents."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.api.access_guards import check_owned_or_case_access
from app.core.rate_limit import limiter
from app.core.timezone import ensure_utc
from app.dependencies import get_current_user, get_db
from app.models.database import Document, IngestBatch, User
from app.models.enums import PipelineStage
from app.schemas.worker_queue import (
    BlockedItem,
    FailedDoc,
    FailedStage,
    QueueCounts,
    QueueItem,
    QueueView,
    RecentStage,
    SystemStatus,
)
from app.services import access_service, gmail_import_status
from app.services.ai_inflight import list_inflight
from app.services.ingestion import packet_hold
from app.services.pipeline_status import RELATIONSHIPS_HOLD_REASON, stages_dict
from app.services.system_status import system_snapshot
from app.services.triage_bundles import get_bundle_by_batch_id, get_slicing_queue
from app.services.worker_queue import (
    _build_queue_items,
    _get_queue_docs,
    count_failed_docs,
    failed_stages,
    recent_completed_stages,
    requeue_waiting,
    retry_failed_docs_for,
    split_decisions,
    waits_for_split,
)

router = APIRouter(prefix="/worker-queue", tags=["worker-queue"])


def _doc_label(doc: Document) -> str:
    return doc.title or doc.original_filename or f"Doc #{doc.id}"


def _stage_timing(docs: list[Document], stage: str | None) -> dict:
    """started_at / retry schedule of `stage`, from the first doc that has one."""
    if stage is None:
        return {}
    for doc in docs:
        for row in doc.stage_rows:
            if row.stage != stage:
                continue
            if row.started_at or row.next_at or row.attempt:
                return {
                    "started_at": ensure_utc(row.started_at),
                    "attempt": row.attempt,
                    "max_attempts": row.max_attempts,
                    "next_at": ensure_utc(row.next_at),
                }
    return {}


def _queue_item(item: dict) -> QueueItem:
    docs = item["docs"] if item["type"] == "batch" else [item["doc"]]
    timing = _stage_timing(docs, item["stage"])
    if not item["executing"]:
        # A retrying row keeps the start of its last attempt: it isn't running.
        timing.pop("started_at", None)
    if item["type"] == "batch":
        batch = item["batch"]
        return QueueItem(
            kind="batch",
            stage=item["stage"],
            label=f"Batch #{batch.id} — {(batch.subject or '')[:40]}".rstrip(" —"),
            doc_id=None,
            batch_id=batch.id,
            doc_count=len(docs),
            note=item.get("wait_note"),
            **timing,
        )
    doc = item["doc"]
    held = (
        item["stage"] == PipelineStage.RELATIONSHIPS
        and stages_dict(doc).get(PipelineStage.RELATIONSHIPS.value, {}).get("reason")
        == RELATIONSHIPS_HOLD_REASON
    )
    return QueueItem(
        kind="doc",
        stage=item["stage"],
        label=_doc_label(doc),
        doc_id=doc.id,
        batch_id=doc.ingest_batch_id,
        doc_count=1,
        note=(
            item.get("wait_note")
            or ("Waiting for earlier documents of the case" if held else None)
        ),
        **timing,
    )


def _scan_label(batch: IngestBatch) -> str:
    return f"Scan #{batch.id}" + (f" — {batch.subject[:40]}" if batch.subject else "")


def _slicing_item(batch: IngestBatch) -> QueueItem | BlockedItem:
    """A scan awaiting its cuts: being prepared (a queue item), or ready or failed
    and so waiting for the user (a blocked row)."""
    meta = (batch.meta or {}).get("slicing", {})
    status = meta.get("status", "preparing")
    if status == "preparing":
        progress = meta.get("progress") or {}
        done, total = progress.get("done"), progress.get("total")
        return QueueItem(
            kind="slicing",
            stage=None,
            label=_scan_label(batch),
            doc_id=None,
            batch_id=batch.id,
            doc_count=0,
            note=f"Preparing ({done}/{total})" if done and total else "Preparing",
        )
    return BlockedItem(
        kind="scan",
        batch_id=batch.id,
        label=_scan_label(batch),
        note=(
            "Preparation failed — open to retry"
            if status == "failed"
            else "Ready — review cuts"
        ),
        doc_count=0,
    )


def _first_decidable(db: Session, user: User, held: list[Document]) -> int | None:
    """The first held PDF, in the order triage lists the bundle's contents, that
    the user may split or keep (edit access, as the slicing routes require)."""
    allowed = {
        d.id
        for d in held
        if check_owned_or_case_access(
            db, user, owner_id=d.owner_id, case_id=d.case_id, edit=True
        )
    }
    if len(allowed) <= 1:
        return next(iter(allowed), None)
    batch_id = held[0].ingest_batch_id
    bundle = get_bundle_by_batch_id(db, batch_id) if batch_id is not None else None
    listed = [d.id for sb in bundle.sub_bundles for _, d in sb.docs] if bundle else []
    return next((i for i in listed if i in allowed), min(allowed))


def _split_item(
    db: Session, user: User, batch: IngestBatch, held: list[Document], waiting: int
) -> BlockedItem:
    if not held:
        # The held PDF is out of the user's sight; say nothing about it.
        note = "Waiting for a split decision on this email"
    else:
        pdfs = "1 PDF" if len(held) == 1 else f"{len(held)} PDFs"
        note = f"{pdfs} to split or keep as one"
    return BlockedItem(
        kind="email",
        batch_id=batch.id,
        label=batch.subject or f"Email #{batch.id}",
        note=note,
        doc_count=waiting,
        doc_id=_first_decidable(db, user, held),
    )


def _system_status(db: Session, user: User) -> SystemStatus:
    snapshot = system_snapshot(db)
    if not access_service.is_admin(user):
        # Host names can reveal the internal network; the roles say enough.
        gate = snapshot["gpu_gate"]
        snapshot = {
            **snapshot,
            # The gate's per-host entries are keyed by host name too.
            "gpu_gate": {**gate, "hosts": {}} if gate is not None else None,
            "hosts": [{**h, "host": None} for h in snapshot["hosts"] or []]
            if snapshot["hosts"] is not None
            else None,
        }
    return SystemStatus(**snapshot)


def queue_view(db: Session, user: User) -> QueueView:
    running, pending, failed = _get_queue_docs(db, owner_id=user.id)
    held_batches = packet_hold.held_batch_ids(db)
    # Documents waiting for a split decision are listed once per email, under
    # blocked. Taken out before grouping, so none sits in a batch row.
    running, pending = (
        [d for d in docs if not waits_for_split(d, held_batches)]
        for docs in (running, pending)
    )
    raw_items = _build_queue_items(running, pending)
    requeue_waiting(raw_items)
    executing = [_queue_item(i) for i in raw_items if i["executing"]]
    queued = [_queue_item(i) for i in raw_items if not i["executing"]]
    blocked = [
        _split_item(db, user, *row)
        for row in split_decisions(db, user.id, held_batches)
    ]
    # A scan waiting for the user's cuts stays visible (and keeps the rail badge
    # lit) until it is confirmed, so closing the upload dialog never loses it.
    for item in map(_slicing_item, get_slicing_queue(db, owner_id=user.id)):
        if isinstance(item, BlockedItem):
            blocked.append(item)
        else:
            executing.append(item)
    failed_docs = [
        FailedDoc(
            doc_id=doc.id,
            batch_id=doc.ingest_batch_id,
            title=_doc_label(doc),
            stages=[FailedStage(**f) for f in failed_stages(doc)],
        )
        for doc in failed
    ]
    recent = [
        RecentStage(
            doc_id=doc.id,
            batch_id=doc.ingest_batch_id,
            title=_doc_label(doc),
            stage=row.stage,
            completed_at=ensure_utc(row.completed_at),
            duration_ms=(
                int((row.completed_at - row.started_at).total_seconds() * 1000)
                if row.started_at
                else None
            ),
        )
        for row, doc in recent_completed_stages(db, owner_id=user.id)
        if row.completed_at is not None
    ]
    gmail_import = gmail_import_status.recent_import_status(user.id)
    # Messages an import has yet to fetch are queued work too, so the rail badge
    # reflects them instead of showing idle while the import is between emails.
    awaiting = (
        max(0, gmail_import.total - gmail_import.done)
        if gmail_import and gmail_import.active
        else 0
    )
    return QueueView(
        counts=QueueCounts(
            executing=len(executing),
            queued=len(queued) + awaiting,
            blocked=len(blocked),
            failed=count_failed_docs(db, owner_id=user.id),
        ),
        executing=executing,
        queued=queued,
        blocked=blocked,
        failed=failed_docs,
        recent=recent,
        ai_calls=list_inflight(),
        system=_system_status(db, user),
        gmail_import=gmail_import,
    )


@router.get("", response_model=QueueView)
def worker_queue(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return queue_view(db, user)


@router.post("/retry-failed", response_model=QueueView)
@limiter.limit("5/minute")
def retry_failed(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    retry_failed_docs_for(db, user)
    return queue_view(db, user)
