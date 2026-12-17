from datetime import UTC
from unittest.mock import patch

import pytest
from sqlalchemy import text as _sa_text

from app.tasks.detect_relationships import detect_relationships_task
from app.tasks.document_processing import process_document_task
from app.tasks.enrich_document import enrich_document_task
from app.tasks.extract_claims import extract_claims_task


def _set_doc_stages(db, doc, stages: dict) -> None:
    """Replace a doc's pipeline stages by upserting document_pipeline_stages rows."""
    db.execute(
        _sa_text("DELETE FROM document_pipeline_stages WHERE document_id = :id"),
        {"id": doc.id},
    )
    for stage_key, stage_data in stages.items():
        db.execute(
            _sa_text(
                "INSERT INTO document_pipeline_stages (document_id, stage, status) "
                "VALUES (:id, :stage, :status)"
            ),
            {
                "id": doc.id,
                "stage": stage_key,
                "status": stage_data.get("status", "pending"),
            },
        )
    db.expire(doc, ["stage_rows"])


@pytest.mark.unit
def test_claim_dedup_task_imports_and_is_registered():
    from app.tasks.celery_app import celery_app
    from app.tasks.claim_dedup import claim_dedup_task

    assert claim_dedup_task.name == "app.tasks.claim_dedup.claim_dedup_task"
    assert "app.tasks.claim_dedup" in celery_app.conf.include


@pytest.mark.unit
def test_process_document_task_success(db_session, sample_document):
    with (
        patch("app.tasks.document_processing.get_db_session") as mock_get_db_session,
        patch(
            "app.services.ingestion.service.process_uploaded_document"
        ) as mock_process_doc,
        patch("app.tasks.document_processing._run_phase1_summary"),
        patch("app.tasks.enrich_document.enrich_document_task.delay"),
        patch("app.tasks.generate_embedding.generate_embedding_task.delay"),
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db_session.return_value = db_session

        result = process_document_task.run(sample_document.id)

        assert result["status"] == "success"
        mock_process_doc.assert_called_once()


@pytest.mark.unit
def test_process_document_task_docling_soft_time_limit_fails_cleanly(
    db_session, sample_document, tmp_path
):
    """PR3b regression: since PR3b, Docling conversion runs inline on
    process_document_task's own thread instead of a separate thread pool, so
    a SoftTimeLimitExceeded can now fire literally anywhere inside the
    conversion call chain — including inside converters.py's/service.py's
    own broad `except Exception` blocks, which previously only ever saw
    genuine conversion errors. Without an explicit re-raise ahead of each,
    the signal gets swallowed and misclassified as an ordinary IngestionError
    instead of reaching process_document_task's dedicated no-retry branch."""
    from celery.exceptions import SoftTimeLimitExceeded

    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 fake")
    sample_document.file_path = str(pdf_path)
    db_session.commit()

    with (
        patch("app.tasks.document_processing.get_db_session") as mock_get_db,
        patch(
            "app.services.ingestion.converters._convert_document",
            side_effect=SoftTimeLimitExceeded("simulated"),
        ),
        patch.object(process_document_task, "retry") as mock_retry,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        result = process_document_task.run(sample_document.id)

    assert result["status"] == "failed"
    mock_retry.assert_not_called()

    from app.services.pipeline_status import stages_dict

    db_session.expire(sample_document, ["stage_rows"])
    stages = stages_dict(sample_document)
    assert stages["extract"]["status"] == "failed"
    assert "soft time limit exceeded" in stages["extract"]["error"]


@pytest.mark.unit
def test_process_document_task_chandra_soft_time_limit_skips_docling_fallback(
    db_session, sample_document, tmp_path
):
    """PR3b regression: a SoftTimeLimitExceeded escaping extract_with_chandra
    (fired while its main thread waits on page futures) must propagate out of
    convert_file's Chandra branch untouched, not be caught by the generic
    `except Exception` there and trigger a full Docling re-run exactly when
    there's no time budget left for one."""
    from celery.exceptions import SoftTimeLimitExceeded

    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 fake")
    sample_document.file_path = str(pdf_path)
    db_session.commit()

    with (
        patch("app.tasks.document_processing.get_db_session") as mock_get_db,
        patch(
            "app.services.user_settings_service.get_extraction_engine",
            return_value="chandra",
        ),
        patch("app.services.ai_config.get_ocr_config", return_value=object()),
        patch("app.services.ai_config.ocr_host_limit", return_value=1),
        patch(
            "app.services.ingestion.chandra_extractor.extract_with_chandra",
            side_effect=SoftTimeLimitExceeded("simulated"),
        ),
        patch(
            "app.services.ingestion.converters._convert_document"
        ) as mock_convert_document,
        patch.object(process_document_task, "retry") as mock_retry,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        result = process_document_task.run(sample_document.id)

    assert result["status"] == "failed"
    mock_retry.assert_not_called()
    mock_convert_document.assert_not_called()

    from app.services.pipeline_status import stages_dict

    db_session.expire(sample_document, ["stage_rows"])
    stages = stages_dict(sample_document)
    assert stages["extract"]["status"] == "failed"
    assert "soft time limit exceeded" in stages["extract"]["error"]


# ---------------------------------------------------------------------------
# Pipeline resilience: always-dispatch chain on permanent failure
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_enrich_failure_cascades_and_triggers_case_brief(db_session, sample_document):
    """When enrichment fails permanently (retries exhausted), ENRICH's failure
    must cascade straight to RELATIONSHIPS/CLAIMS/ENTITIES (all FAILED, all
    terminal) rather than dispatching detect_relationships_task — that task's
    own ENRICH gate would just re-skip with a gate-block reason
    ("enrich_not_completed"), which claim_case_brief_for_dispatch treats as
    "still in flight," undoing the cascade and permanently blocking the case
    brief for this doc. The case brief must still get triggered directly."""
    # The doc must have batch_analysis terminal for ENRICH's primary gate to
    # let it through — see enrich_document.py's batch_analysis_not_completed
    # check. Production docs reach ENRICH via analyze_batch_task, which only
    # dispatches enrich once batch_analysis is done.
    _set_doc_stages(
        db_session, sample_document, {"batch_analysis": {"status": "completed"}}
    )
    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch(
            "app.services.intelligence.document_enricher.enrich",
            side_effect=RuntimeError("LLM timeout"),
        ),
        patch(
            "app.tasks.detect_relationships.detect_relationships_task.delay"
        ) as mock_detect_delay,
        patch(
            "app.tasks.extract_entities.extract_entities_task.delay"
        ) as mock_entities_delay,
        patch(
            "app.tasks.generate_case_brief.generate_case_brief_task.delay"
        ) as mock_brief_delay,
        patch("app.tasks.enrich_document._trigger_cost_rollup"),
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        enrich_document_task.request.update(
            {"retries": enrich_document_task.max_retries}
        )
        try:
            result = enrich_document_task.run(sample_document.id)
        finally:
            enrich_document_task.request.clear()

    assert result["status"] == "failed"
    # The counterproductive re-dispatch is gone.
    mock_detect_delay.assert_not_called()
    mock_entities_delay.assert_not_called()

    from app.services.pipeline_status import stages_dict

    db_session.expire(sample_document, ["stage_rows"])
    stages = stages_dict(sample_document)
    assert stages["enrich"]["status"] == "failed"
    assert stages["relationships"]["status"] == "failed"
    assert stages["claims"]["status"] == "failed"
    assert stages["entities"]["status"] == "failed"

    # CLAIMS is now terminal for the only doc in its case — the brief CAS
    # must have fired.
    mock_brief_delay.assert_called_once_with(sample_document.case_id)


@pytest.mark.unit
def test_enrich_soft_time_limit_cascades_and_triggers_case_brief(
    db_session, sample_document
):
    """PR3a: a soft time limit must cascade ENRICH's failure downstream and
    trigger the case brief on the first attempt — same terminal outcome as
    the retries-exhausted path above, but without ever calling self.retry()."""
    from celery.exceptions import SoftTimeLimitExceeded

    _set_doc_stages(
        db_session, sample_document, {"batch_analysis": {"status": "completed"}}
    )
    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch(
            "app.services.intelligence.document_enricher.enrich",
            side_effect=SoftTimeLimitExceeded("simulated"),
        ),
        patch(
            "app.tasks.detect_relationships.detect_relationships_task.delay"
        ) as mock_detect_delay,
        patch(
            "app.tasks.generate_case_brief.generate_case_brief_task.delay"
        ) as mock_brief_delay,
        patch("app.tasks.enrich_document._trigger_cost_rollup"),
        patch.object(enrich_document_task, "retry") as mock_retry,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        enrich_document_task.request.update({"retries": 0})
        try:
            result = enrich_document_task.run(sample_document.id)
        finally:
            enrich_document_task.request.clear()

    assert result["status"] == "failed"
    mock_retry.assert_not_called()
    mock_detect_delay.assert_not_called()

    from app.services.pipeline_status import stages_dict

    db_session.expire(sample_document, ["stage_rows"])
    stages = stages_dict(sample_document)
    assert stages["enrich"]["status"] == "failed"
    assert stages["relationships"]["status"] == "failed"
    assert stages["claims"]["status"] == "failed"
    mock_brief_delay.assert_called_once_with(sample_document.case_id)


@pytest.mark.unit
def test_enrich_skipped_when_batch_analysis_pending(db_session, sample_document):
    """Primary gate: ENRICH must defer (reset to PENDING, not SKIPPED) with
    reason=batch_analysis_not_completed when batch_analysis is not yet terminal.
    The old behavior was status='skipped', which broke _enrich_if_pending's CAS
    (requires status='pending') and silently stranded docs (ib-0033 root cause)."""
    _set_doc_stages(
        db_session, sample_document, {"batch_analysis": {"status": "pending"}}
    )
    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch("app.services.intelligence.document_enricher.enrich") as mock_enrich,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        result = enrich_document_task.run(sample_document.id)

    assert result["status"] == "deferred"
    assert result["reason"] == "batch_analysis_not_completed"
    # Critical: the actual AI call must NOT have happened.
    mock_enrich.assert_not_called()


@pytest.mark.unit
def test_enrich_retries_on_transient_4xx_from_lm_studio(db_session, sample_document):
    """A 4xx body containing an LM-Studio transient marker (Failed to load
    model / Model unloaded / etc.) must NOT immediate-fail like a genuine
    client error. Instead the task should call self.retry() and NOT mark the
    stage as failed on this attempt."""
    import httpx
    from celery.exceptions import Retry

    _set_doc_stages(
        db_session, sample_document, {"batch_analysis": {"status": "completed"}}
    )

    # Construct an HTTPStatusError whose str() carries the transient marker —
    # this is the shape _ai_call._stream_response now produces after the
    # body-capture change.
    request = httpx.Request("POST", "http://x/v1/chat/completions")
    response = httpx.Response(400, request=request)
    transient_err = httpx.HTTPStatusError(
        'HTTP 400 [400] BadRequestError: Lm_studioException - Failed to load model "qwen/qwen3.5-9b"',
        request=request,
        response=response,
    )

    # Stand-in Retry instance that the patched self.retry will raise.
    retry_sentinel = Retry(exc=transient_err)

    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch(
            "app.services.intelligence.document_enricher.enrich",
            side_effect=transient_err,
        ),
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_failed") as mock_mark_failed,
        patch("app.services.pipeline_status.schedule_retry") as mock_schedule_retry,
        patch.object(
            enrich_document_task, "retry", side_effect=retry_sentinel
        ) as mock_task_retry,
        patch("app.tasks.enrich_document._trigger_cost_rollup"),
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        enrich_document_task.request.update({"retries": 0})
        try:
            with pytest.raises(Retry):
                enrich_document_task.run(sample_document.id)
        finally:
            enrich_document_task.request.clear()

    # The retry path was taken — schedule_retry recorded the attempt and
    # self.retry() was invoked.
    mock_schedule_retry.assert_called_once()
    mock_task_retry.assert_called_once()
    # Critical: must NOT have called mark_failed on the 4xx path.
    mock_mark_failed.assert_not_called()


@pytest.mark.unit
def test_enrich_immediate_fails_on_genuine_4xx(db_session, sample_document):
    """A 4xx body WITHOUT a transient marker (e.g. bare HTTP 400) must still
    immediate-fail — that's the existing client-side-error contract."""
    import httpx

    _set_doc_stages(
        db_session, sample_document, {"batch_analysis": {"status": "completed"}}
    )
    request = httpx.Request("POST", "http://x/v1/chat/completions")
    response = httpx.Response(400, request=request)
    client_err = httpx.HTTPStatusError(
        "HTTP 400 [400]", request=request, response=response
    )

    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch(
            "app.services.intelligence.document_enricher.enrich",
            side_effect=client_err,
        ),
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_failed") as mock_mark_failed,
        patch("app.tasks.enrich_document._trigger_cost_rollup"),
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        enrich_document_task.request.update({"retries": 0})
        try:
            result = enrich_document_task.run(sample_document.id)
        finally:
            enrich_document_task.request.clear()

    assert result["status"] == "failed"
    mock_mark_failed.assert_called_once()


@pytest.mark.unit
def test_enrich_runs_when_batch_analysis_skipped_manual_upload(
    db_session, sample_document
):
    """Manual uploads have batch_analysis=SKIPPED (no batch). The gate must
    treat SKIPPED as terminal and let enrichment proceed."""
    _set_doc_stages(
        db_session,
        sample_document,
        {"batch_analysis": {"status": "skipped"}, "metadata": {"status": "completed"}},
    )
    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch("app.services.intelligence.document_enricher.enrich") as mock_enrich,
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_completed"),
        patch("app.tasks.enrich_document._dispatch_if_pending"),
        patch("app.tasks.enrich_document._trigger_cost_rollup"),
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        result = enrich_document_task.run(sample_document.id)

    assert result["status"] == "success"
    mock_enrich.assert_called_once_with(sample_document.id)


@pytest.mark.unit
def test_detect_relationships_skips_when_enrichment_failed(db_session, sample_document):
    """detect_relationships_task skips itself when enrichment is not completed."""
    from app.models.enums import PipelineStage, StageStatus

    _set_doc_stages(
        db_session,
        sample_document,
        {PipelineStage.ENRICH.value: {"status": StageStatus.FAILED.value}},
    )
    db_session.commit()

    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_skipped") as mock_mark_skipped,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session

        result = detect_relationships_task.run(sample_document.id)

    assert result["status"] == "skipped"
    assert result["reason"] == "enrich_not_completed"
    mock_mark_skipped.assert_called_once()


@pytest.mark.unit
def test_detect_relationships_skips_when_ai_summary_missing(
    db_session, sample_document
):
    """detect_relationships_task skips when ENRICH completed but produced no ai_summary."""
    from app.models.enums import PipelineStage, StageStatus

    _set_doc_stages(
        db_session,
        sample_document,
        {PipelineStage.ENRICH.value: {"status": StageStatus.COMPLETED.value}},
    )
    # ai_summary_created_at is None — ENRICH ran but didn't produce a summary
    sample_document.ai_summary_created_at = None
    db_session.commit()

    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_skipped") as mock_mark_skipped,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session

        result = detect_relationships_task.run(sample_document.id)

    assert result["status"] == "skipped"
    assert result["reason"] == "missing_ai_summary"
    mock_mark_skipped.assert_called_once()


@pytest.mark.unit
def test_detect_relationships_refreshes_review_reasons_on_success(
    db_session, sample_document
):
    """After relationships are detected, review_reasons is refreshed so the triage form
    shows unresolved_relationship before the user confirms."""
    from datetime import UTC, datetime

    from app.models.database import DocumentRelationship
    from app.models.enums import (
        PipelineStage,
        RelationshipConfidence,
        RelationshipType,
        StageStatus,
    )

    _set_doc_stages(
        db_session,
        sample_document,
        {PipelineStage.ENRICH.value: {"status": StageStatus.COMPLETED.value}},
    )
    sample_document.ai_summary_created_at = datetime.now(UTC)
    sample_document.review_reasons = []
    sample_document.needs_review = False
    db_session.commit()

    # Create a second doc so the relationship FK is valid
    from app.models.database import Document
    from app.models.enums import OriginatorType

    other_doc = Document(
        title="Other Doc",
        content="...",
        case_id=sample_document.case_id,
        originator_type=OriginatorType.COURT,
    )
    db_session.add(other_doc)
    db_session.commit()
    db_session.refresh(other_doc)

    # Simulate what detect() produces: an AI_DETECTED relationship edge
    rel = DocumentRelationship(
        from_document_id=sample_document.id,
        to_document_id=other_doc.id,
        relationship_type=RelationshipType.REFERENCES,
        confidence=RelationshipConfidence.AI_DETECTED,
    )
    db_session.add(rel)
    db_session.commit()

    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_completed"),
        patch(
            "app.services.intelligence.relationship_detector.detect", return_value=None
        ),
        patch("app.tasks.extract_claims.extract_claims_task.delay"),
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session

        result = detect_relationships_task.run(sample_document.id)

    assert result["status"] == "success"
    db_session.refresh(sample_document)
    assert "unresolved_relationship" in (sample_document.review_reasons or [])
    assert sample_document.needs_review is True


def _ready_for_relationships(db_session, doc):
    """Set up a doc so it clears detect_relationships_task's ENRICH gate and
    reaches the detect() call itself."""
    from datetime import UTC, datetime

    from app.models.enums import PipelineStage, StageStatus

    _set_doc_stages(
        db_session,
        doc,
        {PipelineStage.ENRICH.value: {"status": StageStatus.COMPLETED.value}},
    )
    doc.ai_summary_created_at = datetime.now(UTC)
    db_session.commit()


@pytest.mark.unit
def test_detect_relationships_retries_once_on_timeout_then_fails(
    db_session, sample_document
):
    """New in PR2: detect_relationships_task previously had no explicit
    httpx.ReadTimeout handler, so a timeout fell into the generic Exception
    branch and failed immediately with no retry — same class of bug as
    relationship_detector.detect() swallowing errors as a skip reason."""
    import httpx
    from celery.exceptions import Retry

    _ready_for_relationships(db_session, sample_document)

    retry_sentinel = Retry(exc=httpx.ReadTimeout("simulated"))
    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch(
            "app.services.intelligence.relationship_detector.detect",
            side_effect=httpx.ReadTimeout("simulated"),
        ),
        patch("app.services.pipeline_status.mark_failed") as mock_mark_failed,
        patch.object(
            detect_relationships_task, "retry", side_effect=retry_sentinel
        ) as mock_retry,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session

        detect_relationships_task.request.update({"retries": 0})
        try:
            with pytest.raises(Retry):
                detect_relationships_task.run(sample_document.id)
        finally:
            detect_relationships_task.request.clear()
        mock_retry.assert_called_once()
        mock_mark_failed.assert_not_called()

        detect_relationships_task.request.update({"retries": 1})
        try:
            result = detect_relationships_task.run(sample_document.id)
        finally:
            detect_relationships_task.request.clear()

    assert result["status"] == "failed"
    mock_mark_failed.assert_called_once()


@pytest.mark.unit
def test_detect_relationships_retries_connect_error_with_backoff_then_fails(
    db_session, sample_document
):
    """New in PR2: ConnectError/ConnectTimeout used to fail immediately with
    no retry, unlike the equivalent branches in enrich_document.py and
    analyze_batch.py."""
    import httpx
    from celery.exceptions import Retry

    _ready_for_relationships(db_session, sample_document)

    retry_sentinel = Retry(exc=httpx.ConnectError("simulated"))
    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch(
            "app.services.intelligence.relationship_detector.detect",
            side_effect=httpx.ConnectError("simulated"),
        ),
        patch("app.services.pipeline_status.mark_failed") as mock_mark_failed,
        patch.object(
            detect_relationships_task, "retry", side_effect=retry_sentinel
        ) as mock_retry,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session

        detect_relationships_task.request.update({"retries": 0})
        try:
            with pytest.raises(Retry):
                detect_relationships_task.run(sample_document.id)
        finally:
            detect_relationships_task.request.clear()
        mock_retry.assert_called_once()
        mock_mark_failed.assert_not_called()

        detect_relationships_task.request.update(
            {"retries": detect_relationships_task.max_retries}
        )
        try:
            result = detect_relationships_task.run(sample_document.id)
        finally:
            detect_relationships_task.request.clear()

    assert result["status"] == "failed"
    mock_mark_failed.assert_called_once()


@pytest.mark.unit
def test_detect_relationships_soft_time_limit_fails_without_retry(
    db_session, sample_document
):
    """PR3a: a soft time limit must not retry — it means "wrap up now" — but
    must still mark RELATIONSHIPS failed and dispatch claims, exactly like
    the retry-exhausted branches above."""
    from celery.exceptions import SoftTimeLimitExceeded

    _ready_for_relationships(db_session, sample_document)

    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch(
            "app.services.intelligence.relationship_detector.detect",
            side_effect=SoftTimeLimitExceeded("simulated"),
        ),
        patch("app.services.pipeline_status.mark_failed") as mock_mark_failed,
        patch.object(detect_relationships_task, "retry") as mock_retry,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session

        detect_relationships_task.request.update({"retries": 0})
        try:
            result = detect_relationships_task.run(sample_document.id)
        finally:
            detect_relationships_task.request.clear()

    assert result["status"] == "failed"
    mock_retry.assert_not_called()
    mock_mark_failed.assert_called_once()


@pytest.mark.unit
def test_extract_claims_refreshes_review_reasons_on_success(
    db_session, sample_document
):
    """After claims are extracted with a pending CONTESTS proposal, review_reasons is
    refreshed so the triage card shows contests_existing_claim before the user decides."""
    from datetime import UTC, datetime

    from app.models.database import Claim, ClaimEvidence, ClaimEvidenceProposal
    from app.models.enums import (
        ClaimEvidenceRole,
        ClaimStatus,
        ClaimType,
        PipelineStage,
        ProposalConfidence,
        RelationshipConfidence,
        StageStatus,
    )

    _set_doc_stages(
        db_session,
        sample_document,
        {PipelineStage.ENRICH.value: {"status": StageStatus.COMPLETED.value}},
    )
    sample_document.ai_summary_created_at = datetime.now(UTC)
    sample_document.review_reasons = []
    sample_document.needs_review = False
    db_session.commit()

    # A pre-existing claim in the case (Wave 2A: claim is global, scope
    # comes from its evidence-document's case).
    claim = Claim(
        claim_text="Opposing party claim",
        claim_type=ClaimType.FACTUAL,
        status=ClaimStatus.ASSERTED,
    )
    db_session.add(claim)
    db_session.flush()
    db_session.add_all(
        [
            ClaimEvidence(
                claim_id=claim.id,
                document_id=sample_document.id,
                role=ClaimEvidenceRole.ASSERTS,
                confidence=RelationshipConfidence.AI_DETECTED,
            ),
            ClaimEvidenceProposal(
                target_claim_id=claim.id,
                source_document_id=sample_document.id,
                proposed_role=ClaimEvidenceRole.CONTESTS,
                confidence=ProposalConfidence.HIGH,
            ),
        ]
    )
    db_session.commit()
    db_session.refresh(claim)

    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_completed"),
        patch("app.services.intelligence.claim_extractor.extract", return_value=None),
        patch("app.services.intelligence.orchestrator.trigger_case_brief_if_ready"),
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session

        from app.tasks.extract_claims import extract_claims_task

        result = extract_claims_task.run(sample_document.id)

    assert result["status"] == "success"
    db_session.refresh(sample_document)
    assert "contests_existing_claim" in (sample_document.review_reasons or [])
    assert sample_document.needs_review is True


@pytest.mark.unit
def test_extract_claims_debounced_run_is_completed_not_skipped(
    db_session, sample_document
):
    """A debounced run's claims are authoritative: the stage must not read 'skipped'."""
    from datetime import UTC, datetime

    from app.models.enums import PipelineStage, StageStatus

    _set_doc_stages(
        db_session,
        sample_document,
        {PipelineStage.ENRICH.value: {"status": StageStatus.COMPLETED.value}},
    )
    sample_document.ai_summary_created_at = datetime.now(UTC)
    db_session.commit()

    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_completed") as mock_completed,
        patch("app.services.pipeline_status.mark_skipped") as mock_skipped,
        patch(
            "app.services.intelligence.claim_extractor.extract",
            return_value="recent_extraction",
        ),
        patch("app.services.intelligence.orchestrator.trigger_case_brief_if_ready"),
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        extract_claims_task.run(sample_document.id)

    mock_completed.assert_called_once()
    mock_skipped.assert_not_called()


@pytest.mark.unit
def test_extract_claims_failure_triggers_case_brief(db_session, sample_document):
    """When claim extraction fails permanently (retries exhausted), trigger_case_brief_if_ready is still called."""
    from datetime import datetime

    from app.models.enums import PipelineStage, StageStatus

    _set_doc_stages(
        db_session,
        sample_document,
        {PipelineStage.ENRICH.value: {"status": StageStatus.COMPLETED.value}},
    )
    sample_document.ai_summary_created_at = datetime.now(UTC)
    db_session.commit()

    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch(
            "app.services.intelligence.claim_extractor.extract",
            side_effect=RuntimeError("LLM timeout"),
        ),
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_failed"),
        patch(
            "app.services.intelligence.orchestrator.trigger_case_brief_if_ready"
        ) as mock_trigger_brief,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        extract_claims_task.request.update({"retries": extract_claims_task.max_retries})
        try:
            result = extract_claims_task.run(sample_document.id)
        finally:
            extract_claims_task.request.clear()

    assert result["status"] == "failed"
    mock_trigger_brief.assert_called_once_with(sample_document.id)


@pytest.mark.unit
def test_extract_claims_soft_time_limit_fails_without_retry_and_triggers_case_brief(
    db_session, sample_document
):
    """PR3a: a soft time limit must not retry — it means "wrap up now" — but
    must still mark CLAIMS failed and trigger the case brief, exactly like
    the retries-exhausted branch above."""
    from datetime import datetime

    from celery.exceptions import SoftTimeLimitExceeded

    from app.models.enums import PipelineStage, StageStatus

    _set_doc_stages(
        db_session,
        sample_document,
        {PipelineStage.ENRICH.value: {"status": StageStatus.COMPLETED.value}},
    )
    sample_document.ai_summary_created_at = datetime.now(UTC)
    db_session.commit()

    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch(
            "app.services.intelligence.claim_extractor.extract",
            side_effect=SoftTimeLimitExceeded("simulated"),
        ),
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_failed") as mock_mark_failed,
        patch(
            "app.services.intelligence.orchestrator.trigger_case_brief_if_ready"
        ) as mock_trigger_brief,
        patch.object(extract_claims_task, "retry") as mock_retry,
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        extract_claims_task.request.update({"retries": 0})
        try:
            result = extract_claims_task.run(sample_document.id)
        finally:
            extract_claims_task.request.clear()

    assert result["status"] == "failed"
    mock_retry.assert_not_called()
    mock_mark_failed.assert_called_once()
    mock_trigger_brief.assert_called_once_with(sample_document.id)


@pytest.mark.unit
def test_enrich_retries_when_the_stream_ended_with_an_error(
    db_session, sample_document
):
    """An answer cut off by the server's SSE error event is retried like a
    transient 5xx, never stored as a result or failed on the first attempt."""
    from celery.exceptions import Retry

    from app.services.ai_provider import AiStreamError

    _set_doc_stages(
        db_session, sample_document, {"batch_analysis": {"status": "completed"}}
    )
    err = AiStreamError("AI stream error: Model unloaded.")
    with (
        patch("app.dependencies.get_db_session") as mock_get_db,
        patch("app.services.intelligence.document_enricher.enrich", side_effect=err),
        patch("app.services.pipeline_status.mark_started"),
        patch("app.services.pipeline_status.mark_failed") as mock_mark_failed,
        patch("app.services.pipeline_status.schedule_retry") as mock_schedule_retry,
        patch.object(
            enrich_document_task, "retry", side_effect=Retry(exc=err)
        ) as mock_task_retry,
        patch("app.tasks.enrich_document._trigger_cost_rollup"),
        patch.object(db_session, "close", return_value=None),
    ):
        mock_get_db.return_value = db_session
        enrich_document_task.request.update({"retries": 0})
        try:
            with pytest.raises(Retry):
                enrich_document_task.run(sample_document.id)
        finally:
            enrich_document_task.request.clear()

    mock_schedule_retry.assert_called_once()
    mock_task_retry.assert_called_once()
    mock_mark_failed.assert_not_called()
