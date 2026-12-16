"""A cover letter that repeats its enclosure's invoice amount books nothing."""

import pytest

from app.models.database import Document, LegalCost
from app.models.enums import CostStatus, DocumentRole
from app.services.cost_service import CostService, materialize_cost_signal, remove_cost

SIGNAL = {"kind": "invoice_court", "amount": 80.0, "description": "Kostenrechnung"}


def _doc(db, case, title, *, role, parent=None):
    doc = Document(
        title=title,
        content=title,
        case_id=case.id,
        role=role,
        parent_id=parent.id if parent else None,
    )
    db.add(doc)
    db.commit()
    return doc


def _family(db, case, enclosures=1):
    cover = _doc(db, case, "cover", role=DocumentRole.COVER_LETTER)
    encl = [
        _doc(db, case, f"invoice {i}", role=DocumentRole.ENCLOSURE, parent=cover)
        for i in range(enclosures)
    ]
    return cover, encl


def _rows(db):
    return db.query(LegalCost).order_by(LegalCost.id).all()


@pytest.mark.unit
def test_enclosure_first_then_cover(db_session, sample_case):
    cover, (encl,) = _family(db_session, sample_case)
    kept = materialize_cost_signal(encl, SIGNAL, db_session)
    result = materialize_cost_signal(cover, SIGNAL, db_session)
    db_session.commit()
    assert result is kept
    assert [r.source_document_id for r in _rows(db_session)] == [encl.id]


@pytest.mark.unit
def test_cover_first_then_enclosure(db_session, sample_case):
    cover, (encl,) = _family(db_session, sample_case)
    materialize_cost_signal(cover, SIGNAL, db_session)
    materialize_cost_signal(encl, SIGNAL, db_session)
    db_session.commit()
    assert [r.source_document_id for r in _rows(db_session)] == [encl.id]


@pytest.mark.unit
def test_removed_enclosure_row_is_not_rebooked_for_cover(db_session, sample_case):
    cover, (encl,) = _family(db_session, sample_case)
    row = materialize_cost_signal(encl, SIGNAL, db_session)
    remove_cost(db_session, row)
    db_session.commit()
    result = materialize_cost_signal(cover, SIGNAL, db_session)
    db_session.commit()
    assert result is row
    assert len(_rows(db_session)) == 1
    assert _rows(db_session)[0].dismissed_at is not None


@pytest.mark.unit
def test_removed_cover_row_is_not_rebooked_for_enclosure(db_session, sample_case):
    cover, (encl,) = _family(db_session, sample_case)
    row = materialize_cost_signal(cover, SIGNAL, db_session)
    remove_cost(db_session, row)
    db_session.commit()
    result = materialize_cost_signal(encl, SIGNAL, db_session)
    db_session.commit()
    assert result is row
    assert len(_rows(db_session)) == 1
    assert _rows(db_session)[0].dismissed_at is not None


@pytest.mark.unit
def test_different_amounts_both_stay(db_session, sample_case):
    cover, (encl,) = _family(db_session, sample_case)
    materialize_cost_signal(cover, {**SIGNAL, "amount": 80.0}, db_session)
    materialize_cost_signal(encl, {**SIGNAL, "amount": 80.01}, db_session)
    db_session.commit()
    assert len(_rows(db_session)) == 2


@pytest.mark.unit
def test_two_equal_enclosures_both_stay(db_session, sample_case):
    cover, (a, b) = _family(db_session, sample_case, enclosures=2)
    materialize_cost_signal(a, SIGNAL, db_session)
    materialize_cost_signal(b, SIGNAL, db_session)
    materialize_cost_signal(cover, SIGNAL, db_session)
    db_session.commit()
    assert sorted(r.source_document_id for r in _rows(db_session)) == sorted(
        [a.id, b.id]
    )


@pytest.mark.unit
def test_paid_cover_row_stays(db_session, sample_case):
    cover, (encl,) = _family(db_session, sample_case)
    row = materialize_cost_signal(cover, SIGNAL, db_session)
    row.amount_paid = 80.0
    row.status = CostStatus.BEZAHLT
    db_session.commit()
    materialize_cost_signal(encl, SIGNAL, db_session)
    db_session.commit()
    assert len(_rows(db_session)) == 2


@pytest.mark.unit
def test_user_created_cover_row_stays(db_session, sample_case):
    cover, (encl,) = _family(db_session, sample_case)
    row = materialize_cost_signal(cover, SIGNAL, db_session)
    row.user_edited = True
    db_session.commit()
    materialize_cost_signal(encl, SIGNAL, db_session)
    db_session.commit()
    assert len(_rows(db_session)) == 2


@pytest.mark.unit
def test_offset_link_moves_to_kept_row(db_session, sample_case):
    cover, (encl,) = _family(db_session, sample_case)
    cover_row = materialize_cost_signal(cover, SIGNAL, db_session)
    vorschuss = LegalCost(
        case_id=sample_case.id,
        category=cover_row.category,
        title="Vorschuss",
        amount_net=50.0,
        amount_gross=50.0,
        offsets_cost_id=cover_row.id,
    )
    db_session.add(vorschuss)
    db_session.commit()
    kept = materialize_cost_signal(encl, SIGNAL, db_session)
    db_session.commit()
    db_session.refresh(vorschuss)
    assert vorschuss.offsets_cost_id == kept.id
    assert len(_rows(db_session)) == 2


@pytest.mark.unit
def test_disputed_cover_row_survives_re_enrichment(db_session, sample_case):
    cover, (encl,) = _family(db_session, sample_case)
    row = materialize_cost_signal(cover, SIGNAL, db_session)
    row.status = CostStatus.STRITTIG
    db_session.commit()
    materialize_cost_signal(encl, SIGNAL, db_session)
    db_session.commit()
    materialize_cost_signal(cover, SIGNAL, db_session)
    db_session.commit()
    assert len(_rows(db_session)) == 2
    assert row.status == CostStatus.STRITTIG
    materialize_cost_signal(encl, SIGNAL, db_session)
    db_session.commit()
    assert len(_rows(db_session)) == 2
    assert row.status == CostStatus.STRITTIG


@pytest.mark.unit
def test_paid_then_unpaid_cover_row_survives(db_session, sample_case):
    from app.services.cost_service import CostService

    cover, (encl,) = _family(db_session, sample_case)
    row = materialize_cost_signal(cover, SIGNAL, db_session)
    db_session.commit()
    service = CostService(db_session)
    service.mark_as_paid(row.id)
    service.mark_as_unpaid(row.id)
    db_session.commit()
    materialize_cost_signal(encl, SIGNAL, db_session)
    db_session.commit()
    assert len(_rows(db_session)) == 2


@pytest.mark.unit
@pytest.mark.parametrize("unpay", [False, True])
def test_worked_enclosure_row_still_suppresses_cover_row(
    db_session, sample_case, unpay
):
    cover, (encl,) = _family(db_session, sample_case)
    row = materialize_cost_signal(encl, SIGNAL, db_session)
    db_session.commit()
    service = CostService(db_session)
    service.mark_as_paid(row.id)
    if unpay:
        service.mark_as_unpaid(row.id)
    db_session.commit()
    materialize_cost_signal(cover, SIGNAL, db_session)
    db_session.commit()
    rows = _rows(db_session)
    assert [r.source_document_id for r in rows] == [encl.id]
    assert rows[0].auto_created is True and rows[0].user_edited is True


def _advance(kind):
    return {"kind": kind, "amount": 300.0, "description": "Vorschuss"}


@pytest.mark.unit
@pytest.mark.parametrize(
    "cover_kind,rows", [("vorschuss_court", 1), ("vorschuss_lawyer", 2)]
)
@pytest.mark.parametrize("cover_first", [True, False])
def test_cover_advance_folds_only_into_the_same_fee(
    db_session, sample_case, cover_first, cover_kind, rows
):
    cover, (encl,) = _family(db_session, sample_case)
    order = [(cover, cover_kind), (encl, "vorschuss_court")]
    if not cover_first:
        order.reverse()
    for doc, kind in order:
        materialize_cost_signal(doc, _advance(kind), db_session)
    db_session.commit()
    assert len(_rows(db_session)) == rows


@pytest.mark.unit
@pytest.mark.parametrize("kind,rows", [("vorschuss_court", 1), ("vorschuss_lawyer", 2)])
def test_removed_advance_only_blocks_the_same_fee(db_session, sample_case, kind, rows):
    _, (a, b) = _family(db_session, sample_case, enclosures=2)
    row = materialize_cost_signal(a, _advance("vorschuss_court"), db_session)
    remove_cost(db_session, row)
    db_session.commit()
    materialize_cost_signal(b, _advance(kind), db_session)
    db_session.commit()
    assert len(_rows(db_session)) == rows


@pytest.mark.unit
@pytest.mark.parametrize(
    "cover_kind,rows", [("vorschuss_court", 1), ("vorschuss_lawyer", 2)]
)
@pytest.mark.parametrize("cover_first", [True, False])
def test_cover_part_of_advance_folds_only_into_the_same_fee(
    db_session, sample_case, cover_first, cover_kind, rows
):
    cover, (encl,) = _family(db_session, sample_case)
    cover.content = "Von den 300,00 EUR fehlen noch 100,00 EUR."
    part = {**_advance(cover_kind), "amount": 100.0}
    order = [(cover, part), (encl, _advance("vorschuss_court"))]
    if not cover_first:
        order.reverse()
    for doc, signal in order:
        materialize_cost_signal(doc, signal, db_session)
    db_session.commit()
    assert len(_rows(db_session)) == rows
