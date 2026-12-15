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
        return {"status": "failed", "doc_id": doc_id}
    finally:
        db.close()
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


def maybe_verify_document(doc_id: int) -> None:
    """After CLAIMS: queue the document's verification when it is in scope.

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
    except Exception as exc:
        logger.error(
            "Doc #%d: could not queue verification: %s",
            doc_id,
            describe_exception(exc),
        )
