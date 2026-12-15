"""A cover letter that prints no Aktenzeichen is filed under the proceeding its
enclosures agree on, once ENRICH has set its document type."""

from datetime import datetime
from unittest.mock import patch

import pytest

from app.models.database import Case, Document, IngestBatch, Proceeding, User
from app.models.enums import (
    CaseStatus,
    DocumentRole,
    DocumentType,
    IngestBatchSourceType,
    IngestBatchStatus,
    Jurisdiction,
    OriginatorType,
    ProceedingCourtLevel,
    ProceedingStatus,
    SignificanceTier,
)

pytestmark = pytest.mark.unit

AZ_A = "2 K 100/25"
AZ_B = "3 F 1221/26"


def _proc(db, case_id, az):
    p = Proceeding(
        case_id=case_id,
        court_name="Gericht",
        court_level=ProceedingCourtLevel.AG,
        az_court=az,
        status=ProceedingStatus.ACTIVE,
        is_draft=False,
    )
    db.add(p)
    db.flush()
    return p


def _family(
    db,
    case,
    *,
    enclosure_procs,
    cover_type="correspondence",
    cover_az=None,
    cover_originator=OriginatorType.OPPOSING,
):
    """A lawyer's cover letter (no proceeding) with one enclosure per entry of
    ``enclosure_procs`` (a Proceeding or None)."""
    owner = db.query(User).filter_by(email="admin@localhost").one()
    batch = IngestBatch(
        owner_id=owner.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
        case_id=case.id,
    )
    db.add(batch)
    db.flush()

    def mk(title, **kw):
        d = Document(
            title=title,
            content="Sehr geehrte Damen und Herren ... " * 20,
            owner_id=owner.id,
            case_id=case.id,
            ingest_batch_id=batch.id,
            significance_tier=SignificanceTier.SIGNIFICANT,
            issued_date=datetime(2026, 9, 1),
            **kw,
        )
        db.add(d)
        db.flush()
        return d

    cover = mk(
        "Anschreiben",
        role=DocumentRole.COVER_LETTER,
        originator_type=cover_originator,
        az_court=cover_az,
    )
    encs = [
        mk(
            f"Anlage {i}",
            role=DocumentRole.ENCLOSURE,
            parent_id=cover.id,
            originator_type=OriginatorType.COURT,
            proceeding_id=p.id if p else None,
        )
        for i, p in enumerate(enclosure_procs)
    ]
    db.commit()
    return batch, cover, encs


def _enrich(db, doc, document_type):
    from app.services.intelligence.document_enricher import enrich

    with (
        patch("app.config.SessionLocal", return_value=db),
        patch.object(db, "close"),
        patch(
            "app.services.intelligence.document_enricher._call_enricher_sync",
            return_value={"document_type": document_type},
        ),
    ):
        enrich(doc.id)
    db.expire_all()


def _proc_of(db, doc):
    return db.get(Document, doc.id).proceeding_id


def test_agreeing_enclosures_file_the_cover_letter(db_session, sample_case):
    a = _proc(db_session, sample_case.id, AZ_A)
    other = _proc(db_session, sample_case.id, AZ_B)
    batch, cover, (e1, e2, e3) = _family(
        db_session, sample_case, enclosure_procs=[a, a, None]
    )

    _enrich(db_session, cover, "correspondence")

    assert _proc_of(db_session, cover) == a.id
    # a member that prints no Aktenzeichen now follows the head
    assert _proc_of(db_session, e3) == a.id
    assert db_session.get(IngestBatch, batch.id).proceeding_id == a.id
    assert other.id != a.id
    assert db_session.query(Proceeding).count() == 2  # nothing created


def test_relay_typed_cover_letter_is_filed_too(db_session, sample_case):
    a = _proc(db_session, sample_case.id, AZ_A)
    # court-originated, so reconcile keeps the AI's document_type "relay"
    _batch, cover, _encs = _family(
        db_session,
        sample_case,
        enclosure_procs=[a],
        cover_originator=OriginatorType.COURT,
    )

    _enrich(db_session, cover, "relay")

    assert db_session.get(Document, cover.id).document_type == DocumentType.RELAY
    assert _proc_of(db_session, cover) == a.id


def test_disagreeing_enclosures_leave_the_cover_letter_unfiled(db_session, sample_case):
    a = _proc(db_session, sample_case.id, AZ_A)
    b = _proc(db_session, sample_case.id, AZ_B)
    _batch, cover, _encs = _family(db_session, sample_case, enclosure_procs=[a, b])

    _enrich(db_session, cover, "correspondence")

    assert _proc_of(db_session, cover) is None


def test_a_motion_with_an_exhibit_is_not_filed(db_session, sample_case):
    a = _proc(db_session, sample_case.id, AZ_A)
    _batch, cover, _encs = _family(db_session, sample_case, enclosure_procs=[a])

    _enrich(db_session, cover, "motion")

    assert db_session.get(Document, cover.id).document_type == DocumentType.MOTION
    assert _proc_of(db_session, cover) is None


def test_a_head_with_its_own_aktenzeichen_is_not_filed(db_session, sample_case):
    a = _proc(db_session, sample_case.id, AZ_A)
    _batch, cover, _encs = _family(
        db_session, sample_case, enclosure_procs=[a], cover_az="9 O 7/26"
    )

    _enrich(db_session, cover, "correspondence")

    assert _proc_of(db_session, cover) is None


def test_a_confirmed_head_is_not_filed(db_session, sample_case):
    a = _proc(db_session, sample_case.id, AZ_A)
    _batch, cover, _encs = _family(db_session, sample_case, enclosure_procs=[a])
    cover.confirmed_at = datetime(2026, 9, 2)
    db_session.commit()

    _enrich(db_session, cover, "correspondence")

    assert _proc_of(db_session, cover) is None


def test_an_enclosure_in_another_case_does_not_file_the_head(db_session, sample_case):
    foreign = Case(
        id="TEST-002",
        title="Other",
        status=CaseStatus.INTAKE,
        jurisdiction=Jurisdiction.DE,
    )
    db_session.add(foreign)
    db_session.commit()
    elsewhere = _proc(db_session, foreign.id, AZ_A)
    _batch, cover, _encs = _family(db_session, sample_case, enclosure_procs=[elsewhere])

    _enrich(db_session, cover, "correspondence")

    assert _proc_of(db_session, cover) is None
