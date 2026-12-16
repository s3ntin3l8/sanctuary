"""RVG / GKG fee calculator — pure functions, no I/O.

All monetary values are in EUR. The caller is responsible for converting
to cents (×100) when storing in the database.

Lawyer fees (RVG):
  own_lawyer always 100% regardless of allocation.
  Factor schedule per instance (VV RVG):
    AG/LG  — Verfahren 1.3 (Nr. 3100) + Termin 1.2 (Nr. 3104)
    OLG    — Verfahren 1.6 (Nr. 3200) + Termin 1.2 (Nr. 3202)
    BGH    — Verfahren 2.3 (Nr. 3206) + Termin 2.3 (Nr. 3210)
  Plus €20 Auslagenpauschale (VV RVG Nr. 7002) and 19% VAT.

Court fees (GKG/FamGKG):
  base_fee from the court table × multiplier (no VAT on court fees).

Both tables are the current ones; the older tables for mandates and proceedings
from before June 2025 are not modelled.

Allocation dict keys:
  own_court_share    — fraction of court fees we pay (0.0–1.0)
  own_opposing_share — fraction of opposing lawyer fees we pay (0.0–1.0)
  source             — display label for UI

A ruling that splits the costs applies the user's share to both fractions:
{"own": 0.2, "opposing": 0.8} means we pay 20 % of the court fees and 20 % of
the opponent's lawyer (not the 80 % the opponent bears).
"""

from __future__ import annotations

from app.models.enums import CaseType, ProceedingCourtLevel

from .gkg_table import gkg_multiplier, lookup_court_base_fee
from .rvg_table import lookup_base_fee

# (court_level) → (Verfahrensgebühr factor, Terminsgebühr factor)
_RVG_FACTORS: dict[ProceedingCourtLevel, tuple[float, float]] = {
    ProceedingCourtLevel.AG: (1.3, 1.2),
    ProceedingCourtLevel.LG: (1.3, 1.2),
    ProceedingCourtLevel.OLG: (1.6, 1.2),
    ProceedingCourtLevel.BGH: (2.3, 2.3),
    ProceedingCourtLevel.OTHER: (1.3, 1.2),
}

_AUSLAGENPAUSCHALE = 20.0  # VV RVG Nr. 7002
_VAT_RATE = 0.19


def lawyer_fees(
    streitwert: float,
    court_level: ProceedingCourtLevel,
    family_law: bool = False,
) -> dict:
    """Compute own-lawyer fees for a given Streitwert and court level.

    Returns:
        net:       EUR net (before VAT)
        gross:     EUR gross (incl. 19% VAT)
        breakdown: itemised components
    """
    base = lookup_base_fee(streitwert)
    verfahren_f, termin_f = _RVG_FACTORS.get(court_level, (1.3, 1.2))
    verfahren = round(base * verfahren_f, 2)
    termin = round(base * termin_f, 2)
    net = round(verfahren + termin + _AUSLAGENPAUSCHALE, 2)
    vat = round(net * _VAT_RATE, 2)
    gross = round(net + vat, 2)
    return {
        "net": net,
        "gross": gross,
        "breakdown": {
            "base_fee": base,
            "verfahren": verfahren,
            "verfahren_factor": verfahren_f,
            "termin": termin,
            "termin_factor": termin_f,
            "auslagen": _AUSLAGENPAUSCHALE,
            "vat": vat,
        },
    }


def court_fees(
    streitwert: float,
    court_level: ProceedingCourtLevel,
    family_law: bool = False,
    subject_matter: str | None = None,
) -> float:
    """Compute court fees (GKG / FamGKG) for a Streitwert. Returns EUR (no VAT).

    ``subject_matter`` picks the FamGKG factor of a family case.
    """
    base = lookup_court_base_fee(streitwert)
    multiplier = gkg_multiplier(court_level, family_law, subject_matter)
    return round(base * multiplier, 2)


def default_allocation(case_type: CaseType, court_level: ProceedingCourtLevel) -> dict:
    """Return the default cost-allocation dict for a case type and court level.

    Used when no Kostenentscheidung signal has been extracted and no
    assume_worst_case flag is set.

    Family cases: §81 FamFG → each party bears its own costs as the default.
    Civil cases: placeholder 50/50 court share, no opposing share assumed.
    """
    if case_type == CaseType.FAMILY:
        return {
            "own_court_share": 0.5,
            "own_opposing_share": 0.0,
            "source": "family_default",
        }
    return {
        "own_court_share": 0.5,
        "own_opposing_share": 0.0,
        "source": "placeholder",
    }


def allocation_from_ruling(ruling: dict) -> dict:
    """Convert a cost_ruling signal's ``allocation`` dict to the canonical form.

    Ruling shapes (from AI extraction, written from the client's perspective):
      {"loser": 1.0, "client_role": "winner"}  — opposing party bears the costs
      {"loser": 1.0, "client_role": "loser"}   — we bear the costs
      {"each_own": true}                        — each party bears own costs
      {"own": 0.5, "opposing": 0.5, "client_role": "shared"} — explicit split

    In an explicit split ``own`` and ``opposing`` are the fractions of the costs
    each side bears, so ``own`` sets both returned shares (``1 - opposing`` when
    only ``opposing`` is given). Example: ``{"own": 0.2, "opposing": 0.8}``
    gives ``own_court_share`` 0.2 and ``own_opposing_share`` 0.2.

    Backwards compatibility: a bare ``{"loser": 1.0}`` with no ``client_role``
    is treated as ``"loser"`` (worst-case) so legacy data keeps working until
    the user re-classifies it.
    """
    if not ruling:
        return {"own_court_share": 0.5, "own_opposing_share": 0.0, "source": "unknown"}

    if ruling.get("each_own"):
        return {
            "own_court_share": 0.5,
            "own_opposing_share": 0.0,
            "source": "ruling_each_own",
        }

    role = ruling.get("client_role")

    if "loser" in ruling:
        if role == "winner":
            return {
                "own_court_share": 0.0,
                "own_opposing_share": 0.0,
                "source": "ruling_we_won",
            }
        return {
            "own_court_share": 1.0,
            "own_opposing_share": 1.0,
            "source": "ruling_we_lost",
        }

    source = "ruling_shared" if role == "shared" else "ruling_split"
    if "own" in ruling:
        share = float(ruling["own"])
    elif "opposing" in ruling:
        share = 1.0 - float(ruling["opposing"])
    else:
        # No fractions at all (e.g. a role set on an empty ruling): not a split.
        return {"own_court_share": 0.5, "own_opposing_share": 0.0, "source": source}
    return {"own_court_share": share, "own_opposing_share": share, "source": source}
