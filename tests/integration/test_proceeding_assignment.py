"""A proceeding follows its Aktenzeichen; the court level alone never forks one."""

from datetime import UTC, datetime

import pytest

from app.models.database import Case, Document, IngestBatch, Proceeding, User
from app.models.enums import (
    CaseStatus,
    DocumentRole,
    IngestBatchSourceType,
    IngestBatchStatus,
    OriginatorType,
    ProceedingCourtLevel,
    ProceedingStatus,
)
from app.services.ai_summary import _apply_proceeding_extraction
from app.services.proceeding_rematch import (
    fill_proceeding_from_az,
    sync_batch_proceeding,
)

pytestmark = pytest.mark.integration

AZ = "2 K 92/25"


@pytest.fixture
def setup(db_session):
    owner = db_session.query(User).filter_by(email="admin@localhost").one()
    db_session.add(
        Case(id="PA-1", title="Teilung", status=CaseStatus.INTAKE, owner_id=owner.id)
    )
    proc = Proceeding(
        case_id="PA-1",
        court_name="Amtsgericht Ingolstadt",
        court_level=ProceedingCourtLevel.AG,
        az_court=AZ,
        status=ProceedingStatus.ACTIVE,
        is_draft=False,
    )
    batch = IngestBatch(
        owner_id=owner.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
        received_at=datetime(2026, 10, 9, tzinfo=UTC),
        case_id="PA-1",
    )
    db_session.add_all([proc, batch])
    db_session.flush()

    def doc(role, proceeding_id=None, az=AZ):
        d = Document(
            title=f"{role.value}",
            owner_id=owner.id,
            case_id="PA-1",
            ingest_batch_id=batch.id,
            role=role,
            originator_type=OriginatorType.COURT,
            az_court=az,
            proceeding_id=proceeding_id,
        )
        db_session.add(d)
        db_session.flush()
        return d

    return db_session, proc, batch, doc


@pytest.mark.parametrize("level", ["lg", "olg", "other"])
def test_same_az_with_other_level_does_not_fork_or_close(setup, level):
    db, proc, _batch, doc = setup
    d = doc(DocumentRole.STANDALONE, proc.id)
    _apply_proceeding_extraction(
        d,
        {
            "is_court_document": True,
            "az_court": AZ,
            "court_level": level,
            "court_name": "Landgericht Ingolstadt",
        },
        db,
    )
    db.flush()
    assert db.query(Proceeding).filter_by(case_id="PA-1").count() == 1
    assert proc.status == ProceedingStatus.ACTIVE
    assert d.proceeding_id == proc.id
    assert proc.court_level == ProceedingCourtLevel.AG


def test_different_az_still_forks_a_new_instance(setup):
    db, proc, _batch, doc = setup
    d = doc(DocumentRole.STANDALONE, proc.id)
    _apply_proceeding_extraction(
        d,
        {
            "is_court_document": True,
            "az_court": "22 T 342/26",
            "court_level": "lg",
            "court_name": "Landgericht Ingolstadt",
        },
        db,
    )
    db.flush()
    assert d.proceeding_id != proc.id
    assert proc.status == ProceedingStatus.CLOSED


def test_fill_assigns_existing_proceeding_by_az_only(setup):
    db, proc, _batch, doc = setup
    cover = doc(DocumentRole.COVER_LETTER)
    other = doc(DocumentRole.ENCLOSURE, az="99 K 1/25")
    assert fill_proceeding_from_az(db, cover) is True
    assert cover.proceeding_id == proc.id
    assert fill_proceeding_from_az(db, other) is False
    assert other.proceeding_id is None
    assert db.query(Proceeding).filter_by(case_id="PA-1").count() == 1


def test_batch_follows_cover_letter_then_majority(setup):
    db, proc, batch, doc = setup
    second = Proceeding(
        case_id="PA-1",
        court_name="Landgericht Ingolstadt",
        court_level=ProceedingCourtLevel.LG,
        az_court="22 T 1/26",
        status=ProceedingStatus.ACTIVE,
        is_draft=False,
    )
    db.add(second)
    db.flush()
    cover = doc(DocumentRole.COVER_LETTER, proc.id)
    doc(DocumentRole.ENCLOSURE, second.id)
    doc(DocumentRole.ENCLOSURE, second.id)
    sync_batch_proceeding(db, batch)
    assert batch.proceeding_id == proc.id  # cover letter wins
    cover.role = DocumentRole.ENCLOSURE
    db.flush()
    sync_batch_proceeding(db, batch)
    assert batch.proceeding_id == second.id  # majority


def test_an_exhibit_never_forks_or_closes_a_proceeding(setup):
    """An exhibit's own Aktenzeichen belongs to whatever it copies; it must not
    seed a proceeding or close the live one."""
    db, proc, _batch, doc = setup
    motion = doc(DocumentRole.COVER_LETTER, proc.id)
    motion.originator_type = OriginatorType.OPPOSING
    exhibit = doc(DocumentRole.ENCLOSURE, proc.id, az="3 F 1068/26")
    exhibit.parent_id = motion.id
    db.flush()

    reason = _apply_proceeding_extraction(
        exhibit,
        {"is_court_document": True, "az_court": "3 F 1068/26", "court_level": "ag"},
        db,
    )
    db.flush()

    assert reason and reason.startswith("exhibit")
    assert proc.status == ProceedingStatus.ACTIVE
    assert db.query(Proceeding).filter_by(case_id="PA-1").count() == 1


def test_a_new_instance_moves_its_family_not_the_whole_bundle(setup):
    db, proc, _batch, doc = setup
    cover = doc(DocumentRole.STANDALONE, proc.id)
    enclosure = doc(DocumentRole.ENCLOSURE, proc.id, az=None)
    enclosure.parent_id = cover.id
    unrelated = doc(DocumentRole.STANDALONE, proc.id, az=None)
    db.flush()

    _apply_proceeding_extraction(
        cover,
        {
            "is_court_document": True,
            "az_court": "22 T 342/26",
            "court_level": "lg",
            "court_name": "Landgericht Ingolstadt",
        },
        db,
    )
    db.flush()

    assert cover.proceeding_id != proc.id
    assert enclosure.proceeding_id == cover.proceeding_id
    assert unrelated.proceeding_id == proc.id


def test_pre_trial_correspondence_attaches_to_existing_out_of_court_proceeding(
    db_session,
):
    from app.services.ai_summary import enrich_document_with_ai
    from app.services.case_service import get_or_create_case_from_reference

    owner = db_session.query(User).filter_by(email="admin@localhost").one()
    # 1. Draft case created from pre-trial reference
    case, proc, _ = get_or_create_case_from_reference(
        db_session, "7917-24", is_draft=True
    )
    assert proc.court_name == "Außergerichtlich"
    assert proc.az_court is None

    # 2. Subsequent out-of-court document arrives matching internal_id with no court AZ
    batch = IngestBatch(
        owner_id=owner.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
        received_at=datetime(2026, 10, 19, tzinfo=UTC),
    )
    db_session.add(batch)
    db_session.flush()

    doc = Document(
        owner_id=owner.id,
        ingest_batch_id=batch.id,
        title="Schreiben Gegenanwalt",
        case_id="_TRIAGE",
        role=DocumentRole.STANDALONE,
        originator_type=OriginatorType.OPPOSING,
    )
    db_session.add(doc)
    db_session.flush()

    enrich_document_with_ai(
        doc,
        {
            "internal_id": "7917-24",
            "az_court": None,
            "document_type": "letter",
            "significance_tier": "significant",
            "action_items": [],
            "passages": [],
        },
        db_session,
    )
    db_session.flush()

    assert doc.case_id == case.id
    assert doc.proceeding_id == proc.id


def test_set_proceeding_moves_case_of_derived_rows_filed_from_triage(setup):
    from app.models.database import CostSignal
    from app.models.enums import CostSignalType
    from app.services.document_proceeding import set_proceeding

    db, proc, _batch, doc = setup
    d = doc(DocumentRole.STANDALONE)
    d.case_id = "_TRIAGE"
    db.flush()
    sig = CostSignal(
        case_id="_TRIAGE",
        proceeding_id=None,
        source_document_id=d.id,
        signal_type=CostSignalType.STREITWERT,
        amount=1000.0,
    )
    db.add(sig)
    db.flush()

    d.case_id = "PA-1"
    set_proceeding(db, d, proc.id)
    db.flush()
    db.refresh(sig)

    assert (sig.case_id, sig.proceeding_id) == ("PA-1", proc.id)


def test_filing_into_case_without_proceeding_moves_derived_rows(setup):
    from app.models.database import CostSignal
    from app.models.enums import CostSignalType
    from app.services.triage_confirmation import confirm_document

    db, _proc, _batch, doc = setup
    d = doc(DocumentRole.STANDALONE)
    d.case_id = "_TRIAGE"
    d.proceeding_id = None
    d.az_court = None
    db.flush()
    sig = CostSignal(
        case_id="_TRIAGE",
        proceeding_id=None,
        source_document_id=d.id,
        signal_type=CostSignalType.STREITWERT,
        amount=1000.0,
    )
    db.add(sig)
    db.flush()

    confirm_document(db, d.id, case_id="PA-1")
    db.flush()
    db.refresh(sig)

    assert d.proceeding_id is None
    assert (sig.case_id, sig.proceeding_id) == ("PA-1", None)
