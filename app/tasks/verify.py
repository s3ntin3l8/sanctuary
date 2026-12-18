"""Verifier tasks: a second model checks the local AI's output.

They run on ``ai`` while the verifier's host is the chat host, else on ``remote``
(``app/tasks/host_routing.py``): on ``remote`` a full host puts the task back
(same arguments, the document's ``verification_queued_for`` marker untouched),
a changed setup moves it to the other queue. Either way the task starts over
and ``verifier_for_case`` is checked again right before the request.

Every task re-checks the verifier's switch and scope when it runs (it may have
changed since they were queued); out of scope means no request. They never
raise: a failed verification only leaves fewer findings, never a failed stage.

With ``verifier_batch`` on and an Anthropic endpoint the automatic checks and
"Verify" on a case do not send anything: they record a pending check that the
beat task (``app/tasks/verify_batch.py``) sends as a message batch. That is
decided before the host admission, so no slot is taken for it; only a person's
request for one document (``force``) still goes out at once.
"""

from __future__ import annotations

import logging

from app.core.safe_error import describe_exception
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)


def _hosted(task, args: tuple, since: float | None, doc_ids: tuple[int, ...] = ()):
    """None when the task was sent to the other queue (it must return), else
    the context that holds its host's slot or puts it back."""
    from app.tasks.host_routing import admitted, host_for_task, moved_to_right_queue

    if moved_to_right_queue(task, args, since):
        return None
    return admitted(task, host_for_task(task.name), args, since, doc_ids=doc_ids)


@celery_app.task(bind=True, name="app.tasks.verify.verify_document_task")
def verify_document_task(
    self, doc_id: int, force: bool = False, put_back_since: float | None = None
) -> dict:
    """``force`` re-sends a request the verifier already answered (a person asked
    about this document); it survives a put-back or a move to another queue."""
    args = (doc_id, True) if force else (doc_id,)
    if not force:
        queued = _queue_for_batch(doc_id=doc_id)
        if queued is not None:
            return queued
    admission = _hosted(self, args, put_back_since, (doc_id,))
    if admission is None:
        return {"status": "moved", "doc_id": doc_id}
    with admission as go:
        if not go:
            return {"status": "put_back", "doc_id": doc_id}
        return _verify_document(doc_id, force)


def _queue_for_batch(
    *,
    doc_id: int | None = None,
    case_id: str | None = None,
    brief_case_id: str | None = None,
) -> dict | None:
    """Record the check for the next message batch instead of sending it, when
    batch mode applies (switch on, in scope, Anthropic endpoint); None when it
    does not and the task goes on as before. Never raises: a check that could
    not be recorded is not sent at once either (the opt-in is for a batch)."""
    from app.dependencies import get_db_session
    from app.services.ai_config import get_verifier_settings
    from app.services.intelligence import verifier, verifier_batch

    db = get_db_session()
    try:
        if not get_verifier_settings(db).batch:
            return None
        if doc_id is not None:
            if not verifier_batch.enqueue_document(db, doc_id):
                return None
            return {"status": "queued", "doc_id": doc_id}
        if brief_case_id is not None:
            if verifier.brief_already_checked(db, brief_case_id):
                return None  # the direct path reports it as skipped
            if not verifier_batch.enqueue_brief(db, brief_case_id):
                return None
            return {"status": "queued", "case_id": brief_case_id}
        assert case_id is not None
        # "Verify" on a case: the brief always, then every document with text.
        brief = verifier_batch.enqueue_brief(db, case_id)
        documents = 0
        for d_id in verifier.case_document_ids(db, case_id):
            documents += verifier_batch.enqueue_document(db, d_id)
        if not brief and not documents:
            return None
        return {
            "status": "queued",
            "case_id": case_id,
            "brief_queued": brief,
            "documents": documents,
        }
    except Exception as exc:
        db.rollback()
        logger.error("Could not queue a batch check: %s", describe_exception(exc))
        if doc_id is not None:
            _clear_queued_marker(doc_id)
        return {"status": "failed"}
    finally:
        db.close()


def _verify_document(doc_id: int, force: bool = False) -> dict:
    from app.dependencies import get_db_session
    from app.services.intelligence.verifier import verify_document

    db = get_db_session()
    try:
        result = verify_document(db, doc_id, force=force)
    except Exception as exc:
        db.rollback()
        logger.error(
            "Doc #%d: verification failed: %s", doc_id, describe_exception(exc)
        )
        _clear_queued_marker(doc_id)
        return {"status": "failed", "doc_id": doc_id}
    finally:
        db.close()
    if result.failed:
        _clear_queued_marker(doc_id)
        return {"status": "failed", "doc_id": doc_id}
    if result.unchanged:
        # Already checked: the marker keeps this summary from being queued again.
        return {"status": "unchanged", "doc_id": doc_id, "recorded": 0}
    if not result.called:
        # Nothing was sent (verifier off, out of scope): a later dispatch may
        # queue this summary again once the verifier is back.
        _clear_queued_marker(doc_id)
    return {
        "status": "done" if result.called else "skipped",
        "doc_id": doc_id,
        "recorded": result.recorded,
    }


@celery_app.task(bind=True, name="app.tasks.verify.verify_case_task")
def verify_case_task(self, case_id: str, put_back_since: float | None = None) -> dict:
    """The case brief, then each of the case's documents (one task each)."""
    queued = _queue_for_batch(case_id=case_id)
    if queued is not None:
        return queued
    admission = _hosted(self, (case_id,), put_back_since)
    if admission is None:
        return {"status": "moved", "case_id": case_id}
    with admission as go:
        if not go:
            return {"status": "put_back", "case_id": case_id}
        return _verify_case(case_id)


def _verify_case(case_id: str) -> dict:
    from app.dependencies import get_db_session
    from app.services.ai_config import DOCUMENT_VERIFIER_GROUPS, verifier_for_case
    from app.services.intelligence.verifier import case_document_ids, verify_case_brief

    db = get_db_session()
    try:
        brief = verify_case_brief(db, case_id)
        doc_ids = (
            case_document_ids(db, case_id)
            if verifier_for_case(db, case_id, DOCUMENT_VERIFIER_GROUPS)
            else []
        )
    except Exception as exc:
        db.rollback()
        logger.error(
            "Case %s: verification failed: %s", case_id, describe_exception(exc)
        )
        return {"status": "failed", "case_id": case_id}
    finally:
        db.close()
    for doc_id in doc_ids:
        verify_document_task.delay(doc_id)
    return {
        "status": "done",
        "case_id": case_id,
        "brief_checked": brief.called and not brief.failed,
        "brief_failed": brief.failed,
        "documents": len(doc_ids),
    }


@celery_app.task(bind=True, name="app.tasks.verify.verify_case_brief_task")
def verify_case_brief_task(
    self, case_id: str, put_back_since: float | None = None
) -> dict:
    """The case brief alone, after it was generated (never the documents).

    Skipped when the verifier already checked this very brief; the switch and
    scope are re-checked by ``verify_case_brief``. It never regenerates the
    brief, so there is no loop.
    """
    queued = _queue_for_batch(brief_case_id=case_id)
    if queued is not None:
        return queued
    admission = _hosted(self, (case_id,), put_back_since)
    if admission is None:
        return {"status": "moved", "case_id": case_id}
    with admission as go:
        if not go:
            return {"status": "put_back", "case_id": case_id}
        return _verify_case_brief(case_id)


def _verify_case_brief(case_id: str) -> dict:
    from app.dependencies import get_db_session
    from app.services.intelligence.verifier import (
        brief_already_checked,
        verify_case_brief,
    )

    db = get_db_session()
    try:
        if brief_already_checked(db, case_id):
            return {"status": "skipped", "case_id": case_id}
        result = verify_case_brief(db, case_id)
    except Exception as exc:
        db.rollback()
        logger.error(
            "Case %s: brief verification failed: %s", case_id, describe_exception(exc)
        )
        return {"status": "failed", "case_id": case_id}
    finally:
        db.close()
    if result.failed:
        return {"status": "failed", "case_id": case_id}
    return {
        "status": "done" if result.called else "skipped",
        "case_id": case_id,
        "recorded": result.recorded,
    }


def maybe_verify_case_brief(case_id: str) -> None:
    """After a brief was written: queue its verification when in scope.

    The gate and the unchanged-brief check run here too, so nothing is queued
    for an out-of-scope case or a brief already checked. Never raises: the
    brief task must finish regardless.
    """
    from app.dependencies import get_db_session
    from app.services.ai_config import verifier_for_case
    from app.services.intelligence.verifier import brief_already_checked

    try:
        db = get_db_session()
        try:
            queue = verifier_for_case(
                db, case_id, ("brief",)
            ) is not None and not brief_already_checked(db, case_id)
        finally:
            db.close()
        if queue:
            verify_case_brief_task.delay(case_id)
    except Exception as exc:
        logger.error(
            "Case %s: could not queue brief verification: %s",
            case_id,
            describe_exception(exc),
        )


def maybe_verify_document(doc_id: int) -> bool:
    """After CLAIMS: queue the document's verification when it is in scope.
    Returns whether it was queued.

    Checked here too (not only in the task), so an out-of-scope document is
    never even queued. Never raises: the claims stage must finish regardless.
    """
    from app.dependencies import get_db_session
    from app.models.database import Document
    from app.services.ai_config import DOCUMENT_VERIFIER_GROUPS, verifier_for_case

    try:
        db = get_db_session()
        try:
            doc = db.get(Document, doc_id)
            in_scope = (
                doc is not None
                and verifier_for_case(db, doc.case_id, DOCUMENT_VERIFIER_GROUPS)
                is not None
            )
        finally:
            db.close()
        if in_scope:
            verify_document_task.delay(doc_id)
        return in_scope
    except Exception as exc:
        logger.error(
            "Doc #%d: could not queue verification: %s",
            doc_id,
            describe_exception(exc),
        )
        return False


def _clear_queued_marker(doc_id: int) -> None:
    """A verification that got no answer must not block the next CLAIMS run from
    queuing it again for the same summary. Never raises."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.dependencies import get_db_session
    from app.models.database import Document

    try:
        db = get_db_session()
        try:
            doc = db.get(Document, doc_id)
            meta = (doc.meta or {}) if doc is not None else {}
            if doc is None or "verification_queued_for" not in meta:
                return
            doc.meta = {k: v for k, v in meta.items() if k != "verification_queued_for"}
            flag_modified(doc, "meta")
            db.commit()
        finally:
            db.close()
    except Exception as exc:
        logger.error(
            "Doc #%d: could not clear the verification marker: %s",
            doc_id,
            describe_exception(exc),
        )


def maybe_verify_skipped_document(doc_id: int) -> None:
    """A document whose CLAIMS stage ended skipped: queue its verification once
    per summary. No stage output marks such a run, so a retry, a bundle retry or
    a redelivered task would otherwise send the same unchanged output to the
    verifier again (and re-create findings the user already settled). The marker
    is `meta["verification_queued_for"]`, the summary's timestamp; a new ENRICH
    result (new timestamp) is checked again, and EXTRACT, which replaces `meta`,
    resets it."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.dependencies import get_db_session
    from app.models.database import Document

    try:
        db = get_db_session()
        try:
            doc = db.get(Document, doc_id)
            if doc is None or doc.ai_summary_created_at is None:
                return
            key = doc.ai_summary_created_at.isoformat()
            if (doc.meta or {}).get("verification_queued_for") == key:
                return
            if not maybe_verify_document(doc_id):
                return
            doc.meta = {**(doc.meta or {}), "verification_queued_for": key}
            flag_modified(doc, "meta")
            db.commit()
        finally:
            db.close()
    except Exception as exc:
        logger.error(
            "Doc #%d: could not record queued verification: %s",
            doc_id,
            describe_exception(exc),
        )
