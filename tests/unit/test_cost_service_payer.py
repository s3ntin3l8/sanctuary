"""Only what the user's side is asked to pay is booked, and only once."""

import pytest

from app.models.database import Document, LegalCost
from app.models.enums import CostCategory, CostStatus, DocumentRole
from app.services.cost_service import (
    materialize_cost_signal,
    remove_cost,
    restore_cost,
)
from app.services.intelligence import prompts
from app.services.intelligence.document_enricher import _apply_enrichment
from app.services.intelligence.schemas import DocumentEnrichment

SIGNAL = {"kind": "vorschuss_court", "amount": 3000.0, "description": "Vorschuss"}
BILL = {"kind": "invoice_court", "amount": 900.0, "description": "Kostenrechnung"}
PART = {**BILL, "amount": 300.0, "description": "Restbetrag"}


def _doc(db, case, content="x", *, role=DocumentRole.ENCLOSURE, parent=None):
    doc = Document(
        title="doc",
        content=content,
        case_id=case.id,
        role=role,
        parent_id=parent.id if parent else None,
    )
    db.add(doc)
    db.commit()
    return doc


def _family(db, case, cover_text="Von den 900,00 EUR fehlen noch 300,00 EUR."):
    cover = _doc(db, case, cover_text, role=DocumentRole.COVER_LETTER)
    return cover, _doc(db, case, parent=cover)


def _rows(db):
    return db.query(LegalCost).order_by(LegalCost.id).all()


@pytest.mark.unit
@pytest.mark.parametrize("payer", ["opposing", "other"])
def test_other_payer_books_nothing(db_session, sample_case, payer):
    doc = _doc(db_session, sample_case)
    signal = {**SIGNAL, "payer": payer}
    assert materialize_cost_signal(doc, signal, db_session) is None
    assert _rows(db_session) == []


@pytest.mark.unit
@pytest.mark.parametrize("payer", ["user", None])
def test_user_or_unknown_payer_books(db_session, sample_case, payer):
    doc = _doc(db_session, sample_case)
    materialize_cost_signal(doc, {**SIGNAL, "payer": payer}, db_session)
    assert len(_rows(db_session)) == 1


@pytest.mark.unit
def test_rerun_removes_untouched_row(db_session, sample_case):
    doc = _doc(db_session, sample_case)
    materialize_cost_signal(doc, SIGNAL, db_session)
    db_session.commit()
    materialize_cost_signal(doc, {**SIGNAL, "payer": "opposing"}, db_session)
    db_session.commit()
    assert _rows(db_session) == []


@pytest.mark.unit
@pytest.mark.parametrize("touch", ["edited", "paid", "dismissed", "restored"])
def test_rerun_keeps_touched_row_unchanged(db_session, sample_case, touch):
    doc = _doc(db_session, sample_case)
    row = materialize_cost_signal(doc, SIGNAL, db_session)
    if touch == "edited":
        row.user_edited = True
    elif touch == "paid":
        row.amount_paid = 3000.0
        row.status = CostStatus.BEZAHLT
    else:
        remove_cost(db_session, row)
        if touch == "restored":
            restore_cost(db_session, row)
    db_session.commit()
    before = (row.amount_gross, row.status, row.dismissed_at)

    materialize_cost_signal(
        doc, {**SIGNAL, "amount": 1.0, "payer": "opposing"}, db_session
    )
    db_session.commit()

    assert _rows(db_session) == [row]
    db_session.refresh(row)
    assert (row.amount_gross, row.status, row.dismissed_at) == before


@pytest.mark.unit
@pytest.mark.parametrize("payer,booked", [("Opposing", 0), ("user", 1)])
def test_enricher_passes_payer_on(db_session, sample_case, payer, booked):
    doc = _doc(db_session, sample_case)
    result = DocumentEnrichment.model_validate(
        {"cost_delta": {**SIGNAL, "direction": "outgoing", "payer": payer}}
    ).model_dump()
    _apply_enrichment(doc, result, db=db_session)
    assert len(_rows(db_session)) == booked


@pytest.mark.unit
def test_removing_a_row_clears_offset_links(db_session, sample_case):
    doc = _doc(db_session, sample_case)
    row = materialize_cost_signal(doc, SIGNAL, db_session)
    advance = LegalCost(
        case_id=sample_case.id,
        category=row.category,
        title="Vorschuss",
        amount_net=50.0,
        amount_gross=50.0,
        offsets_cost_id=row.id,
    )
    db_session.add(advance)
    db_session.commit()
    materialize_cost_signal(doc, {**SIGNAL, "payer": "opposing"}, db_session)
    db_session.commit()
    db_session.refresh(advance)
    assert _rows(db_session) == [advance]
    assert advance.offsets_cost_id is None


@pytest.mark.unit
def test_unreadable_payer_is_unknown():
    result = DocumentEnrichment.model_validate(
        {"cost_delta": {**SIGNAL, "payer": "court"}}
    )
    assert result.cost_delta.payer is None


@pytest.mark.unit
def test_partial_amount_bill_first(db_session, sample_case):
    cover, encl = _family(db_session, sample_case)
    bill = materialize_cost_signal(encl, BILL, db_session)
    assert materialize_cost_signal(cover, PART, db_session) is bill
    db_session.commit()
    assert [r.source_document_id for r in _rows(db_session)] == [encl.id]


@pytest.mark.unit
def test_partial_amount_cover_first(db_session, sample_case):
    cover, encl = _family(db_session, sample_case)
    materialize_cost_signal(cover, PART, db_session)
    materialize_cost_signal(encl, BILL, db_session)
    db_session.commit()
    assert [r.source_document_id for r in _rows(db_session)] == [encl.id]


@pytest.mark.unit
def test_partial_cover_rerun_folds_into_bill(db_session, sample_case):
    cover, encl = _family(db_session, sample_case, cover_text="Rechnung")
    materialize_cost_signal(cover, PART, db_session)
    materialize_cost_signal(encl, BILL, db_session)
    cover.content = "Restbetrag zu 900,00 EUR"
    materialize_cost_signal(cover, PART, db_session)
    db_session.commit()
    assert [r.source_document_id for r in _rows(db_session)] == [encl.id]


@pytest.mark.unit
@pytest.mark.parametrize("bill_first", [True, False])
def test_unrelated_cover_bill_still_books(db_session, sample_case, bill_first):
    cover, encl = _family(db_session, sample_case, cover_text="Unsere Kosten: 300,00")
    order = [(encl, BILL), (cover, PART)]
    for doc, signal in order if bill_first else reversed(order):
        materialize_cost_signal(doc, signal, db_session)
    db_session.commit()
    assert sorted(r.amount_gross for r in _rows(db_session)) == [300.0, 900.0]


@pytest.mark.unit
def test_removed_bill_is_not_rebooked_in_part(db_session, sample_case):
    cover, encl = _family(db_session, sample_case)
    bill = materialize_cost_signal(encl, BILL, db_session)
    remove_cost(db_session, bill)
    db_session.commit()
    assert materialize_cost_signal(cover, PART, db_session) is bill
    assert _rows(db_session) == [bill]


@pytest.mark.unit
def test_prompt_names_payer_and_announcements():
    text = prompts.DOCUMENT_ENRICHER_SYSTEM
    assert '"payer": "user|opposing|other|null"' in text
    assert "ONLY for a document that itself demands the payment" in text
    assert "announces or authorises a fee" in text


@pytest.mark.unit
def test_reenrich_keeps_user_corrected_amounts(db_session, sample_case):
    from app.services.cost_service import update_cost

    doc = _doc(db_session, sample_case)
    row = materialize_cost_signal(doc, SIGNAL, db_session)
    update_cost(
        db_session,
        row,
        {
            "amount_net": 100.0,
            "vat_rate": 0.19,
            "category": CostCategory.SACHVERSTAENDIGER,
        },
    )
    db_session.commit()
    edited = (
        row.amount_net,
        row.amount_gross,
        row.vat_rate,
        row.category,
        row.advance_for,
    )

    again = materialize_cost_signal(
        doc, {**SIGNAL, "kind": "invoice_lawyer"}, db_session
    )
    db_session.commit()

    assert again is row
    assert (
        row.amount_net,
        row.amount_gross,
        row.vat_rate,
        row.category,
        row.advance_for,
    ) == edited
    assert row.amount_net == 100.0
    assert row.category == CostCategory.SACHVERSTAENDIGER


@pytest.mark.unit
def test_reenrich_updates_untouched_row(db_session, sample_case):
    doc = _doc(db_session, sample_case)
    row = materialize_cost_signal(doc, SIGNAL, db_session)
    db_session.commit()

    materialize_cost_signal(
        doc, {**SIGNAL, "kind": "invoice_lawyer", "amount": 4000.0}, db_session
    )
    db_session.commit()

    assert row.amount_gross == 4000.0
    assert row.amount_net == round(4000.0 / 1.19, 2)
    assert row.vat_rate == 0.19
    assert row.category == CostCategory.ANWALTSKOSTEN
    assert row.advance_for is None
    assert len(_rows(db_session)) == 1
