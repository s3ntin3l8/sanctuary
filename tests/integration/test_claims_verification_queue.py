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


def _verifier_on(db, case_ids):
    from app.services import ai_config
    from app.services.ai_config import VerifierSettings

    ai_config.save_instance(
        db,
        {
            "id": "inst_cloud",
            "label": "Anthropic",
            "base_url": "https://api.anthropic.com",
            "provider": "auto",
            "api_key": "sk-test",  # pragma: allowlist secret
        },
    )
    ai_config.save_verifier_settings(
        db,
        VerifierSettings(
            enabled=True,
            instance_id="inst_cloud",
            model="claude-test",
            groups=tuple(ai_config.VERIFIER_GROUPS),
            all_cases=False,
            case_ids=tuple(case_ids),
        ),
    )


def _run_real_gate(doc_id, *, extract_result="document_type:relay", copy=False):
    from app.tasks.extract_claims import extract_claims_task

    with (
        patch(
            "app.services.intelligence.claim_extractor.extract",
            return_value=extract_result,
        ),
        patch("app.services.intelligence.copy_detector.is_copy", return_value=copy),
        patch("app.services.intelligence.orchestrator.trigger_case_brief_if_ready"),
    ):
        extract_claims_task(doc_id)


@pytest.mark.parametrize("copy", [False, True])
def test_in_scope_skip_queues_once_per_summary(db_session, sample_case, enriched, copy):
    """Real gate, verifier on for the case: a re-dispatched CLAIMS (retry,
    redelivery) does not send the same output again; a new summary does."""
    _verifier_on(db_session, [sample_case.id])
    with patch("app.tasks.verify.verify_document_task.delay") as delay:
        _run_real_gate(enriched.id, copy=copy)
        _run_real_gate(enriched.id, copy=copy)
        delay.assert_called_once_with(enriched.id)

        db_session.expire_all()
        doc = db_session.get(Document, enriched.id)
        doc.ai_summary_created_at = datetime(2026, 3, 9, tzinfo=UTC)
        db_session.commit()
        _run_real_gate(enriched.id, copy=copy)
        assert delay.call_count == 2


def test_out_of_scope_skip_queues_nothing(db_session, sample_case, enriched):
    _verifier_on(db_session, ["SOME-OTHER-CASE"])
    with patch("app.tasks.verify.verify_document_task.delay") as delay:
        _run_real_gate(enriched.id)
    delay.assert_not_called()
    db_session.expire_all()
    assert "verification_queued_for" not in (
        db_session.get(Document, enriched.id).meta or {}
    )


def test_copy_linked_by_enrich_queues_once(db_session, sample_case):
    """A copy ENRICH links never reaches the claims task: ENRICH queues it."""
    from sqlalchemy import text

    from app.tasks.enrich_document import enrich_document_task

    doc = _doc(db_session, sample_case.id)
    db_session.execute(
        text(
            "INSERT INTO document_pipeline_stages (document_id, stage, status) "
            "VALUES (:d, 'batch_analysis', 'completed'), (:d, 'enrich', 'pending')"
        ),
        {"d": doc.id},
    )
    db_session.commit()
    _verifier_on(db_session, [sample_case.id])
    with (
        patch("app.dependencies.get_db_session", return_value=db_session),
        patch("app.services.intelligence.document_enricher.enrich"),
        patch("app.tasks.enrich_document._link_copies", return_value=doc.id + 1),
        patch("app.tasks.enrich_document._dispatch_relationships"),
        patch("app.tasks.enrich_document._dispatch_if_pending") as dispatch,
        patch("app.tasks.enrich_document.release_relationship_gate"),
        patch("app.tasks.enrich_document._trigger_cost_rollup"),
        patch.object(db_session, "close", return_value=None),
        patch("app.tasks.verify.verify_document_task.delay") as delay,
    ):
        enrich_document_task.run(doc.id)
        db_session.execute(
            text(
                "UPDATE document_pipeline_stages SET status='pending' "
                "WHERE document_id=:d AND stage='enrich'"
            ),
            {"d": doc.id},
        )
        db_session.commit()
        enrich_document_task.run(doc.id)
    delay.assert_called_once_with(doc.id)
    assert all(c.args[1] != PipelineStage.CLAIMS for c in dispatch.call_args_list)


def test_failed_verification_allows_requeue(db_session, sample_case, enriched):
    """A verifier call that gave no answer clears the once-per-summary marker,
    so the next CLAIMS run queues the document again."""
    from app.services.intelligence.verifier import VerifyResult
    from app.tasks.verify import verify_document_task

    _verifier_on(db_session, [sample_case.id])
    with patch("app.tasks.verify.verify_document_task.delay") as delay:
        _run_real_gate(enriched.id)
        delay.assert_called_once_with(enriched.id)
        with patch(
            "app.services.intelligence.verifier.verify_document",
            return_value=VerifyResult(called=True, failed=True),
        ):
            out = verify_document_task.run(enriched.id)
        assert out["status"] == "failed"
        db_session.expire_all()
        assert "verification_queued_for" not in (
            db_session.get(Document, enriched.id).meta or {}
        )
        _run_real_gate(enriched.id)
        assert delay.call_count == 2


def test_uncalled_verification_allows_requeue(db_session, sample_case, enriched):
    """A queued task that sends nothing (verifier switched off meanwhile)
    clears the marker too, so a later CLAIMS run queues the document again."""
    from app.services.intelligence.verifier import VerifyResult
    from app.tasks.verify import verify_document_task

    _verifier_on(db_session, [sample_case.id])
    with patch("app.tasks.verify.verify_document_task.delay") as delay:
        _run_real_gate(enriched.id)
        with patch(
            "app.services.intelligence.verifier.verify_document",
            return_value=VerifyResult(called=False),
        ):
            out = verify_document_task.run(enriched.id)
        assert out["status"] == "skipped"
        db_session.expire_all()
        assert "verification_queued_for" not in (
            db_session.get(Document, enriched.id).meta or {}
        )
        _run_real_gate(enriched.id)
        assert delay.call_count == 2
