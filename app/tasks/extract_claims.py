import logging

import httpx
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.exc import OperationalError as SA_OperationalError

from app.core.safe_error import describe_exception
from app.models.enums import PipelineStage
from app.services.pipeline_status import is_db_locked, stages_dict
from app.tasks.ai_retry import retry_if_transient_ai_error
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)


def _queue_verification(doc_id: int, *, skipped: bool = False) -> None:
    """Opt-in second opinion by the verifier model; queued only when the
    switch is on and the document's case is in its scope. A skipped CLAIMS
    stage leaves no marker of its own, so it is queued once per summary."""
    from app.tasks.verify import maybe_verify_document, maybe_verify_skipped_document

    if skipped:
        maybe_verify_skipped_document(doc_id)
    else:
        maybe_verify_document(doc_id)


@celery_app.task(
    bind=True, max_retries=3, name="app.tasks.extract_claims.extract_claims_task"
)
def extract_claims_task(self, doc_id: int):
    """Extract factual/legal/procedural claims from a document and link evidence to existing claims."""
    from app.dependencies import get_db_session
    from app.models.database import Document
    from app.models.enums import StageStatus
    from app.services.intelligence.claim_extractor import extract
    from app.services.intelligence.copy_detector import is_copy
    from app.services.intelligence.orchestrator import trigger_case_brief_if_ready
    from app.services.pipeline_status import (
        mark_completed,
        mark_failed,
        mark_skipped,
        mark_started,
    )

    # Gate: CLAIMS uses doc.ai_summary — must have been written by ENRICH.
    # Check before mark_started so the stage is not recorded as "started" for a skip.
    db = get_db_session()
    try:
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if doc is None:
            mark_skipped(doc_id, PipelineStage.CLAIMS, db, reason="document_not_found")
            logger.info("Doc #%d: claims skipped (document_not_found)", doc_id)
            trigger_case_brief_if_ready(doc_id)
            return {
                "status": "skipped",
                "doc_id": doc_id,
                "reason": "document_not_found",
            }
        stages = stages_dict(doc)
        enrich_status = stages.get(PipelineStage.ENRICH.value, {}).get("status")
        if enrich_status != StageStatus.COMPLETED.value:
            mark_skipped(
                doc_id, PipelineStage.CLAIMS, db, reason="enrich_not_completed"
            )
            logger.info("Doc #%d: claims skipped (enrich_not_completed)", doc_id)
            trigger_case_brief_if_ready(doc_id)
            return {
                "status": "skipped",
                "doc_id": doc_id,
                "reason": "enrich_not_completed",
            }
        if is_copy(db, doc_id):
            mark_skipped(doc_id, PipelineStage.CLAIMS, db, reason="copy_of")
            logger.info("Doc #%d: claims skipped (copy_of)", doc_id)
            # ENRICH completed, so the summary and action items still deserve
            # a second opinion.
            _queue_verification(doc_id, skipped=True)
            trigger_case_brief_if_ready(doc_id)
            return {"status": "skipped", "doc_id": doc_id, "reason": "copy_of"}
        if not doc.ai_summary_created_at:
            mark_skipped(doc_id, PipelineStage.CLAIMS, db, reason="missing_ai_summary")
            logger.info("Doc #%d: claims skipped (missing_ai_summary)", doc_id)
            trigger_case_brief_if_ready(doc_id)
            return {
                "status": "skipped",
                "doc_id": doc_id,
                "reason": "missing_ai_summary",
            }
    finally:
        db.close()

    db = get_db_session()
    try:
        mark_started(doc_id, PipelineStage.CLAIMS, db)
    finally:
        db.close()

    logger.info("Doc #%d: claims started", doc_id)
    try:
        skipped = extract(doc_id)
    except SA_OperationalError as e:
        if is_db_locked(e) and self.request.retries < self.max_retries:
            countdown = 30 * (self.request.retries + 1)
            logger.warning(
                "Doc #%d: db locked — retry %d in %ds",
                doc_id,
                self.request.retries + 1,
                countdown,
            )
            db = get_db_session()
            try:
                from app.services.pipeline_status import schedule_retry

                schedule_retry(
                    doc_id,
                    PipelineStage.CLAIMS,
                    db,
                    error=str(e),
                    attempt=self.request.retries + 1,
                    max_attempts=self.max_retries,
                    countdown=countdown,
                )
            finally:
                db.close()
            raise self.retry(exc=e, countdown=countdown) from e
        logger.error(
            f"Doc {doc_id} claim extraction task failed: {describe_exception(e)}",
            exc_info=True,
        )
        db = get_db_session()
        try:
            mark_failed(doc_id, PipelineStage.CLAIMS, db, error=str(e))
        finally:
            db.close()
        logger.info("Doc #%d: claims failed — still triggering case brief", doc_id)
        trigger_case_brief_if_ready(doc_id)
        return {"status": "failed", "doc_id": doc_id, "error": str(e)}
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        logger.error(
            "Doc #%d: AI backend unreachable: %s", doc_id, describe_exception(e)
        )
        db = get_db_session()
        try:
            mark_failed(doc_id, PipelineStage.CLAIMS, db, error=str(e))
        finally:
            db.close()
        logger.info("Doc #%d: claims failed — still triggering case brief", doc_id)
        trigger_case_brief_if_ready(doc_id)
        return {"status": "failed", "doc_id": doc_id, "error": str(e)}
    except SoftTimeLimitExceeded as e:
        # An Exception subclass — must come before the generic branch below
        # or it would be treated as a retryable system error, racing
        # self.retry()'s countdown against the imminent hard kill.
        logger.error(
            f"Doc {doc_id} claims soft time limit exceeded: {describe_exception(e)}"
        )
        db = get_db_session()
        try:
            mark_failed(
                doc_id, PipelineStage.CLAIMS, db, error=f"soft time limit exceeded: {e}"
            )
        finally:
            db.close()
        logger.info(
            "Doc #%d: claims failed (soft time limit) — still triggering case brief",
            doc_id,
        )
        trigger_case_brief_if_ready(doc_id)
        return {"status": "failed", "doc_id": doc_id, "error": str(e)}
    except Exception as e:
        retry_if_transient_ai_error(self, doc_id, PipelineStage.CLAIMS, e)
        logger.error(
            f"Doc {doc_id} claim extraction task failed: {describe_exception(e)}",
            exc_info=True,
        )
        db = get_db_session()
        try:
            mark_failed(doc_id, PipelineStage.CLAIMS, db, error=str(e))
        finally:
            db.close()
        logger.info("Doc #%d: claims failed — still triggering case brief", doc_id)
        trigger_case_brief_if_ready(doc_id)
        return {"status": "failed", "doc_id": doc_id, "error": str(e)}

    verify = False
    verify_skipped = False
    db = get_db_session()
    try:
        if skipped == "recent_extraction":
            # The debounced run's claims are authoritative; reporting "skipped"
            # would contradict the grounds already attached to the document.
            mark_completed(doc_id, PipelineStage.CLAIMS, db)
        elif skipped:
            mark_skipped(doc_id, PipelineStage.CLAIMS, db, reason=skipped)
            # A relay, administrative letter or similar still has an AI summary
            # and action items to check, once per summary.
            verify = verify_skipped = True
        else:
            mark_completed(doc_id, PipelineStage.CLAIMS, db)
            verify = True
            from app.services.ingestion.service import refresh_review_reasons

            doc = db.query(Document).filter(Document.id == doc_id).first()
            if doc:
                refresh_review_reasons(doc, db)
    finally:
        db.close()

    logger.info(
        "Doc #%d: claims %s",
        doc_id,
        f"skipped ({skipped})" if skipped else "complete",
    )
    # (A debounced `recent_extraction` run was already verified: no queue.)
    if verify:
        _queue_verification(doc_id, skipped=verify_skipped)
    trigger_case_brief_if_ready(doc_id)
    return {"status": "success", "doc_id": doc_id}
