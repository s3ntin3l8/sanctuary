"""``missing_proceeding``: a filed document outside every proceeding of a case that has some."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.database import Case, Document, IngestBatch, Proceeding, User
from app.models.enums import (
    CaseStatus,
    DocumentRole,
    IngestBatchSourceType,
    IngestBatchStatus,
    OriginatorType,
    PipelineStage,
    ProceedingCourtLevel,
)
from app.services.ingestion.service import (
    compute_review_reasons,
    refresh_review_reasons,
)
from app.services.pipeline_status import mark_completed

pytestmark = pytest.mark.integration

client = TestClient(app)

REASON = "missing_proceeding"


def _case(db, case_id="MP-1", az="3 F 2022/23"):
    owner = db.query(User).filter_by(email="admin@localhost").one()
    db.add(
        Case(
            id=case_id, title="Sorgerecht", status=CaseStatus.INTAKE, owner_id=owner.id
        )
    )
    proc = None
    if az is not None:
        proc = Proceeding(
            case_id=case_id,
            court_name="Amtsgericht Ingolstadt",
            court_level=ProceedingCourtLevel.AG,
            az_court=az,
        )
        db.add(proc)
    db.flush()
    return owner, proc


def _batch(db, owner, *, proceeding_id=None):
    batch = IngestBatch(
        owner_id=owner.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
        received_at=datetime(2026, 10, 9, tzinfo=UTC),
        proceeding_id=proceeding_id,
    )
    db.add(batch)
    db.flush()
    return batch


def _doc(db, owner, batch, *, case_id="MP-1", proceeding_id=None, enriched=True, **kw):
    doc = Document(
        title=kw.pop("title", "Brief"),
        owner_id=owner.id,
        case_id=case_id,
        ingest_batch_id=batch.id,
        role=DocumentRole.STANDALONE,
        originator_type=OriginatorType.COURT,
        proceeding_id=proceeding_id,
        **kw,
    )
    db.add(doc)
    db.commit()
    if enriched:
        mark_completed(doc.id, PipelineStage.ENRICH, db)
        db.refresh(doc)
    return doc


def test_raised_for_a_filed_document_outside_every_proceeding(db_session):
    owner, _ = _case(db_session)
    doc = _doc(db_session, owner, _batch(db_session, owner))
    assert REASON in compute_review_reasons(doc)


def test_persisted_and_advisory_by_refresh(db_session):
    owner, _ = _case(db_session)
    doc = _doc(db_session, owner, _batch(db_session, owner))
    refresh_review_reasons(doc, db_session)
    assert REASON in doc.review_reasons


def test_not_raised_without_a_real_case(db_session):
    owner, _ = _case(db_session)
    doc = _doc(db_session, owner, _batch(db_session, owner), case_id="_TRIAGE")
    assert REASON not in compute_review_reasons(doc)


def test_not_raised_with_a_proceeding(db_session):
    owner, proc = _case(db_session)
    doc = _doc(db_session, owner, _batch(db_session, owner), proceeding_id=proc.id)
    assert REASON not in compute_review_reasons(doc)


def test_not_raised_before_enrich_completed(db_session):
    owner, _ = _case(db_session)
    doc = _doc(db_session, owner, _batch(db_session, owner), enriched=False)
    assert REASON not in compute_review_reasons(doc)


@pytest.mark.parametrize("az", [None, ""])
def test_not_raised_when_no_proceeding_has_a_file_number(db_session, az):
    owner, _ = _case(db_session, az=az)
    doc = _doc(db_session, owner, _batch(db_session, owner))
    assert REASON not in compute_review_reasons(doc)


def test_not_raised_for_a_case_without_proceedings(db_session):
    owner, _ = _case(db_session)
    db_session.query(Proceeding).delete()
    db_session.flush()
    doc = _doc(db_session, owner, _batch(db_session, owner))
    assert REASON not in compute_review_reasons(doc)


def test_not_raised_once_confirmed(db_session):
    owner, _ = _case(db_session)
    doc = _doc(
        db_session,
        owner,
        _batch(db_session, owner),
        confirmed_at=datetime(2026, 10, 10),
    )
    assert REASON not in compute_review_reasons(doc)


def test_enrich_completion_refreshes_the_reason(db_session):
    """ENRICH's own recompute runs before the stage is completed; the task redoes it after."""
    owner, _ = _case(db_session)
    doc = _doc(db_session, owner, _batch(db_session, owner), enriched=False)
    refresh_review_reasons(doc, db_session)
    assert REASON not in doc.review_reasons
    mark_completed(doc.id, PipelineStage.ENRICH, db_session)
    db_session.refresh(doc)
    refresh_review_reasons(doc, db_session)
    assert REASON in doc.review_reasons


def test_clears_through_the_triage_assign_route(db_session):
    owner, proc = _case(db_session)
    batch = _batch(db_session, owner)
    doc = _doc(db_session, owner, batch)
    refresh_review_reasons(doc, db_session)
    assert REASON in doc.review_reasons

    resp = client.post(
        "/api/v1/triage/confirm",
        json={
            "batch_id": batch.id,
            "action": "assign_case",
            "case_id": "MP-1",
            "proceeding_id": proc.id,
        },
    )
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    doc = db_session.get(Document, doc.id)
    assert doc.proceeding_id == proc.id
    assert REASON not in doc.review_reasons


def test_unassigned_filter_lists_a_partly_assigned_bundle(db_session):
    owner, proc = _case(db_session)
    partly = _batch(db_session, owner, proceeding_id=proc.id)
    _doc(db_session, owner, partly, proceeding_id=proc.id, title="In")
    stray = _doc(db_session, owner, partly, title="Out")
    refresh_review_reasons(stray, db_session)
    full = _batch(db_session, owner, proceeding_id=proc.id)
    _doc(db_session, owner, full, proceeding_id=proc.id, title="Whole")
    db_session.commit()

    resp = client.get("/api/v1/triage", params={"proceeding_id": "unassigned"})
    assert resp.status_code == 200
    body = resp.json()
    assert [b["batch_id"] for b in body["bundles"]] == [partly.id]
    reasons = {d["title"]: d["review_reasons"] for d in body["bundles"][0]["documents"]}
    assert REASON in reasons["Out"] and REASON not in reasons["In"]
    assert "unassigned" in [o["value"] for o in body["filter_options"]["proceedings"]]
    # Advisory: it never counts as open work on the bundle.
    assert REASON not in body["bundles"][0]["open_review_reasons"]


def test_unassigned_option_absent_when_every_document_has_one(db_session):
    owner, proc = _case(db_session)
    full = _batch(db_session, owner, proceeding_id=proc.id)
    _doc(db_session, owner, full, proceeding_id=proc.id)
    body = client.get("/api/v1/triage").json()
    assert "unassigned" not in [
        o["value"] for o in body["filter_options"]["proceedings"]
    ]


def test_metadata_extraction_filing_the_document_clears_the_reason(db_session):
    """A proceeding assigned after ENRICH's first refresh drops the reason."""
    from app.services.ai_summary import enrich_document_with_ai

    owner, proc = _case(db_session)
    doc = _doc(db_session, owner, _batch(db_session, owner))
    refresh_review_reasons(doc, db_session)
    assert REASON in doc.review_reasons
    enrich_document_with_ai(
        doc,
        {"is_court_document": True, "az_court": proc.az_court},
        db_session,
    )
    assert doc.proceeding_id == proc.id
    assert REASON not in doc.review_reasons


def test_enrich_clears_the_reason_of_family_members_following_the_lead(db_session):
    """A member that prints no Aktenzeichen follows the lead into the proceeding."""
    from app.services.ai_summary import enrich_document_with_ai

    owner, proc = _case(db_session)
    batch = _batch(db_session, owner)
    lead = _doc(db_session, owner, batch, title="Lead")
    member = _doc(db_session, owner, batch, title="Anlage", parent_id=lead.id)
    refresh_review_reasons(member, db_session)
    assert REASON in member.review_reasons

    enrich_document_with_ai(
        lead,
        {"is_court_document": True, "az_court": proc.az_court},
        db_session,
    )
    assert member.proceeding_id == proc.id
    assert REASON not in member.review_reasons
