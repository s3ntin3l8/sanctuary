import logging

import httpx
from celery.exceptions import SoftTimeLimitExceeded

from app.core.safe_error import describe_exception
from app.models.enums import PipelineStage
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(
    bind=True, max_retries=1, name="app.tasks.enrich_document.enrich_document_task"
)
def enrich_document_task(self, doc_id: int):
    """Run per-document AI enrichment, then enqueue relationship detection and cost rollup."""
    from app.dependencies import get_db_session
    from app.models.database import Document
    from app.models.enums import StageStatus
    from app.services.intelligence.document_enricher import enrich
    from app.services.pipeline_status import (
        mark_completed,
        mark_skipped,
        mark_started,
        reset_stage,
        schedule_retry,
        stages_dict,
    )

    _TERMINAL = {
        StageStatus.COMPLETED.value,
        StageStatus.FAILED.value,
        StageStatus.SKIPPED.value,
    }

    db = get_db_session()
    try:
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if doc:
            stages = stages_dict(doc)
            # Primary gate: BATCH_ANALYSIS must be terminal before ENRICH runs.
            # The enricher uses doc.role / doc.attributed_originator set by
            # batch analysis for cover-letter framing. An ENRICH that runs
            # early with stale STANDALONE context produces wrong output and
            # triggers the cascade-reset in analyze_batch.py:196 — which
            # cascades to CLAIMS/RELATIONSHIPS/ENTITIES and creates the
            # "clearing N stale claims" / "auto-merged duplicate" log storm.
            #
            # Skipping here is correct: when analyze_batch_task finishes it
            # calls _enrich_if_pending(doc_id) for every doc, which re-fires
            # this task with batch_analysis now terminal.
            #
            # Docs without a batch (manual uploads, ingest_batch_id IS NULL)
            # bypass batch_analysis entirely — their batch_analysis stage row
            # is SKIPPED at initialize-time, so this check passes immediately.
            batch_analysis_status = stages.get("batch_analysis", {}).get("status")
            if batch_analysis_status not in _TERMINAL:
                # Reset ENRICH back to PENDING (not SKIPPED) so that
                # _enrich_if_pending's CAS can reclaim it once batch_analysis
                # finishes. Marking SKIPPED here was the bug: claim_stage_for_dispatch
                # requires status='pending', so a SKIPPED row was silently dropped
                # and the doc was stranded. Matches generate_embedding_task which
                # leaves the stage PENDING on gate-block rather than marking SKIPPED.
                # force: this task owns the RUNNING ENRICH stage it is deferring.
                reset_stage(doc_id, PipelineStage.ENRICH, db, force=True)
                logger.info(
                    "Doc #%d: deferring enrich — batch_analysis not yet terminal "
                    "(status=%s); reset to PENDING for _enrich_if_pending redispatch",
                    doc_id,
                    batch_analysis_status,
                )
                return {
                    "status": "deferred",
                    "doc_id": doc_id,
                    "reason": "batch_analysis_not_completed",
                }

            # Secondary gate: skip enrichment when METADATA failed.
            # This prevents batch-dispatched enrichment from running against docs
            # that have no sender/tier/summary (pipeline would fly blind).
            metadata_status = stages.get("metadata", {}).get("status")
            if metadata_status == "failed":
                mark_skipped(doc_id, PipelineStage.ENRICH, db, reason="metadata_failed")
                logger.info("Doc #%d: skipping enrich — METADATA failed", doc_id)
                release_relationship_gate(doc_id)
                return {
                    "status": "skipped",
                    "doc_id": doc_id,
                    "reason": "metadata_failed",
                }
    finally:
        db.close()

    db = get_db_session()
    try:
        mark_started(doc_id, PipelineStage.ENRICH, db)
    finally:
        db.close()

    logger.info("Doc #%d: enrich started", doc_id)
    try:
        enrich(doc_id)
    except httpx.ReadTimeout as e:
        if self.request.retries < 1:
            logger.info("Doc #%d: enrich timeout — retrying once in 90s", doc_id)
            db = get_db_session()
            try:
                schedule_retry(
                    doc_id,
                    PipelineStage.ENRICH,
                    db,
                    error=f"timeout: {e}",
                    attempt=self.request.retries + 1,
                    max_attempts=1,
                    countdown=90,
                )
            finally:
                db.close()
            raise self.retry(exc=e, countdown=90, max_retries=1) from e
        logger.warning(
            "Doc #%d: enrich timeout after retry (%s) — marking failed",
            doc_id,
            describe_exception(e),
        )
        _fail_enrich_terminally(doc_id, f"timeout: {e}")
        _trigger_cost_rollup(doc_id)
        return {"status": "failed", "doc_id": doc_id, "error": str(e)}
    except httpx.ConnectError as e:
        # Backend not yet reachable (startup race, proxy restarting, etc.)
        # Retry quietly without a noisy ERROR traceback.
        if self.request.retries < self.max_retries:
            from app.services.ai_provider import chat_provider

            countdown = 30
            logger.warning(
                "Doc #%d: AI backend unreachable at %s (%s) — retry %d in %ds",
                doc_id,
                chat_provider.base_url,
                describe_exception(e),
                self.request.retries + 1,
                countdown,
            )
            db = get_db_session()
            try:
                schedule_retry(
                    doc_id,
                    PipelineStage.ENRICH,
                    db,
                    error=str(e),
                    attempt=self.request.retries + 1,
                    max_attempts=self.max_retries,
                    countdown=countdown,
                )
            finally:
                db.close()
            raise self.retry(exc=e, countdown=countdown) from e
        from app.services.ai_provider import chat_provider

        logger.error(
            "Doc #%d: AI backend unreachable at %s after all retries: %s",
            doc_id,
            chat_provider.base_url,
            describe_exception(e),
        )
        _fail_enrich_terminally(doc_id, f"connect: {e}")
        _trigger_cost_rollup(doc_id)
        return {"status": "failed", "doc_id": doc_id, "error": str(e)}
    except httpx.HTTPStatusError as e:
        # 4xx = client-side error — the exact same request will always fail.
        # Fail immediately without burning retries; 5xx may be transient so
        # we retry with backoff.
        #
        # Exception: when the 4xx body matches an LM-Studio-via-litellm
        # transient marker (model loading/unloading mid-stream, cold-start),
        # treat as transient — those clear within seconds and a retry will
        # succeed. _ai_call.is_transient_backend_error inspects the body
        # summary that _stream_response splices into the exception text.
        from app.services.intelligence._ai_call import is_transient_ai_http_error

        if not is_transient_ai_http_error(e):
            logger.error(
                "Doc #%d: AI returned HTTP %d — failing immediately (no retry): %s",
                doc_id,
                e.response.status_code,
                describe_exception(e),
            )
            _fail_enrich_terminally(doc_id, f"HTTP {e.response.status_code}: {e}")
            _trigger_cost_rollup(doc_id)
            return {"status": "failed", "doc_id": doc_id, "error": str(e)}
        # 5xx OR transient 4xx — retry with backoff. Call self.retry()
        # directly here rather than re-raising; a sibling `except Exception`
        # in this try-block can't catch an exception raised from inside
        # another except clause.
        if self.request.retries < self.max_retries:
            countdown = 60 * (self.request.retries + 1)
            logger.warning(
                "Doc #%d: AI returned HTTP %d (transient) — retry %d in %ds: %s",
                doc_id,
                e.response.status_code,
                self.request.retries + 1,
                countdown,
                describe_exception(e),
            )
            db = get_db_session()
            try:
                schedule_retry(
                    doc_id,
                    PipelineStage.ENRICH,
                    db,
                    error=str(e),
                    attempt=self.request.retries + 1,
                    max_attempts=self.max_retries,
                    countdown=countdown,
                )
            finally:
                db.close()
            raise self.retry(exc=e, countdown=countdown) from e
        # Retries exhausted on transient error — terminal failure.
        logger.error(
            "Doc #%d: AI returned HTTP %d after %d retries — marking failed: %s",
            doc_id,
            e.response.status_code,
            self.max_retries,
            describe_exception(e),
        )
        _fail_enrich_terminally(doc_id, f"HTTP {e.response.status_code}: {e}")
        _trigger_cost_rollup(doc_id)
        return {"status": "failed", "doc_id": doc_id, "error": str(e)}
    except SoftTimeLimitExceeded as e:
        # An Exception subclass — must come before the generic branch below
        # or it would be treated as a retryable system error, racing
        # self.retry()'s countdown against the imminent hard kill.
        logger.error(
            f"Doc {doc_id} enrich soft time limit exceeded: {describe_exception(e)}"
        )
        _fail_enrich_terminally(doc_id, f"soft time limit exceeded: {e}")
        _trigger_cost_rollup(doc_id)
        return {"status": "failed", "doc_id": doc_id, "error": str(e)}
    except Exception as e:
        logger.error(
            f"Doc {doc_id} enrichment task failed: {describe_exception(e)}",
            exc_info=True,
        )
        if self.request.retries < self.max_retries:
            countdown = 60 * (self.request.retries + 1)
            db = get_db_session()
            try:
                schedule_retry(
                    doc_id,
                    PipelineStage.ENRICH,
                    db,
                    error=str(e),
                    attempt=self.request.retries + 1,
                    max_attempts=self.max_retries,
                    countdown=countdown,
                )
            finally:
                db.close()
            raise self.retry(exc=e, countdown=countdown) from e

        # All retries exhausted — terminal failure.
        _fail_enrich_terminally(doc_id, str(e))
        _trigger_cost_rollup(doc_id)
        return {"status": "failed", "doc_id": doc_id, "error": str(e)}

    db = get_db_session()
    try:
        mark_completed(doc_id, PipelineStage.ENRICH, db)
        # `missing_proceeding` is only judged once ENRICH is completed.
        from app.models.database import Document
        from app.services.ingestion.service import refresh_review_reasons

        enriched = db.get(Document, doc_id)
        if enriched is not None:
            refresh_review_reasons(enriched, db)
    finally:
        db.close()

    copy_of = _link_copies(doc_id)

    logger.info("Doc #%d: enrich complete — dispatching downstream stages", doc_id)

    if copy_of is None:
        _dispatch_relationships(doc_id)
        # CLAIMS and ENTITIES need only ENRICH's output; neither waits on the
        # relationships gate.
        _dispatch_if_pending(doc_id, PipelineStage.CLAIMS)
    else:
        logger.info(
            "Doc #%d: copy of #%d — relationships and claims skipped", doc_id, copy_of
        )
        # CLAIMS never runs for it, but its summary and action items still
        # deserve a second opinion (the verifier's scope gate decides).
        from app.tasks.verify import maybe_verify_skipped_document

        maybe_verify_skipped_document(doc_id)
    _dispatch_if_pending(doc_id, PipelineStage.ENTITIES)
    # Later documents of this case may have been waiting for this one's ENRICH.
    release_relationship_gate(doc_id)

    _trigger_cost_rollup(doc_id)

    return {"status": "success", "doc_id": doc_id}


def _link_copies(doc_id: int) -> int | None:
    """Link this document to the earlier one it copies (and any earlier-processed
    copies of it) and take the copies out of the analysis. Returns the original's
    id when this document is itself a copy. Best effort: a failure here must not
    fail an enrichment that already succeeded."""
    from app.dependencies import get_db_session
    from app.models.database import Document
    from app.services.intelligence.copy_detector import detect_and_link, quiet_copy

    db = get_db_session()
    try:
        doc = db.get(Document, doc_id)
        if doc is None:
            return None
        outcome = detect_and_link(db, doc)
        if outcome.original_id is not None:
            quiet_copy(db, doc)
        for copy_id in outcome.copy_ids:
            copy = db.get(Document, copy_id)
            if copy is not None:
                quiet_copy(db, copy)
        db.commit()
        return outcome.original_id
    except Exception:
        logger.warning("Doc #%d: copy detection failed", doc_id, exc_info=True)
        db.rollback()
        return None
    finally:
        db.close()


def _task_for_stage(stage: PipelineStage):
    """Map a pipeline stage to the Celery task that runs it."""
    if stage == PipelineStage.RELATIONSHIPS:
        from app.tasks.detect_relationships import detect_relationships_task

        return detect_relationships_task
    if stage == PipelineStage.CLAIMS:
        from app.tasks.extract_claims import extract_claims_task

        return extract_claims_task
    if stage == PipelineStage.ENTITIES:
        from app.tasks.extract_entities import extract_entities_task

        return extract_entities_task
    raise ValueError(f"No task mapping for stage {stage}")


def _dispatch_safely(doc_id: int, stage: PipelineStage) -> None:
    """Dispatch the task for `stage`; on broker failure mark the stage failed
    instead of leaving it stuck in PENDING."""
    from app.dependencies import get_db_session
    from app.services.pipeline_status import mark_failed

    task = _task_for_stage(stage)
    try:
        task.delay(doc_id)
    except Exception as e:
        logger.error(
            "Doc #%d: dispatch of %s failed — marking stage failed: %s",
            doc_id,
            stage.value,
            describe_exception(e),
            exc_info=True,
        )
        db = get_db_session()
        try:
            mark_failed(doc_id, stage, db, error=f"dispatch failed: {e}")
        finally:
            db.close()


def _dispatch_if_pending(doc_id: int, stage: PipelineStage) -> None:
    """Atomically claim a pending stage and fire its task — prevents fan-out from
    concurrent enrich retries. Dispatch failures mark the stage failed."""
    from app.dependencies import get_db_session
    from app.services.pipeline_status import claim_stage_for_dispatch

    db = get_db_session()
    try:
        claimed = claim_stage_for_dispatch(doc_id, stage, db)
    finally:
        db.close()
    if claimed:
        _dispatch_safely(doc_id, stage)


def _dispatch_relationships(doc_id: int) -> None:
    """Start relationship detection, unless an earlier document of the case is
    still being enriched: then leave the stage PENDING (with the reason) and let
    ``release_relationship_gate`` start it once that document is done. Detection
    links a document to its predecessors, so it must see them enriched; every
    other stage runs without waiting."""
    from app.dependencies import get_db_session
    from app.services.pipeline_status import (
        hold_relationships,
        relationships_gate_open,
    )

    db = get_db_session()
    try:
        if not relationships_gate_open(db, doc_id):
            hold_relationships(db, doc_id)
            logger.info(
                "Doc #%d: relationships held until earlier documents are enriched",
                doc_id,
            )
            return
    finally:
        db.close()
    _dispatch_if_pending(doc_id, PipelineStage.RELATIONSHIPS)


def release_relationship_gate(doc_id: int) -> None:
    """``doc_id``'s ENRICH just reached a terminal state: start the held
    RELATIONSHIPS stages of its case whose predecessors are now all enriched.
    Each start goes through the same pending→running claim as any dispatch, so
    concurrent releases (or the recovery sweep) can't start one twice."""
    from app.dependencies import get_db_session
    from app.models.database import Document
    from app.services.pipeline_status import (
        held_relationship_doc_ids,
        relationship_gate_case_id,
        relationships_gate_open,
    )

    db = get_db_session()
    try:
        doc = db.get(Document, doc_id)
        case_id = relationship_gate_case_id(db, doc) if doc else None
        ready = (
            [
                held_id
                for held_id in held_relationship_doc_ids(db, case_id)
                if relationships_gate_open(db, held_id)
            ]
            if case_id
            else []
        )
    finally:
        db.close()
    for held_id in ready:
        _dispatch_if_pending(held_id, PipelineStage.RELATIONSHIPS)


def _fail_enrich_terminally(doc_id: int, error: str) -> None:
    """Mark ENRICH failed and cascade the failure to RELATIONSHIPS/CLAIMS/
    ENTITIES, then make sure the case-brief CAS gets a chance to fire for
    this doc.

    Called from every ENRICH exhausted-retries branch. Dispatching
    RELATIONSHIPS/ENTITIES afterward (the previous behaviour on two of these
    branches) was actively counterproductive: detect_relationships_task's
    own ENRICH gate sees ENRICH != completed and re-skips with a gate-block
    reason ("enrich_not_completed") — which claim_case_brief_for_dispatch
    treats as "still in flight, will retry," undoing the cascade's terminal
    FAILED state. The cascade alone is sufficient; nothing downstream should
    be (re-)dispatched for this doc once ENRICH is terminally failed.
    """
    from app.dependencies import get_db_session
    from app.services.intelligence.orchestrator import trigger_case_brief_if_ready
    from app.services.pipeline_status import mark_failed_with_cascade

    db = get_db_session()
    try:
        mark_failed_with_cascade(doc_id, PipelineStage.ENRICH, db, error=error)
    finally:
        db.close()
    release_relationship_gate(doc_id)
    trigger_case_brief_if_ready(doc_id)


def _trigger_cost_rollup(doc_id: int) -> None:
    from app.config import SessionLocal
    from app.models.database import Document
    from app.services.case_service import recompute_total_cost_exposure

    db = SessionLocal()
    try:
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if doc and doc.case_id and doc.case_id != "_TRIAGE":
            recompute_total_cost_exposure(doc.case_id, db)
    except Exception as e:
        logger.warning(f"Cost rollup failed for doc {doc_id}: {describe_exception(e)}")
    finally:
        db.close()
