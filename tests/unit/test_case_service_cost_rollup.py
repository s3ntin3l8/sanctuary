"""Tests for Case.total_cost_exposure rollup (RVG/GKG calculator-based)."""

import pytest

from app.models.database import Case, CostSignal, Document, LegalCost, Proceeding
from app.models.enums import (
    CaseStatus,
    CaseType,
    CostCategory,
    CostSignalType,
    CostStatus,
    Jurisdiction,
    OriginatorType,
    ProceedingCourtLevel,
    ProceedingStatus,
)
from app.services.case_service import (
    build_proceeding_exposure,
    recompute_split_ruling_exposures,
    recompute_total_cost_exposure,
)
from app.services.fees.calculator import lawyer_fees

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_case(db, case_id="C-001", case_type=CaseType.CIVIL, worst_case=True):
    case = Case(
        id=case_id,
        title="Test",
        status=CaseStatus.INTAKE,
        jurisdiction=Jurisdiction.DE,
        case_type=case_type,
        assume_worst_case=worst_case,
        total_cost_exposure=0,
    )
    db.add(case)
    db.flush()
    return case


def _make_proceeding(db, case_id, level=ProceedingCourtLevel.AG):
    proc = Proceeding(
        case_id=case_id,
        court_name="Amtsgericht Hamburg",
        court_level=level,
        status=ProceedingStatus.ACTIVE,
    )
    db.add(proc)
    db.flush()
    return proc


def _add_signal(db, case_id, proc_id, kind, amount=None, allocation=None):
    """Create a source Document + linked CostSignal for the given kind."""
    doc = Document(
        title=f"Signal {kind}",
        case_id=case_id,
        proceeding_id=proc_id,
        originator_type=OriginatorType.COURT,
    )
    db.add(doc)
    db.flush()
    signal = CostSignal(
        case_id=case_id,
        proceeding_id=proc_id,
        source_document_id=doc.id,
        signal_type=CostSignalType(kind),
        amount=amount,
        allocation=allocation,
    )
    db.add(signal)
    db.flush()
    return doc


# ---------------------------------------------------------------------------
# Guard tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_recompute_ignores_triage(db_session):
    assert recompute_total_cost_exposure("_TRIAGE", db_session) == 0


@pytest.mark.unit
def test_recompute_missing_case(db_session):
    assert recompute_total_cost_exposure("DOES-NOT-EXIST", db_session) == 0


@pytest.mark.unit
def test_recompute_no_proceedings(db_session, sample_case):
    result = recompute_total_cost_exposure(sample_case.id, db_session)
    assert result == 0
    db_session.expire_all()
    assert db_session.get(Case, sample_case.id).total_cost_exposure == 0


@pytest.mark.unit
def test_recompute_proceeding_without_streitwert(db_session):
    """Proceedings with no streitwert signal contribute 0 to the rollup."""
    case = _make_case(db_session)
    proc = _make_proceeding(db_session, case.id)
    # Cost-ruling signal but NO streitwert → skip
    _add_signal(db_session, case.id, proc.id, "cost_ruling", allocation={"loser": 1.0})
    db_session.commit()

    assert recompute_total_cost_exposure(case.id, db_session) == 0


# ---------------------------------------------------------------------------
# Civil case — streitwert projection
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_civil_worst_case_no_ruling_ag_10k():
    """Civil AG, streitwert €10K, worst_case=True, no ruling → full exposure."""
    # Expected (golden values from test_fees_calculator.py):
    # own lawyer gross  1850.45
    # court (×1.0)     1842.00
    # opposing (×1.0)  1850.45
    # total EUR = 5542.90 → 554290 cents
    pass


@pytest.mark.unit
def test_civil_worst_case_no_ruling(db_session):
    case = _make_case(db_session, worst_case=True)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    _add_signal(db_session, case.id, proc.id, "streitwert", amount=10_000)
    db_session.commit()

    result = recompute_total_cost_exposure(case.id, db_session)
    # own 1850.45 + court 1842.00 + opposing 1850.45 = 5542.90 → 554290
    assert result == pytest.approx(554290, abs=1)


@pytest.mark.unit
def test_civil_cost_ruling_each_own(db_session):
    """Cost ruling 'each_own' → each party bears own costs; court split 50/50."""
    case = _make_case(db_session)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    _add_signal(db_session, case.id, proc.id, "streitwert", amount=10_000)
    _add_signal(
        db_session, case.id, proc.id, "cost_ruling", allocation={"each_own": True}
    )
    db_session.commit()

    result = recompute_total_cost_exposure(case.id, db_session)
    # own 1850.45 + court×0.5 921.00 = 2771.45 → 277145
    assert result == pytest.approx(277145, abs=1)


@pytest.mark.unit
def test_civil_cost_ruling_we_lost(db_session):
    """Cost ruling, client is the loser → own + full court + full opposing."""
    case = _make_case(db_session)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    _add_signal(db_session, case.id, proc.id, "streitwert", amount=10_000)
    _add_signal(
        db_session,
        case.id,
        proc.id,
        "cost_ruling",
        allocation={"loser": 1.0, "client_role": "loser"},
    )
    db_session.commit()

    result = recompute_total_cost_exposure(case.id, db_session)
    # 1850.45 + 1842.00 + 1850.45 = 5542.90 → 554290
    assert result == pytest.approx(554290, abs=1)


@pytest.mark.unit
def test_civil_cost_ruling_we_won(db_session):
    """Cost ruling, opposing party is the loser → only own counsel projected."""
    case = _make_case(db_session)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    _add_signal(db_session, case.id, proc.id, "streitwert", amount=10_000)
    _add_signal(
        db_session,
        case.id,
        proc.id,
        "cost_ruling",
        allocation={"loser": 1.0, "client_role": "winner"},
    )
    db_session.commit()

    result = recompute_total_cost_exposure(case.id, db_session)
    # own 1850.45, court×0 = 0, opposing×0 = 0 → 1850.45 → 185045
    assert result == pytest.approx(185045, abs=1)


# ---------------------------------------------------------------------------
# Multi-instance propagation
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_propagated_ruling_to_second_instance(db_session):
    """First-instance loser-pays ruling propagates to Berufung."""
    case = _make_case(db_session)
    proc_ag = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    proc_olg = _make_proceeding(db_session, case.id, ProceedingCourtLevel.OLG)
    _add_signal(db_session, case.id, proc_ag.id, "streitwert", amount=10_000)
    _add_signal(
        db_session, case.id, proc_ag.id, "cost_ruling", allocation={"loser": 1.0}
    )
    _add_signal(db_session, case.id, proc_olg.id, "streitwert", amount=10_000)
    db_session.commit()

    result = recompute_total_cost_exposure(case.id, db_session)
    # AG: own 1850.45 + court 1842.00 + opp 1850.45 = 5542.90
    # OLG (propagated loser_pays):
    #   own gross: net=(1.6+1.2)×614+20=1739.20, gross=1739.20×1.19=2069.648→2069.65
    #   court: 614×4=2456 ×1.0=2456
    #   opp: 2069.65
    #   OLG total = 6595.30
    # Grand total = 5542.90 + 6595.30 = 12138.20 → 1213820
    assert result == pytest.approx(1213820, abs=2)


# ---------------------------------------------------------------------------
# Family law
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_family_default_each_own(db_session):
    """Family case with no ruling → each_own default (§81 FamFG)."""
    case = _make_case(db_session, case_type=CaseType.FAMILY, worst_case=False)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    _add_signal(db_session, case.id, proc.id, "streitwert", amount=3_000)
    db_session.commit()

    result = recompute_total_cost_exposure(case.id, db_session)
    # Family AG: own gross = 684.25; court = 222×2.0=444, ×0.5=222; opp=0
    # Total = 684.25 + 222.00 = 906.25 → 90625
    assert result == pytest.approx(90625, abs=1)


# ---------------------------------------------------------------------------
# LegalCost ledger integration
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_open_ledger_row_added(db_session):
    """Open LegalCost row adds to the rollup (no streitwert proceedings)."""
    case = _make_case(db_session)
    db_session.add(
        LegalCost(
            case_id=case.id,
            category=CostCategory.GERICHTSKOSTEN,
            title="GKG Vorschuss",
            amount_net=500.0,
            amount_gross=500.0,
            status=CostStatus.OFFEN,
        )
    )
    db_session.commit()

    result = recompute_total_cost_exposure(case.id, db_session)
    assert result == 50000  # 500 EUR → 50000 cents


@pytest.mark.unit
def test_paid_ledger_row_not_counted(db_session):
    """Fully-paid LegalCost row does not contribute to exposure."""
    case = _make_case(db_session)
    db_session.add(
        LegalCost(
            case_id=case.id,
            category=CostCategory.GERICHTSKOSTEN,
            title="Court fee",
            amount_net=500.0,
            amount_gross=500.0,
            amount_paid=500.0,
            status=CostStatus.BEZAHLT,
        )
    )
    db_session.commit()

    assert recompute_total_cost_exposure(case.id, db_session) == 0


@pytest.mark.unit
def test_overpaid_ledger_row_reduces_exposure(db_session):
    """Overpaid Vorschuss reduces exposure by the expected refund amount."""
    case = _make_case(db_session)
    db_session.add(
        LegalCost(
            case_id=case.id,
            category=CostCategory.VORSCHUSS,
            title="Vorschuss",
            amount_net=400.0,
            amount_gross=400.0,
            amount_paid=500.0,  # overpaid by 100
            status=CostStatus.BEZAHLT,
        )
    )
    db_session.commit()

    result = recompute_total_cost_exposure(case.id, db_session)
    assert result == -10000  # -100 EUR → -10000 cents (refund expected)


@pytest.mark.unit
def test_erstattet_row_not_counted(db_session):
    """ERSTATTET row contributes 0 — reimbursement already received."""
    case = _make_case(db_session)
    db_session.add(
        LegalCost(
            case_id=case.id,
            category=CostCategory.ANWALTSKOSTEN,
            title="Costs",
            amount_net=1000.0,
            amount_gross=1000.0,
            amount_reimbursed=1000.0,
            status=CostStatus.ERSTATTET,
        )
    )
    db_session.commit()

    assert recompute_total_cost_exposure(case.id, db_session) == 0


@pytest.mark.unit
def test_build_proceeding_exposure_attaches_invoices(db_session):
    """The consolidated UI needs each LegalCost row to be reachable from
    its proceeding-exposure entry, bucketed by category."""

    case = _make_case(db_session, worst_case=False)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    _add_signal(db_session, case.id, proc.id, "streitwert", amount=10_000)
    inv_own = LegalCost(
        case_id=case.id,
        proceeding_id=proc.id,
        category=CostCategory.ANWALTSKOSTEN,
        title="Rechnung Anwalt",
        amount_net=840.34,
        vat_rate=0.19,
        amount_gross=1000.0,
        status=CostStatus.OFFEN,
    )
    inv_vorschuss = LegalCost(
        case_id=case.id,
        proceeding_id=proc.id,
        category=CostCategory.VORSCHUSS,
        title="Gerichtskostenvorschuss",
        amount_net=150.0,
        vat_rate=0.0,
        amount_gross=150.0,
        status=CostStatus.OFFEN,
    )
    db_session.add_all([inv_own, inv_vorschuss])
    db_session.commit()

    rows = build_proceeding_exposure(case.id, db_session)
    assert len(rows) == 1
    row = rows[0]
    assert [c.id for c in row["invoices_own"]] == [inv_own.id]
    assert row["invoices_court"] == []
    assert row["invoices_opposing"] == []
    assert [c.id for c in row["invoices_other"]] == [inv_vorschuss.id]
    # Theoretical kept for the strikethrough comparison even though invoice exists.
    assert row["own_theoretical"] > 0
    assert row["own_lawyer_source"] == "invoice"


@pytest.mark.unit
def test_proceeding_without_streitwert_still_surfaces_when_it_has_costs(db_session):
    """A proceeding with no Streitwert signal but with a booked cost should
    still appear in the exposure list so the UI can show / manage it."""

    case = _make_case(db_session, worst_case=False)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    db_session.add(
        LegalCost(
            case_id=case.id,
            proceeding_id=proc.id,
            category=CostCategory.VORSCHUSS,
            title="Vorschuss",
            amount_net=300.0,
            vat_rate=0.0,
            amount_gross=300.0,
            status=CostStatus.OFFEN,
        )
    )
    db_session.commit()

    rows = build_proceeding_exposure(case.id, db_session)
    assert len(rows) == 1
    assert rows[0]["streitwert"] is None
    assert rows[0]["allocation_source"] == "no_projection"
    assert len(rows[0]["invoices_other"]) == 1


@pytest.mark.unit
def test_build_case_level_costs(db_session):
    """Case-level (proceeding_id IS NULL) costs are returned by the helper."""
    from app.services.case_service import build_case_level_costs

    case = _make_case(db_session)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    db_session.add_all(
        [
            LegalCost(
                case_id=case.id,
                proceeding_id=None,
                category=CostCategory.AUSLAGEN,
                title="Kopien",
                amount_net=20.0,
                vat_rate=0.0,
                amount_gross=20.0,
                status=CostStatus.OFFEN,
            ),
            LegalCost(
                case_id=case.id,
                proceeding_id=proc.id,
                category=CostCategory.ANWALTSKOSTEN,
                title="bound to proc",
                amount_net=100.0,
                vat_rate=0.19,
                amount_gross=119.0,
                status=CostStatus.OFFEN,
            ),
        ]
    )
    db_session.commit()

    rows = build_case_level_costs(case.id, db_session)
    assert len(rows) == 1
    assert rows[0].title == "Kopien"
    assert rows[0].proceeding_id is None


@pytest.mark.unit
def test_invoice_supersedes_rvg_projection(db_session):
    """A real ANWALTSKOSTEN invoice on a proceeding replaces the theoretical
    RVG line — no double-count between projection and ledger."""
    case = _make_case(db_session, worst_case=False)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    _add_signal(db_session, case.id, proc.id, "streitwert", amount=10_000)
    _add_signal(
        db_session,
        case.id,
        proc.id,
        "cost_ruling",
        allocation={"each_own": True},  # court 0.5, no opposing
    )
    # Real invoice for AG own counsel, gross €2000
    db_session.add(
        LegalCost(
            case_id=case.id,
            proceeding_id=proc.id,
            category=CostCategory.ANWALTSKOSTEN,
            title="Rechnung Anwalt AG",
            amount_net=1680.67,
            vat_rate=0.19,
            amount_gross=2000.0,
            status=CostStatus.OFFEN,
        )
    )
    db_session.commit()

    result = recompute_total_cost_exposure(case.id, db_session)
    # Invoice €2000 (replaces theoretical 1850.45) + court 921.00 = 2921.00
    # → 292100 cents. Crucially NOT 1850.45 + 921 + 2000 = 4771.45 (the bug).
    assert result == pytest.approx(292100, abs=1)


@pytest.mark.unit
def test_shared_ruling_charges_own_share_of_opposing_lawyer(db_session):
    case = _make_case(db_session)
    proc = _make_proceeding(db_session, case.id)
    _add_signal(db_session, case.id, proc.id, "streitwert", amount=10_000)
    _add_signal(
        db_session,
        case.id,
        proc.id,
        "cost_ruling",
        allocation={"own": 0.2, "opposing": 0.8, "client_role": "shared"},
    )

    (row,) = build_proceeding_exposure(case.id, db_session)

    fee = lawyer_fees(10_000, ProceedingCourtLevel.AG)["gross"]
    assert row["opposing_gross"] == pytest.approx(0.2 * fee)
    assert row["opposing_source"] == "rvg"


@pytest.mark.unit
def test_split_ruling_recompute_runs_once(db_session):
    split = _make_case(db_session, "C-SPLIT")
    lost = _make_case(db_session, "C-LOST")
    for case, allocation in (
        (split, {"own": 0.2, "opposing": 0.8, "client_role": "shared"}),
        (lost, {"loser": 1.0, "client_role": "loser"}),
    ):
        proc = _make_proceeding(db_session, case.id)
        _add_signal(db_session, case.id, proc.id, "streitwert", amount=10_000)
        _add_signal(db_session, case.id, proc.id, "cost_ruling", allocation=allocation)
        case.total_cost_exposure = 1
    db_session.commit()

    assert recompute_split_ruling_exposures(db_session) == 1
    stored = split.total_cost_exposure
    # Own lawyer 1850.45 + 20 % of the opponent's 1850.45 + 20 % of court 1842.00
    assert stored == pytest.approx(258894, abs=1)
    assert lost.total_cost_exposure == 1
    assert stored == recompute_total_cost_exposure(split.id, db_session)

    split.total_cost_exposure = 1
    db_session.commit()
    assert recompute_split_ruling_exposures(db_session) == 0
    assert split.total_cost_exposure == 1
