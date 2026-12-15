"""An invoice's amount is its payable total: VAT is only added when the
document prints the gross that adding it would give."""

from datetime import datetime

import pytest

from app.models.database import Document
from app.models.enums import OriginatorType, SignificanceTier
from app.services.cost_service import _amount_printed, materialize_cost_signal


def _doc(db, case, content: str) -> Document:
    doc = Document(
        title="Rechnung",
        content=content,
        case_id=case.id,
        significance_tier=SignificanceTier.SIGNIFICANT,
        originator_type=OriginatorType.OWN,
        issued_date=datetime(2025, 5, 1),
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


def _delta(amount, vat_included=None, kind="invoice_lawyer"):
    d = {"kind": kind, "amount": amount, "description": "Rechnung"}
    if vat_included is not None:
        d["vat_included"] = vat_included
    return d


TOTAL_ONLY = "Netto 100,00 EUR\nMwSt. 19% 19,00 EUR\nGesamt 119,00 EUR"


@pytest.mark.unit
def test_unknown_flag_is_gross(db_session, sample_case):
    doc = _doc(db_session, sample_case, TOTAL_ONLY)
    row = materialize_cost_signal(doc, _delta(119.0), db_session)
    assert (row.amount_gross, row.amount_net) == (119.0, 100.0)


@pytest.mark.unit
def test_false_flag_with_only_total_printed_is_gross(db_session, sample_case):
    doc = _doc(db_session, sample_case, TOTAL_ONLY)
    row = materialize_cost_signal(doc, _delta(119.0, False), db_session)
    assert (row.amount_gross, row.amount_net) == (119.0, 100.0)


@pytest.mark.unit
def test_false_flag_with_larger_gross_printed_is_net(db_session, sample_case):
    doc = _doc(db_session, sample_case, "Summe netto 100,00\nGesamtbetrag 119,00")
    row = materialize_cost_signal(doc, _delta(100.0, False), db_session)
    assert (row.amount_gross, row.amount_net) == (119.0, 100.0)


@pytest.mark.unit
def test_true_flag_is_gross(db_session, sample_case):
    doc = _doc(db_session, sample_case, "")
    row = materialize_cost_signal(doc, _delta(119.0, True), db_session)
    assert (row.amount_gross, row.amount_net) == (119.0, 100.0)


@pytest.mark.unit
def test_court_invoice_has_no_vat(db_session, sample_case):
    doc = _doc(db_session, sample_case, "")
    for flag in (None, False, True):
        row = materialize_cost_signal(
            doc, _delta(238.0, flag, "invoice_court"), db_session
        )
        assert (row.amount_gross, row.amount_net) == (238.0, 238.0)
        assert row.vat_rate == 0.0


@pytest.mark.unit
def test_reenrichment_corrects_existing_row(db_session, sample_case):
    doc = _doc(db_session, sample_case, TOTAL_ONLY)
    first = materialize_cost_signal(doc, _delta(119.0, False), db_session)
    first.amount_gross = 141.61
    first.amount_net = 119.0
    db_session.commit()
    second = materialize_cost_signal(doc, _delta(119.0), db_session)
    assert second.id == first.id
    assert (second.amount_gross, second.amount_net) == (119.0, 100.0)


@pytest.mark.unit
@pytest.mark.parametrize(
    "text,found",
    [
        ("Gesamt 1.190,00 EUR", True),
        ("Gesamt 1190,00 EUR", True),
        ("total 1190.00", True),
        ("Betrag: 1190,00.", True),
        ("Gesamt 11.190,00", False),
        ("Gesamt 21190,00", False),
        ("Gesamt 1190,005", False),
        ("", False),
    ],
)
def test_amount_printed(text, found):
    assert _amount_printed(text, 1190.0) is found
