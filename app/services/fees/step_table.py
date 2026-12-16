"""The step rule shared by the statutory fee tables: a first fee up to 500 EUR,
then a fixed addition for every started step of each value band."""

import math

_FIRST_BRACKET = 500

# (value up to (None = no limit), per started step, add)
Bands = tuple[tuple[int | None, int, float], ...]


def stepped_fee(value: float, first_fee: float, bands: Bands) -> float:
    """Return the fee for ``value`` (EUR). Raises ValueError if not positive."""
    if value <= 0:
        raise ValueError(f"Streitwert must be positive, got {value}")
    fee = first_fee
    lower = _FIRST_BRACKET
    for upper, step, add in bands:
        if value <= lower:
            break
        top = value if upper is None else min(value, upper)
        fee += math.ceil((top - lower) / step) * add
        if upper is None:
            break
        lower = upper
    return round(fee, 2)
