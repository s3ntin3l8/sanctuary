"""A court relay's proceeding governs what it forwards once ENRICH has
recognised the cover letter as a relay (METADATA ran before it knew)."""

from datetime import datetime
from unittest.mock import patch

import pytest

from app.models.database import Document, IngestBatch, Proceeding, User
from app.models.enums import (
    DocumentRole,
    IngestBatchSourceType,
    IngestBatchStatus,
    OriginatorType,
    ProceedingCourtLevel,
    ProceedingStatus,
    SignificanceTier,
)

pytestmark = pytest.mark.unit

LIVE_AZ = "2 K 100/25"
FOREIGN_AZ = "15 C 200/25"
OTHER_AZ = "3 F 1221/26"
RELAY_RESULT = {"court_relay": True}
PLAIN_RESULT: dict = {}


def _proc(db, case, az):
    p = Proceeding(
        case_id=case.id,
        court_name="Gericht",
        court_level=ProceedingCourtLevel.AG,
        az_court=az,
        status=ProceedingStatus.ACTIVE,
        is_draft=False,
    )
    db.add(p)
    db.flush()
    return p


def _family(db, case, member_az, *, extra_az=None, cover_originator=None):
    """A cover letter (not yet a relay) in LIVE_AZ with two enclosures."""
    owner = db.query(User).filter_by(email="admin@localhost").one()
    live = _proc(db, case, LIVE_AZ)
    other = _proc(db, case, OTHER_AZ)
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
            content="Das Gericht ... " * 20,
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
        "Bekanntgabe",
        role=DocumentRole.COVER_LETTER,
        originator_type=cover_originator or OriginatorType.COURT,
        sender="Amtsgericht",
        az_court=LIVE_AZ,
        proceeding_id=live.id,
    )
    enc1 = mk(
        "Antrag",
        role=DocumentRole.ENCLOSURE,
        parent_id=cover.id,
        originator_type=OriginatorType.OPPOSING,
        az_court=member_az,
    )
    enc2 = mk(
        "Anlage",
        role=DocumentRole.ENCLOSURE,
        parent_id=cover.id,
        originator_type=OriginatorType.OPPOSING,
        az_court=extra_az,
    )
    batch.proceeding_id = live.id
    db.commit()
    # What METADATA/BATCH_ANALYSIS left behind: each member under its own AZ.
    enc1.proceeding_id = other.id if member_az == OTHER_AZ else None
    db.commit()
    return batch, cover, enc1, enc2, live, other


def _enrich(db, doc, result):
    from app.services.intelligence.document_enricher import enrich

    with (
        patch("app.config.SessionLocal", return_value=db),
        patch.object(db, "close"),
        patch(
            "app.services.intelligence.document_enricher._call_enricher_sync",
            return_value=result,
        ),
    ):
        enrich(doc.id)
    db.expire_all()


@pytest.mark.parametrize("member_az", [FOREIGN_AZ, OTHER_AZ])
@pytest.mark.parametrize("relay_first", [True, False])
def test_relays_proceeding_governs_members_in_either_order(
    db_session, sample_case, member_az, relay_first
):
    batch, cover, enc1, enc2, live, _other = _family(db_session, sample_case, member_az)
    steps = [(cover, RELAY_RESULT), (enc1, PLAIN_RESULT), (enc2, PLAIN_RESULT)]
    if not relay_first:
        steps = steps[1:] + steps[:1]
    for d, result in steps:
        _enrich(db_session, d, result)

    for d in (cover, enc1, enc2):
        assert db_session.get(Document, d.id).proceeding_id == live.id
    assert db_session.get(Document, enc1.id).az_court == member_az  # as printed
    assert db_session.get(IngestBatch, batch.id).proceeding_id == live.id


def test_a_confirmed_member_is_not_moved(db_session, sample_case):
    _batch, cover, enc1, _enc2, live, other = _family(db_session, sample_case, OTHER_AZ)
    enc1.confirmed_at = datetime(2026, 9, 2)
    db_session.commit()

    _enrich(db_session, cover, RELAY_RESULT)

    assert db_session.get(Document, enc1.id).proceeding_id == other.id


def test_a_non_relay_cover_leaves_its_exhibit_under_its_own_az(db_session, sample_case):
    _batch, cover, enc1, _enc2, live, other = _family(
        db_session, sample_case, OTHER_AZ, cover_originator=OriginatorType.OPPOSING
    )

    _enrich(db_session, cover, {"court_relay": False})
    _enrich(db_session, enc1, PLAIN_RESULT)

    assert db_session.get(Document, enc1.id).proceeding_id == other.id


def test_a_relay_heading_a_sub_group_files_a_member_outside_its_parent_tree(
    db_session, sample_case
):
    """Triage can group documents without touching parent_id; the family is
    then the sub-group, and its relay head still governs the late enclosure."""
    from app.models.database import BatchSubGroup

    batch, cover, enc1, enc2, live, _other = _family(
        db_session, sample_case, FOREIGN_AZ
    )
    group = BatchSubGroup(batch_id=batch.id)
    db_session.add(group)
    db_session.flush()
    # enc1's parent chain ends at enc2, never at the cover: only the sub-group
    # ties it to the relay.
    enc2.parent_id = None
    enc1.parent_id = enc2.id
    for d in (cover, enc1, enc2):
        d.sub_group_id = group.id
    db_session.commit()

    _enrich(db_session, cover, RELAY_RESULT)
    _enrich(db_session, enc1, PLAIN_RESULT)

    assert db_session.get(Document, enc1.id).proceeding_id == live.id


def test_action_item_follows_the_proceeding_the_relay_filing_set(
    db_session, sample_case
):
    from app.models.database import ActionItem

    _batch, cover, enc1, _enc2, live, _other = _family(
        db_session, sample_case, FOREIGN_AZ
    )
    enc1.originator_type = OriginatorType.COURT
    db_session.commit()
    _enrich(db_session, cover, RELAY_RESULT)
    enc1.proceeding_id = None
    db_session.commit()

    _enrich(
        db_session,
        enc1,
        {
            "action_items": [
                {
                    "description": "Stellung nehmen",
                    "action_type": "deadline",
                    "due_date": "2026-12-01",
                    "addressee": "user",
                }
            ]
        },
    )

    items = db_session.query(ActionItem).filter_by(source_document_id=enc1.id).all()
    assert all(i.proceeding_id == live.id for i in items)
