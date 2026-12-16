"""An advance is part of the estimated fee it pays towards, not an extra cost."""

from datetime import datetime

import pytest
from tests.unit.test_case_service_cost_rollup import (
    _add_signal,
    _make_case,
    _make_proceeding,
)

from app.models.database import Document, LegalCost
from app.models.enums import (
    AdvanceFor,
    CostCategory,
    CostStatus,
    OriginatorType,
)
from app.services.case_overview_service import build_financials
from app.services.case_service import (
    build_proceeding_exposure,
    recompute_total_cost_exposure,
)
from app.services.cost_service import materialize_cost_signal

pytestmark = pytest.mark.unit

# (advance_for, key of the fee line in the exposure row)
LINES = [
    (AdvanceFor.LAWYER, "own_lawyer_gross"),
    (AdvanceFor.COURT, "court_fee_charged"),
]


def _setup(db):
    case = _make_case(db, worst_case=False)
    proc = _make_proceeding(db, case.id)
    _add_signal(db, case.id, proc.id, "streitwert", amount=10_000)
    db.commit()
    return case, proc


def _book(db, case, proc, gross, category=CostCategory.VORSCHUSS, **kwargs):
    cost = LegalCost(
        case_id=case.id,
        proceeding_id=proc.id,
        category=category,
        title="Cost",
        amount_net=gross,
        amount_gross=gross,
        status=CostStatus.OFFEN,
        **kwargs,
    )
    db.add(cost)
    db.commit()
    return cost


def _exposure(db, case):
    (row,) = build_proceeding_exposure(case.id, db)
    assert row["subtotal"] == pytest.approx(
        row["own_lawyer_gross"]
        + row["court_fee_charged"]
        + row["opposing_gross"]
        + row["other_gross"]
    )
    return row, recompute_total_cost_exposure(case.id, db) / 100


@pytest.mark.parametrize("advance_for,line", LINES)
def test_advance_below_estimate_adds_nothing(db_session, advance_for, line):
    case, proc = _setup(db_session)
    before, headline = _exposure(db_session, case)
    advance = _book(db_session, case, proc, 10.0, advance_for=advance_for)

    row, after = _exposure(db_session, case)

    assert row[line] == before[line]
    assert row["subtotal"] == before["subtotal"]
    assert after == headline
    assert row["other_gross"] == 0
    assert [c.id for c in row["invoices_other"]] == [advance.id]


@pytest.mark.parametrize("advance_for,line", LINES)
def test_advances_above_estimate_replace_it(db_session, advance_for, line):
    case, proc = _setup(db_session)
    before, headline = _exposure(db_session, case)
    half = before[line] / 2 + 100
    for _ in range(2):
        _book(db_session, case, proc, half, advance_for=advance_for)

    row, after = _exposure(db_session, case)

    assert row[line] == pytest.approx(2 * half)
    assert row["other_gross"] == 0
    assert row["subtotal"] == pytest.approx(before["subtotal"] + 200)
    assert after == pytest.approx(headline + 200, abs=0.01)


@pytest.mark.parametrize("advance_for,line", LINES)
@pytest.mark.parametrize("share", [0.5, 1.5], ids=["below", "above"])
def test_served_buckets_add_up_and_mark_the_advance(
    db_session, advance_for, line, share
):
    case, proc = _setup(db_session)
    (before,) = build_financials(db_session, case).instances
    estimate = getattr(before, line)
    assert estimate > 0
    amount = round(estimate * share, 2)
    advance = _book(db_session, case, proc, amount, advance_for=advance_for)
    manual = _book(db_session, case, proc, 40.0)

    (served,) = build_financials(db_session, case).instances

    assert served.subtotal == pytest.approx(
        served.own_lawyer_gross
        + served.court_fee_charged
        + served.opposing_gross
        + served.other_gross
    )
    assert getattr(served, line) == pytest.approx(max(estimate, amount))
    assert served.other_gross == 40
    assert {r.id: r.counted_in for r in served.invoices_other} == {
        advance.id: advance_for,
        manual.id: None,
    }


def test_without_streitwert_nothing_is_in_the_subtotal(db_session):
    case = _make_case(db_session)
    proc = _make_proceeding(db_session, case.id)
    _book(db_session, case, proc, 300.0, advance_for=AdvanceFor.COURT)

    (served,) = build_financials(db_session, case).instances

    assert served.subtotal == served.other_gross == 0
    assert [r.counted_in for r in served.invoices_other] == [None]


@pytest.mark.parametrize(
    "advance_for,category",
    [
        (AdvanceFor.LAWYER, CostCategory.ANWALTSKOSTEN),
        (AdvanceFor.COURT, CostCategory.GERICHTSKOSTEN),
    ],
)
def test_advance_counts_next_to_the_final_bill(db_session, advance_for, category):
    case, proc = _setup(db_session)
    _book(db_session, case, proc, 700.0, category=category)
    before, headline = _exposure(db_session, case)
    _book(db_session, case, proc, 300.0, advance_for=advance_for)

    row, after = _exposure(db_session, case)

    assert row["other_gross"] == 300
    assert row["subtotal"] == pytest.approx(before["subtotal"] + 300)
    assert after == pytest.approx(headline + 300, abs=0.01)


@pytest.mark.parametrize(
    "kwargs,added",
    [
        ({}, 300.0),  # a manual advance names no fee
        ({"advance_for": AdvanceFor.LAWYER, "dismissed_at": datetime(2026, 4, 2)}, 0),
    ],
)
def test_manual_and_dismissed_advances(db_session, kwargs, added):
    case, proc = _setup(db_session)
    before, headline = _exposure(db_session, case)
    _book(db_session, case, proc, 300.0, **kwargs)

    row, after = _exposure(db_session, case)

    assert row["own_lawyer_gross"] == before["own_lawyer_gross"]
    assert row["other_gross"] == added
    assert row["subtotal"] == pytest.approx(before["subtotal"] + added)
    assert after == pytest.approx(headline + added, abs=0.01)


@pytest.mark.parametrize(
    "kind,advance_for",
    [("vorschuss_lawyer", "lawyer"), ("vorschuss_court", "court")],
)
def test_enrichment_sets_and_keeps_advance_for(db_session, kind, advance_for):
    case, proc = _setup(db_session)
    doc = Document(
        title="Vorschussrechnung",
        case_id=case.id,
        proceeding_id=proc.id,
        originator_type=OriginatorType.OWN,
    )
    db_session.add(doc)
    db_session.commit()
    before, headline = _exposure(db_session, case)

    for _ in range(2):  # creation, then re-enrichment
        cost = materialize_cost_signal(doc, {"kind": kind, "amount": 100.0}, db_session)
        db_session.commit()
        assert cost.advance_for == advance_for

    row, after = _exposure(db_session, case)
    assert row["subtotal"] == before["subtotal"]
    assert after == headline

    # Read again as the final bill: it is no advance any more.
    bill = kind.replace("vorschuss", "invoice")
    cost = materialize_cost_signal(doc, {"kind": bill, "amount": 100.0}, db_session)
    db_session.commit()
    assert cost.advance_for is None


@pytest.mark.parametrize("stored", [None, AdvanceFor.COURT])
def test_reenrichment_sets_advance_for_on_an_existing_row(db_session, stored):
    case, proc = _setup(db_session)
    doc = Document(title="Vorschussrechnung", case_id=case.id, proceeding_id=proc.id)
    db_session.add(doc)
    db_session.commit()
    row = _book(
        db_session,
        case,
        proc,
        100.0,
        advance_for=stored,
        source_document_id=doc.id,
        auto_created=True,
    )

    signal = {"kind": "vorschuss_lawyer", "amount": 100.0}
    assert materialize_cost_signal(doc, signal, db_session) is row
    db_session.commit()

    assert row.advance_for == AdvanceFor.LAWYER
