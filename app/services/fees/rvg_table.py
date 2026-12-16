"""Lawyer fee table (RVG).

Holds the current statutory values only. The older tables that still govern
mandates given before June 2025 are not modelled; the estimate uses the current
ones for every case.
"""

from .step_table import stepped_fee

_FIRST_FEE = 51.50  # value up to 500 EUR
# (value up to, per started step, add)
_BANDS = (
    (2_000, 500, 41.50),
    (10_000, 1_000, 59.50),
    (25_000, 3_000, 55.00),
    (50_000, 5_000, 86.00),
    (200_000, 15_000, 99.50),
    (500_000, 30_000, 140.00),
    (None, 50_000, 175.00),
)


def lookup_base_fee(streitwert: float) -> float:
    """Return the lawyer's 1.0 Gebühr for a Streitwert (EUR).

    Source: § 13 Abs. 1 RVG as amended by BGBl. 2025 I Nr. 109. Older tables
    (mandates from before June 2025) are not modelled.
    Raises ValueError for non-positive values.
    """
    return stepped_fee(streitwert, _FIRST_FEE, _BANDS)
