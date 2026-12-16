"""Tests for the RVG/GKG fee calculator.

Expected table values follow § 13 RVG and § 34 GKG as amended by BGBl. 2025 I
Nr. 109. All EUR amounts.
"""

import pytest

from app.models.enums import CaseType, ProceedingCourtLevel
from app.services.fees.calculator import (
    allocation_from_ruling,
    court_fees,
    default_allocation,
    lawyer_fees,
)
from app.services.fees.gkg_table import (
    FamilyMatter,
    family_matter,
    lookup_court_base_fee,
)
from app.services.fees.rvg_table import lookup_base_fee

# ---------------------------------------------------------------------------
# Fee table lookups
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "streitwert,expected_base",
    [
        (1, 51.50),
        (500, 51.50),
        (500.01, 93.00),  # one step started
        (2_000, 176.00),
        (2_001, 235.50),
        (10_000, 652.00),
        (10_001, 707.00),
        (19_000, 817.00),
        (25_000, 927.00),
        (25_001, 1_013.00),
        (50_000, 1_357.00),
        (50_001, 1_456.50),
        (200_000, 2_352.00),
        (200_001, 2_492.00),
        (500_000, 3_752.00),
        (500_001, 3_927.00),
        (550_000, 3_927.00),
        (550_001, 4_102.00),
    ],
)
def test_rvg_table_lookup(streitwert, expected_base):
    assert lookup_base_fee(streitwert) == expected_base


@pytest.mark.unit
@pytest.mark.parametrize(
    "streitwert,expected_base",
    [
        (1, 40.00),
        (500, 40.00),
        (500.01, 61.00),
        (2_000, 103.00),
        (2_001, 125.50),
        (10_000, 283.00),
        (10_001, 313.50),
        (19_000, 374.50),
        (25_000, 435.50),
        (25_001, 476.00),
        (50_000, 638.00),
        (50_001, 778.00),
        (200_000, 2_038.00),
        (200_001, 2_248.00),
        (500_000, 4_138.00),
        (500_001, 4_348.00),
        (550_000, 4_348.00),
        (550_001, 4_558.00),
    ],
)
def test_court_table_lookup(streitwert, expected_base):
    assert lookup_court_base_fee(streitwert) == expected_base


@pytest.mark.unit
@pytest.mark.parametrize("lookup", [lookup_base_fee, lookup_court_base_fee])
@pytest.mark.parametrize("streitwert", [0, -1])
def test_fee_tables_reject_non_positive(lookup, streitwert):
    with pytest.raises(ValueError):
        lookup(streitwert)


# ---------------------------------------------------------------------------
# Lawyer fees
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_lawyer_fees_ag_3000():
    # Streitwert €3 000, AG first instance
    # base = 235.50; 1.3×235.50 = 306.15; 1.2×235.50 = 282.60; auslagen = 20.00
    # net = 608.75; gross = 608.75 × 1.19 = 724.41
    result = lawyer_fees(3_000, ProceedingCourtLevel.AG)
    assert result["net"] == pytest.approx(608.75, abs=0.01)
    assert result["gross"] == pytest.approx(724.41, abs=0.01)


@pytest.mark.unit
def test_lawyer_fees_ag_10000():
    # base = 652.00; 1.3×652 = 847.60; 1.2×652 = 782.40; net = 1650.00
    # gross = 1650.00 × 1.19 = 1963.50
    result = lawyer_fees(10_000, ProceedingCourtLevel.AG)
    assert result["net"] == pytest.approx(1_650.00, abs=0.01)
    assert result["gross"] == pytest.approx(1_963.50, abs=0.01)


@pytest.mark.unit
def test_lawyer_fees_olg_10000():
    # OLG: 1.6×652 = 1043.20; 1.2×652 = 782.40; net = 1845.60
    # gross = 1845.60 × 1.19 = 2196.26 (rounded)
    result = lawyer_fees(10_000, ProceedingCourtLevel.OLG)
    assert result["net"] == pytest.approx(1_845.60, abs=0.01)
    assert result["gross"] == pytest.approx(2_196.26, abs=0.01)


@pytest.mark.unit
def test_lawyer_fees_breakdown_keys():
    result = lawyer_fees(10_000, ProceedingCourtLevel.AG)
    bd = result["breakdown"]
    assert bd["base_fee"] == 652.00
    assert bd["verfahren_factor"] == 1.3
    assert bd["termin_factor"] == 1.2
    assert bd["auslagen"] == 20.0


# ---------------------------------------------------------------------------
# Court fees
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "court_level,expected",
    [
        (ProceedingCourtLevel.AG, 849.00),  # 283 × 3.0
        (ProceedingCourtLevel.LG, 849.00),
        (ProceedingCourtLevel.OLG, 1_132.00),  # × 4.0
        (ProceedingCourtLevel.BGH, 1_415.00),  # × 5.0
    ],
)
def test_court_fees_civil(court_level, expected):
    assert court_fees(10_000, court_level) == expected


@pytest.mark.unit
def test_court_fees_civil_ignores_subject_matter():
    assert court_fees(10_000, ProceedingCourtLevel.AG, False, "Umgang") == 849.00


@pytest.mark.unit
@pytest.mark.parametrize(
    "subject_matter,first,appeal",
    [
        ("Ehescheidung", 2.0, 3.0),
        ("Ehesache", 2.0, 3.0),
        ("Kindesunterhalt", 3.0, 4.0),
        ("Güterrecht", 3.0, 4.0),
        ("Zugewinnausgleich", 3.0, 4.0),
        ("§ 1671 BGB — Elterliche Sorge", 0.5, 1.0),
        ("Umgangsrecht", 0.5, 1.0),
        ("Kindschaftssache", 0.5, 1.0),
        ("Gewaltschutz", 2.0, 3.0),
        (None, 2.0, 3.0),
    ],
)
def test_court_fees_family_factor_follows_matter(subject_matter, first, appeal):
    base = 283.00  # court table at 10 000
    for level, factor in (
        (ProceedingCourtLevel.AG, first),
        (ProceedingCourtLevel.OLG, appeal),
        (ProceedingCourtLevel.BGH, 3.0),
    ):
        fee = court_fees(10_000, level, True, subject_matter)
        assert fee == pytest.approx(base * factor), level


@pytest.mark.unit
@pytest.mark.parametrize(
    "subject_matter,matter",
    [
        ("Scheidung", FamilyMatter.DIVORCE),
        ("UNTERHALT", FamilyMatter.DISPUTE),
        ("güterrechtliche Ansprüche", FamilyMatter.DISPUTE),
        ("Sorgerechtsregelung", FamilyMatter.CHILD),
        ("Kostenentscheidung", FamilyMatter.OTHER),
        ("Vorsorgevollmacht", FamilyMatter.OTHER),
        ("Versorgungsausgleich", FamilyMatter.OTHER),
        ("", FamilyMatter.OTHER),
    ],
)
def test_family_matter(subject_matter, matter):
    assert family_matter(subject_matter) is matter


# ---------------------------------------------------------------------------
# Allocation helpers
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_allocation_from_ruling_loser_legacy_defaults_to_we_lost():
    # Legacy data without client_role falls back to worst-case (we lost).
    alloc = allocation_from_ruling({"loser": 1.0})
    assert alloc["own_court_share"] == 1.0
    assert alloc["own_opposing_share"] == 1.0
    assert alloc["source"] == "ruling_we_lost"


@pytest.mark.unit
def test_allocation_from_ruling_we_won():
    alloc = allocation_from_ruling({"loser": 1.0, "client_role": "winner"})
    assert alloc["own_court_share"] == 0.0
    assert alloc["own_opposing_share"] == 0.0
    assert alloc["source"] == "ruling_we_won"


@pytest.mark.unit
def test_allocation_from_ruling_we_lost():
    alloc = allocation_from_ruling({"loser": 1.0, "client_role": "loser"})
    assert alloc["own_court_share"] == 1.0
    assert alloc["own_opposing_share"] == 1.0
    assert alloc["source"] == "ruling_we_lost"


@pytest.mark.unit
def test_allocation_from_ruling_each_own():
    alloc = allocation_from_ruling({"each_own": True})
    assert alloc["own_court_share"] == 0.5
    assert alloc["own_opposing_share"] == 0.0
    assert alloc["source"] == "ruling_each_own"


@pytest.mark.unit
def test_allocation_from_ruling_shared():
    alloc = allocation_from_ruling(
        {"own": 0.75, "opposing": 0.25, "client_role": "shared"}
    )
    assert alloc["own_court_share"] == pytest.approx(0.75)
    assert alloc["own_opposing_share"] == pytest.approx(0.75)
    assert alloc["source"] == "ruling_shared"


@pytest.mark.unit
def test_allocation_from_ruling_split_legacy():
    alloc = allocation_from_ruling({"own": 0.75, "opposing": 0.25})
    assert alloc["own_court_share"] == pytest.approx(0.75)
    assert alloc["own_opposing_share"] == pytest.approx(0.75)
    assert alloc["source"] == "ruling_split"


@pytest.mark.unit
def test_allocation_from_ruling_split_only_opposing():
    alloc = allocation_from_ruling({"opposing": 0.8})
    assert alloc["own_court_share"] == pytest.approx(0.2)
    assert alloc["own_opposing_share"] == pytest.approx(0.2)


@pytest.mark.unit
def test_allocation_from_ruling_role_without_fractions():
    alloc = allocation_from_ruling({"client_role": "winner"})
    assert alloc["own_court_share"] == 0.5
    assert alloc["own_opposing_share"] == 0.0


@pytest.mark.unit
def test_default_allocation_family():
    alloc = default_allocation(CaseType.FAMILY, ProceedingCourtLevel.AG)
    assert alloc["own_court_share"] == 0.5
    assert alloc["own_opposing_share"] == 0.0
    assert alloc["source"] == "family_default"


@pytest.mark.unit
def test_default_allocation_civil():
    alloc = default_allocation(CaseType.CIVIL, ProceedingCourtLevel.AG)
    assert alloc["own_court_share"] == 0.5
    assert alloc["own_opposing_share"] == 0.0
    assert alloc["source"] == "placeholder"
