"""Court fee table and Kostenverzeichnis factors (GKG / FamGKG).

Court fees have their own table, much lower than the lawyers' one. Only the
current statutory values are held; the older tables that still govern
proceedings begun before June 2025 are not modelled.

Civil proceedings (GKG):
  KV 1210: first instance (AG / LG): factor 3.0
  KV 1220: Berufung (OLG):           factor 4.0
  KV 1230: Revision (BGH):           factor 5.0

Family proceedings (KV FamGKG), first instance / appeal (OLG):
  1110, 1120  divorce                                  2.0 / 3.0
  1220, 1222  maintenance, matrimonial property and
              other family disputes                    3.0 / 4.0
  1310, 1314  custody, contact and other child matters 0.5 / 1.0
  1320, 1322  other family matters                     2.0 / 3.0
Family matters before the BGH use 3.0 whatever the matter.
"""

import re
from enum import Enum

from app.models.enums import ProceedingCourtLevel

from .step_table import stepped_fee

_FIRST_FEE = 40.00  # value up to 500 EUR
# (value up to, per started step, add)
_BANDS = (
    (2_000, 500, 21.00),
    (10_000, 1_000, 22.50),
    (25_000, 3_000, 30.50),
    (50_000, 5_000, 40.50),
    (200_000, 15_000, 140.00),
    (500_000, 30_000, 210.00),
    (None, 50_000, 210.00),
)


def lookup_court_base_fee(streitwert: float) -> float:
    """Return the court's 1.0 Gebühr for a Streitwert or Verfahrenswert (EUR).

    Source: § 34 GKG and § 28 FamGKG (identical), as amended by BGBl. 2025 I
    Nr. 109. Older tables (proceedings from before June 2025) are not modelled.
    Raises ValueError for non-positive values.
    """
    return stepped_fee(streitwert, _FIRST_FEE, _BANDS)


class FamilyMatter(Enum):
    DISPUTE = "dispute"
    CHILD = "child"
    DIVORCE = "divorce"
    OTHER = "other"


# Checked in this order: the first match wins.
_MATTER_KEYWORDS: tuple[tuple[FamilyMatter, re.Pattern[str]], ...] = (
    (FamilyMatter.DISPUTE, re.compile(r"unterhalt|güterrecht|zugewinn")),
    # "Vorsorge" and "Fürsorge" are not custody.
    (FamilyMatter.CHILD, re.compile(r"(?<!vor)(?<!für)sorge|umgang|kindschaft")),
    # "Entscheidung", "Unterscheidung" and the like are not divorce.
    (
        FamilyMatter.DIVORCE,
        re.compile(r"(?<!ent)(?<!unter)(?<!aus)(?<!be)scheidung|ehesache"),
    ),
)


def family_matter(subject_matter: str | None) -> FamilyMatter:
    """Classify a proceeding's subject matter by its German keywords."""
    text = (subject_matter or "").casefold()
    for matter, pattern in _MATTER_KEYWORDS:
        if pattern.search(text):
            return matter
    return FamilyMatter.OTHER


_CIVIL_MULTIPLIERS: dict[ProceedingCourtLevel, float] = {
    ProceedingCourtLevel.AG: 3.0,
    ProceedingCourtLevel.LG: 3.0,  # LG first instance also KV 1210
    ProceedingCourtLevel.OLG: 4.0,
    ProceedingCourtLevel.BGH: 5.0,
    ProceedingCourtLevel.OTHER: 3.0,
}

# matter → (first instance, appeal)
_FAMILY_MULTIPLIERS: dict[FamilyMatter, tuple[float, float]] = {
    FamilyMatter.DIVORCE: (2.0, 3.0),
    FamilyMatter.DISPUTE: (3.0, 4.0),
    FamilyMatter.CHILD: (0.5, 1.0),
    FamilyMatter.OTHER: (2.0, 3.0),
}
_FAMILY_BGH_MULTIPLIER = 3.0


def gkg_multiplier(
    court_level: ProceedingCourtLevel,
    family_law: bool,
    subject_matter: str | None = None,
) -> float:
    """Return the GKG/FamGKG factor. ``subject_matter`` only counts in family law."""
    if not family_law:
        return _CIVIL_MULTIPLIERS.get(court_level, 3.0)
    if court_level == ProceedingCourtLevel.BGH:
        return _FAMILY_BGH_MULTIPLIER
    first, appeal = _FAMILY_MULTIPLIERS[family_matter(subject_matter)]
    return appeal if court_level == ProceedingCourtLevel.OLG else first
