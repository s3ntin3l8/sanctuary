"""Tests for Case.total_cost_exposure rollup (RVG/GKG calculator-based)."""

from datetime import datetime

import pytest

from app.models.database import (
    AppSettings,
    Case,
    CostSignal,
    Document,
    LegalCost,
    Proceeding,
)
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
    recompute_unprojected_cost_exposures,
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
    """No streitwert signal and no booked costs: nothing to add to the rollup."""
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
    # own lawyer gross  1963.50
    # court (×1.0)      849.00
    # opposing (×1.0)  1963.50
    # total EUR = 4776.00 → 477600 cents
    pass


@pytest.mark.unit
def test_civil_worst_case_no_ruling(db_session):
    case = _make_case(db_session, worst_case=True)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    _add_signal(db_session, case.id, proc.id, "streitwert", amount=10_000)
    db_session.commit()

    result = recompute_total_cost_exposure(case.id, db_session)
    # own 1963.50 + court 849.00 + opposing 1963.50 = 4776.00 → 477600
    assert result == pytest.approx(477600, abs=1)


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
    # own 1963.50 + court×0.5 424.50 = 2388.00 → 238800
    assert result == pytest.approx(238800, abs=1)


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
    # 1963.50 + 849.00 + 1963.50 = 4776.00 → 477600
    assert result == pytest.approx(477600, abs=1)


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
    # own 1963.50, court×0 = 0, opposing×0 = 0 → 1963.50 → 196350
    assert result == pytest.approx(196350, abs=1)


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
    # AG: own 1963.50 + court 849.00 + opp 1963.50 = 4776.00
    # OLG (propagated loser_pays):
    #   own gross: net=(1.6+1.2)×652+20=1845.60, gross=1845.60×1.19=2196.264→2196.26
    #   court: 283×4=1132 ×1.0=1132
    #   opp: 2196.26
    #   OLG total = 5524.52
    # Grand total = 4776.00 + 5524.52 = 10300.52 → 1030052
    assert result == pytest.approx(1030052, abs=2)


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
    # Family AG: own gross = 724.41; court = 125.50×2.0=251, ×0.5=125.50; opp=0
    # Total = 724.41 + 125.50 = 849.91 → 84991
    assert result == pytest.approx(84991, abs=1)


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
def test_costs_of_proceeding_without_streitwert_counted_once(db_session):
    """No projection represents these rows, so the ledger sum has to."""
    case = _make_case(db_session, worst_case=False)
    projected = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    _add_signal(db_session, case.id, projected.id, "streitwert", amount=10_000)
    unprojected = _make_proceeding(db_session, case.id, ProceedingCourtLevel.OLG)
    booked = [
        (CostCategory.ANWALTSKOSTEN, 1000.0, None),
        (CostCategory.VORSCHUSS, 150.0, None),
        (CostCategory.AUSLAGEN, 70.0, datetime(2026, 1, 1)),  # dismissed
    ]
    db_session.add_all(
        LegalCost(
            case_id=case.id,
            proceeding_id=unprojected.id,
            category=category,
            title=category.value,
            amount_net=gross,
            vat_rate=0.0,
            amount_gross=gross,
            status=CostStatus.OFFEN,
            dismissed_at=dismissed_at,
        )
        for category, gross, dismissed_at in booked
    )
    db_session.commit()

    (projection,) = [
        r["subtotal"]
        for r in build_proceeding_exposure(case.id, db_session)
        if r["proceeding"].id == projected.id
    ]
    assert projection > 0

    result = recompute_total_cost_exposure(case.id, db_session)

    assert result == int(round((projection + 1150.0) * 100))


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
    # Invoice €2000 (replaces theoretical 1963.50) + court 424.50 = 2424.50
    # → 242450 cents. Crucially NOT 1963.50 + 424.50 + 2000 = 4388.00 (the bug).
    assert result == pytest.approx(242450, abs=1)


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
    # Own lawyer 1963.50 + 20 % of the opponent's 1963.50 + 20 % of court 849.00
    assert stored == pytest.approx(252600, abs=1)
    assert lost.total_cost_exposure == 1
    assert stored == recompute_total_cost_exposure(split.id, db_session)

    split.total_cost_exposure = 1
    db_session.commit()
    assert recompute_split_ruling_exposures(db_session) == 0
    assert split.total_cost_exposure == 1


@pytest.mark.unit
def test_family_exposure_uses_the_proceedings_matter(db_session):
    from app.services.case_service import build_proceeding_exposure

    case = _make_case(db_session, case_type=CaseType.FAMILY)
    proc = _make_proceeding(db_session, case.id, ProceedingCourtLevel.AG)
    proc.subject_matter = "Kindesunterhalt"
    _add_signal(db_session, case.id, proc.id, "streitwert", amount=19_000)
    db_session.commit()

    (row,) = build_proceeding_exposure(case.id, db_session)
    assert row["court_fee"] == pytest.approx(374.50 * 3.0)
    assert row["court_theoretical"] == pytest.approx(374.50 * 3.0 * 0.5)


@pytest.mark.unit
def test_stale_fee_totals_are_recomputed_once(db_session):
    from app.services.case_service import (
        FEE_TOTALS_STALE_KEY,
        recompute_stale_fee_totals,
    )

    open_case = _make_case(db_session, "OPEN-1")
    closed_case = _make_case(db_session, "CLOSED-1")
    closed_case.status = CaseStatus.CLOSED
    for case in (open_case, closed_case):
        case.total_cost_exposure = 12345
    db_session.query(AppSettings).delete()
    first = AppSettings(settings_json={})
    db_session.add(first)
    db_session.flush()
    db_session.add(AppSettings(settings_json={}))
    db_session.flush()
    # Updating the lowest-id row moves it behind the second one on disk.
    first.settings_json = {FEE_TOTALS_STALE_KEY: True, "x": 1}
    db_session.commit()

    assert recompute_stale_fee_totals(db_session) == 1
    db_session.expire_all()
    assert db_session.get(Case, "OPEN-1").total_cost_exposure == 0
    assert db_session.get(Case, "CLOSED-1").total_cost_exposure == 12345
    assert db_session.get(AppSettings, first.id).settings_json == {"x": 1}

    db_session.get(Case, "OPEN-1").total_cost_exposure = 999
    db_session.commit()
    assert recompute_stale_fee_totals(db_session) == 0
    assert db_session.get(Case, "OPEN-1").total_cost_exposure == 999


@pytest.mark.unit
def test_unprojected_cost_recompute_runs_once(db_session):
    affected = _make_case(db_session, "C-NOSW")
    projected = _make_case(db_session, "C-SW")
    for case, has_streitwert in ((affected, False), (projected, True)):
        proc = _make_proceeding(db_session, case.id)
        if has_streitwert:
            _add_signal(db_session, case.id, proc.id, "streitwert", amount=10_000)
        db_session.add(
            LegalCost(
                case_id=case.id,
                proceeding_id=proc.id,
                category=CostCategory.ANWALTSKOSTEN,
                title="Rechnung",
                amount_net=1000.0,
                vat_rate=0.0,
                amount_gross=1000.0,
                status=CostStatus.OFFEN,
            )
        )
        case.total_cost_exposure = 1
    db_session.commit()

    assert recompute_unprojected_cost_exposures(db_session) == 1
    assert affected.total_cost_exposure == 100_000
    assert projected.total_cost_exposure == 1

    affected.total_cost_exposure = 1
    db_session.commit()
    assert recompute_unprojected_cost_exposures(db_session) == 0
    assert affected.total_cost_exposure == 1
