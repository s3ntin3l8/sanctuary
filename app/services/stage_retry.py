"""Re-run one pipeline stage of a document (the per-stage Retry button).

Shared by ``POST /documents/{id}/pipeline/{stage}/retry``, the whole-document and
bundle retries (``retry_document``, ``retry_batch``), the MCP ``retry_processing``
tool and the second-opinion confirm of an ``ocr_text`` finding (an EXTRACT retry). Knows nothing about
HTTP: a refusal raises :class:`RetryRefused`.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models.database import Document, IngestBatch
from app.models.enums import PipelineStage
from app.services.pipeline_status import (
    STAGE_REGISTRY,
    get_upstream_blocking,
    reset_all_stages,
    reset_stage,
    retry_on_db_locked,
    stages_dict,
)
from app.services.triage_retry import (
    dispatch_batch_retry,
    dispatch_pipeline_retry,
    rearm_batch_barriers,
    reset_batch_for_retry,
)


class RetryRefused(Exception):
    """The stage cannot be retried now (HTTP 409 equivalent)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def lock_document_row(doc_id: int, db: Session) -> None:
    db.execute(
        text("SELECT id FROM documents WHERE id = :doc_id FOR UPDATE"),
        {"doc_id": doc_id},
    )


def retry_document_stage(db: Session, doc: Document, stage: PipelineStage) -> None:
    """Reset ``stage`` (BATCH_ANALYSIS: every failed sibling of the batch) and
    dispatch it again; an EXTRACT retry re-arms the batch barriers first."""
    lock_document_row(doc.id, db)
    db.refresh(doc)
    stages = stages_dict(doc)
    current = (stages.get(stage.value) or {}).get("status")
    if current in ("running", "retrying"):
        raise RetryRefused("in_flight", f"Stage '{stage.value}' is already {current}.")
    blocking = get_upstream_blocking(stage, stages)
    if blocking:
        labels = ", ".join(STAGE_REGISTRY[PipelineStage(b)].label for b in blocking)
        raise RetryRefused(
            "upstream_running",
            f"Waiting for {labels} — {STAGE_REGISTRY[stage].label} re-runs automatically afterwards.",
        )
    if stage == PipelineStage.BATCH_ANALYSIS and doc.ingest_batch_id:
        siblings = (
            db.query(Document)
            .filter(Document.ingest_batch_id == doc.ingest_batch_id)
            .all()
        )
        reset_any = False
        claimed_since_read: list[int] = []
        for sibling in siblings:
            if (stages_dict(sibling).get("batch_analysis") or {}).get(
                "status"
            ) == "failed":
                if reset_stage(sibling.id, PipelineStage.BATCH_ANALYSIS, db):
                    reset_any = True
                else:
                    claimed_since_read.append(sibling.id)
        if claimed_since_read and not reset_any:
            # Every failed sibling was re-claimed by another dispatcher after the
            # read above: that retry is already running, don't start a second.
            raise RetryRefused(
                "in_flight",
                "Batch analysis is already being retried "
                f"(documents {', '.join(map(str, claimed_since_read))}).",
            )
    elif not reset_stage(doc.id, stage, db):
        # A dispatcher claimed the stage after the status check above.
        raise RetryRefused("in_flight", f"Stage '{stage.value}' is already running.")
    if stage == PipelineStage.EXTRACT and doc.ingest_batch_id:
        rearm_batch_barriers(doc.ingest_batch_id, db)
    db.refresh(doc)
    dispatch_pipeline_retry(doc.id, doc.ingest_batch_id, stage, db)


def retry_document(db: Session, doc: Document) -> None:
    """Reset every stage of ``doc`` and start again from EXTRACT.

    All-or-nothing: a running stage refuses the retry with nothing reset."""

    def _do_reset() -> list[str]:
        lock_document_row(doc.id, db)
        db.refresh(doc)
        # Atomic with the in-flight check: returns the running stage keys
        # (nothing reset) or [] after resetting everything.
        return reset_all_stages(doc.id, db)

    try:
        running = retry_on_db_locked(_do_reset, db)
    except OperationalError as exc:
        raise RetryRefused(
            "worker_busy", "Worker busy — try again in a moment."
        ) from exc
    if running:
        raise RetryRefused("in_flight", "Stage(s) still running: " + ", ".join(running))
    if doc.ingest_batch_id:
        batch = db.get(IngestBatch, doc.ingest_batch_id)
        if batch is not None and batch.meta:
            meta = dict(batch.meta)
            meta.pop("reload_fired", None)
            batch.meta = meta
            db.commit()
        # Commits on its own; must run before the EXTRACT dispatch below.
        rearm_batch_barriers(doc.ingest_batch_id, db)
    db.refresh(doc)
    dispatch_pipeline_retry(doc.id, doc.ingest_batch_id, PipelineStage.EXTRACT, db)


def retry_batch(db: Session, batch: IngestBatch) -> list[int]:
    """Re-extract and re-run every AI stage of every document of the bundle.

    Returns the ids of the documents queued; a running stage refuses it all."""

    def _do_reset():
        result = reset_batch_for_retry(batch, db)
        if result != -1:
            db.commit()
        return result

    try:
        items = retry_on_db_locked(_do_reset, db)
    except OperationalError as exc:
        raise RetryRefused(
            "worker_busy", "Worker busy — try again in a moment."
        ) from exc
    if items == -1:
        raise RetryRefused("in_flight", "A pipeline stage is actively running.")
    dispatch_batch_retry(items, db)
    return [doc_id for doc_id, _batch_id, _stage in items]
