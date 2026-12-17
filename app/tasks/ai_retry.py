"""Shared Celery retry for transient AI HTTP errors (5xx, warm-up 4xx)."""

import logging

import httpx

from app.core.safe_error import describe_exception
from app.dependencies import get_db_session
from app.models.enums import PipelineStage
from app.services.ai_provider import AiStreamError
from app.services.intelligence._ai_call import is_transient_ai_http_error
from app.services.pipeline_status import schedule_retry

logger = logging.getLogger(__name__)


def retry_if_transient_ai_error(
    task, doc_id: int, stage: PipelineStage, exc: Exception
) -> None:
    """Re-queue ``task`` with linear backoff when ``exc`` is a transient AI HTTP
    error (or a stream the server ended with an error) and retries remain;
    otherwise return so the caller fails the stage.

    Raises ``celery.exceptions.Retry`` on the retry path. Call from inside the
    task's generic ``except Exception`` branch — a sibling ``except`` clause
    cannot catch an exception raised from another one.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        if not is_transient_ai_http_error(exc):
            return
        what = f"HTTP {exc.response.status_code}"
    elif isinstance(exc, AiStreamError):
        what = "a stream error"
    else:
        return
    if task.request.retries >= task.max_retries:
        return
    countdown = 60 * (task.request.retries + 1)
    logger.warning(
        "Doc #%d: %s AI returned %s (transient) — retry %d in %ds: %s",
        doc_id,
        stage.value,
        what,
        task.request.retries + 1,
        countdown,
        describe_exception(exc),
    )
    db = get_db_session()
    try:
        schedule_retry(
            doc_id,
            stage,
            db,
            error=str(exc),
            attempt=task.request.retries + 1,
            max_attempts=task.max_retries,
            countdown=countdown,
        )
    finally:
        db.close()
    raise task.retry(exc=exc, countdown=countdown) from exc
