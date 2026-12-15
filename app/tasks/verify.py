"""Verifier tasks (``ai`` queue): a second model checks the local AI's output.

Every task re-checks the verifier's switch and scope when it runs (it may have
changed since they were queued); out of scope means no request. They never
raise: a failed verification only leaves fewer findings, never a failed stage.
"""

from __future__ import annotations

import logging

from app.core.safe_error import describe_exception
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="app.tasks.verify.verify_document_task")
def verify_document_task(doc_id: int) -> dict:
    from app.dependencies import get_db_session
    from app.services.intelligence.verifier import verify_document

    db = get_db_session()
    try:
        result = verify_document(db, doc_id)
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
    if not result.called:
        # Nothing was sent (verifier off, out of scope): a later dispatch may
        # queue this summary again once the verifier is back.
        _clear_queued_marker(doc_id)
    return {
        "status": "done" if result.called else "skipped",
        "doc_id": doc_id,
        "recorded": result.recorded,
    }


@celery_app.task(name="app.tasks.verify.verify_case_task")
def verify_case_task(case_id: str) -> dict:
    """The case brief, then each of the case's documents (one task each)."""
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
        "brief_checked": brief.called,
        "documents": len(doc_ids),
    }


@celery_app.task(name="app.tasks.verify.verify_case_brief_task")
def verify_case_brief_task(case_id: str) -> dict:
    """The case brief alone, after it was generated (never the documents).

    Skipped when the verifier already checked this very brief; the switch and
    scope are re-checked by ``verify_case_brief``. It never regenerates the
    brief, so there is no loop.
    """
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
