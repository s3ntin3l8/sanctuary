import logging

from app.core.async_utils import run_async
from app.core.safe_error import describe_exception
from app.models.enums import PipelineStage
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(
    bind=True,
    max_retries=3,
    name="app.tasks.generate_embedding.generate_embedding_task",
)
def generate_embedding_task(self, doc_id: int, put_back_since: float | None = None):
    """Generate and store vector embedding for a document.

    Runs on ``ai`` while the embedding host is the chat host, else on
    ``remote`` (``app/tasks/host_routing.py``). ``put_back_since`` is set while
    the embedding host was full on ``remote``: nothing about the document
    changes then, only the task is sent again.
    """
    from app.dependencies import get_db_session
    from app.models.database import Document
    from app.models.enums import StageStatus
    from app.services.pipeline_status import stages_dict
    from app.tasks.host_routing import admitted, host_for_task, moved_to_right_queue

    if moved_to_right_queue(self, (doc_id,), put_back_since):
        return {"status": "moved", "doc_id": doc_id}

    _TERMINAL = {
        StageStatus.COMPLETED.value,
        StageStatus.FAILED.value,
        StageStatus.SKIPPED.value,
    }

    # Dependency gate: METADATA must be terminal before EMBEDDINGS runs.
    # EMBEDDINGS reads doc.content (from EXTRACT) and uses doc.title
    # (from METADATA). process_document_task already dispatches EMBEDDINGS
    # only after METADATA-done; this gate is the safety net for any other
    # caller (dispatch_pipeline_retry checks this same condition before
    # dispatching, but a task run directly — e.g. by a stale queued message
    # from before that check existed, or a future caller that doesn't go
    # through dispatch_pipeline_retry — still needs its own defense here).
    #
    # Return early WITHOUT marking the stage — leave it PENDING so
    # process_document_task's claim_stage_for_dispatch (line 151-160)
    # picks it up again after METADATA completes. Marking SKIPPED would
    # break the re-dispatch (claim_stage_for_dispatch only claims pending
    # rows) and lose the embedding for this doc forever.
    db = get_db_session()
    try:
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if doc:
            stages = stages_dict(doc)
            metadata_status = stages.get("metadata", {}).get("status")
            if metadata_status not in _TERMINAL:
                logger.info(
                    "Doc #%d: deferring embeddings — METADATA not yet terminal "
                    "(status=%s); process_document_task will redispatch on completion",
                    doc_id,
                    metadata_status,
                )
                return {
                    "status": "deferred",
                    "doc_id": doc_id,
                    "reason": "metadata_not_completed",
                }
    finally:
        db.close()

    # The host's slot comes before mark_started: a document put back for a
    # full host still shows as waiting.
    with admitted(
        self, host_for_task(self.name), (doc_id,), put_back_since, doc_ids=(doc_id,)
    ) as go:
        if not go:
            # The claim stays; dating it keeps the recovery sweep from
            # resetting and dispatching it a second time while it waits.
            _touch_claim(doc_id)
            return {"status": "put_back", "doc_id": doc_id}
        return _embed_document(self, doc_id)


def _touch_claim(doc_id: int) -> None:
    from app.dependencies import get_db_session
    from app.services.pipeline_status import touch_dispatch_claim

    db = get_db_session()
    try:
        touch_dispatch_claim(doc_id, PipelineStage.EMBEDDINGS, db)
    finally:
        db.close()


def _embed_document(self, doc_id: int) -> dict:
    from app.dependencies import get_db_session
    from app.services.embeddings import generate_embedding
    from app.services.pipeline_status import (
        mark_completed,
        mark_failed,
        mark_started,
        schedule_retry,
    )

    db = get_db_session()
    try:
        mark_started(doc_id, PipelineStage.EMBEDDINGS, db)
    finally:
        db.close()

    logger.info("Doc #%d: embeddings started", doc_id)
    try:
        run_async(generate_embedding(doc_id))
    except Exception as e:
        logger.error(
            f"Embedding failed for doc {doc_id}: {describe_exception(e)}", exc_info=True
        )
        if self.request.retries < self.max_retries:
            countdown = 60 * (self.request.retries + 1)
            db2 = get_db_session()
            try:
                schedule_retry(
                    doc_id,
                    PipelineStage.EMBEDDINGS,
                    db2,
                    error=str(e),
                    attempt=self.request.retries + 1,
                    max_attempts=self.max_retries,
                    countdown=countdown,
                )
            finally:
                db2.close()
            # No put-back time: a failed attempt starts over.
            raise self.retry(exc=e, countdown=countdown, kwargs={}) from e

        # All retries exhausted — terminal failure.
        db2 = get_db_session()
        try:
            mark_failed(doc_id, PipelineStage.EMBEDDINGS, db2, error=str(e))
        finally:
            db2.close()
        return {"status": "failed", "doc_id": doc_id, "error": str(e)}

    db3 = get_db_session()
    try:
        mark_completed(doc_id, PipelineStage.EMBEDDINGS, db3)
    finally:
        db3.close()

    logger.info("Doc #%d: embeddings complete", doc_id)
    return {"status": "success", "doc_id": doc_id}


@celery_app.task(
    bind=True,
    name="app.tasks.generate_embedding.reindex_all_embeddings_task",
)
def reindex_all_embeddings_task(self, put_back_since: float | None = None):
    """Regenerate embeddings for every doc with content, then every claim
    with text. Writes doc progress to UserSettings.reindex_job so the HTMX
    poller in Settings → AI can render a live bar — claims have no such bar
    (a secondary, background concern after the resize, not surfaced in the
    same job dict/template contract).

    The HTTP route handles the embedding-column resize DDL for both
    document_chunks and claims synchronously before dispatching this task,
    so this task only loops over rows.

    On ``ai`` its requests wait for their slot in place; on ``remote`` the task
    is put back while the host is full (each request then takes its own slot). A task started on the
    wrong queue for the current settings is only sent to the right one.
    """
    from app.tasks.host_routing import admitted, host_for_task, moved_to_right_queue

    if moved_to_right_queue(self, (), put_back_since):
        return {"status": "moved"}

    # On ``remote`` a full host puts the bulk job back instead of holding an
    # ingest process while it waits. It holds no slot between its requests:
    # one held for the whole job would starve OCR and new documents on the host.
    with admitted(self, host_for_task(self.name), (), put_back_since, hold=False) as go:
        if not go:
            return {"status": "put_back"}
        return _reindex_all(self)


def _reindex_all(self) -> dict:
    from app.dependencies import get_db_session
    from app.services.claim_embedding import reindex_all_claims
    from app.services.embeddings import reindex_all_docs
    from app.services.user_settings_service import (
        set_reindex_done,
        set_reindex_failed,
        update_reindex_progress,
    )

    db = get_db_session()
    try:

        def _on_progress(*, reindexed: int, failed: int) -> None:
            update_reindex_progress(db, reindexed=reindexed, failed=failed)
            db.commit()

        try:
            result = run_async(reindex_all_docs(db, progress_cb=_on_progress))
        except Exception as exc:
            logger.exception("reindex_all_embeddings_task failed")
            db.rollback()
            set_reindex_failed(db, str(exc))
            db.commit()
            raise

        set_reindex_done(db)
        db.commit()

        try:
            claims_result = run_async(reindex_all_claims(db))
            result["claims_total"] = claims_result["total"]
            result["claims_reindexed"] = claims_result["reindexed"]
            result["claims_failed"] = claims_result["failed"]
        except Exception:
            # Docs already succeeded and the job is already marked done —
            # a claims-reindex failure here shouldn't flip the whole job to
            # failed. A per-claim embed failure inside reindex_all_claims's
            # own loop is already recorded via embedding_failed_at, so
            # retry_failed_claim_embeddings_task (beat-scheduled) picks
            # those up — but a failure here means reindex_all_claims itself
            # raised (its batch-fetch query, or a re-raised
            # SoftTimeLimitExceeded), which can leave any not-yet-processed
            # claim with neither an embedding nor embedding_failed_at set,
            # with no automatic retry path for those.
            logger.exception("reindex_all_embeddings_task: claim reindex pass failed")

        return result
    finally:
        db.close()
