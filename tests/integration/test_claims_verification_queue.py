"""The claims task queues the verifier for every ending that left AI output to check."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from app.models.database import Document, User
from app.models.enums import OriginatorType, PipelineStage, SignificanceTier
from app.services.pipeline_status import mark_completed


def _doc(db, case_id, *, summary=True) -> Document:
    owner = db.query(User).filter_by(email="admin@localhost").one()
    doc = Document(
        title="Begleitschreiben",
        case_id=case_id,
        owner_id=owner.id,
        originator_type=OriginatorType.COURT,
        significance_tier=SignificanceTier.INFORMATIONAL,
        content="Zur Stellungnahme binnen 2 Wochen.",
        ai_summary_created_at=datetime(2026, 3, 2, tzinfo=UTC) if summary else None,
    )
    db.add(doc)
    db.commit()
    return doc


def _run(doc_id, *, extract_result=None, copy=False, extract_error=None):
    from app.tasks.extract_claims import extract_claims_task

    with (
        patch(
            "app.services.intelligence.claim_extractor.extract",
            return_value=extract_result,
            side_effect=extract_error,
        ),
        patch("app.services.intelligence.copy_detector.is_copy", return_value=copy),
        patch("app.services.intelligence.orchestrator.trigger_case_brief_if_ready"),
        patch("app.tasks.verify.maybe_verify_document") as queued,
    ):
        extract_claims_task(doc_id)
    return queued


@pytest.fixture
def enriched(db_session, sample_case):
    doc = _doc(db_session, sample_case.id)
    mark_completed(doc.id, PipelineStage.ENRICH, db_session)
    return doc


def test_normal_completion_queues_once(enriched):
    queued = _run(enriched.id)
    queued.assert_called_once_with(enriched.id)


@pytest.mark.parametrize(
    "reason",
    ["document_type:relay", "ineligible_tier:administrative", "no_content"],
)
def test_skip_after_enrich_queues_once(enriched, reason):
    queued = _run(enriched.id, extract_result=reason)
    queued.assert_called_once_with(enriched.id)


def test_copy_of_queues_once(enriched):
    queued = _run(enriched.id, copy=True)
    queued.assert_called_once_with(enriched.id)


def test_recent_extraction_does_not_queue(enriched):
    assert not _run(enriched.id, extract_result="recent_extraction").called


def test_missing_document_does_not_queue():
    assert not _run(987654).called


def test_enrich_not_completed_does_not_queue(db_session, sample_case):
    doc = _doc(db_session, sample_case.id)
    assert not _run(doc.id).called


def test_missing_ai_summary_does_not_queue(db_session, sample_case):
    doc = _doc(db_session, sample_case.id, summary=False)
    mark_completed(doc.id, PipelineStage.ENRICH, db_session)
    assert not _run(doc.id).called


def test_failed_stage_does_not_queue(enriched):
    assert not _run(enriched.id, extract_error=ValueError("boom")).called


def test_gate_is_the_verifier_scope(db_session, sample_case, enriched):
    """Real maybe_verify_document: verifier off queues nothing."""
    from app.tasks.extract_claims import extract_claims_task

    with (
        patch(
            "app.services.intelligence.claim_extractor.extract",
            return_value="document_type:relay",
        ),
        patch("app.services.intelligence.orchestrator.trigger_case_brief_if_ready"),
        patch("app.tasks.verify.verify_document_task.delay") as delay,
    ):
        extract_claims_task(enriched.id)
    delay.assert_not_called()
