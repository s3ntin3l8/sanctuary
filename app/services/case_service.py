import logging
import re
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.constants import CASE_STATUS_META
from app.core.timezone import now_utc
from app.models.database import (
    ActionItem,
    AppSettings,
    Case,
    CostSignal,
    Document,
    LegalCost,
    Proceeding,
)
from app.models.enums import (
    ActionItemStatus,
    ActionItemType,
    AdvanceFor,
    AuditEventType,
    CaseStatus,
    CaseType,
    CostCategory,
    CostSignalType,
    CostStatus,
    Jurisdiction,
    ProceedingCourtLevel,
    ProceedingStatus,
    SignificanceTier,
)
from app.repositories.action_item import ActionItemRepository
from app.repositories.case import CaseRepository
from app.repositories.document import DocumentRepository
from app.repositories.entity import EntityRepository
from app.repositories.legal_cost import LegalCostRepository
from app.services import audit_service
from app.services.ai_config import rename_verifier_case
from app.services.fees.calculator import (
    allocation_from_ruling,
    court_fees,
    default_allocation,
    lawyer_fees,
)
from app.services.ingestion.extractors import strip_reply_prefix
from app.services.ingestion.service import apply_review_reasons
from app.services.normalization import looks_like_law_firm

logger = logging.getLogger(__name__)

_TRIAGE = "_TRIAGE"
_SPLIT_RECOMPUTED_KEY = "split_ruling_exposure_recomputed"
UNPROJECTED_RECOMPUTED_KEY = "unprojected_cost_exposure_recomputed"


_OWN_ROLES = ("own", "klaegerin")
_OPPOSING_ROLES = ("opposing", "beklagter")


def _pick_party(parties: list[dict[str, Any]], roles: tuple[str, ...]) -> str:
    """The name of the entry with one of `roles` and the most documents.

    Entries that are not law firms come first; a missing `document_count`
    counts as 0 and a tie keeps list order. "Unknown" when nothing matches.
    """
    matching = [
        p
        for p in parties
        if isinstance(p, dict)
        and (p.get("role") or p.get("key")) in roles
        and str(p.get("name") or "").strip()
    ]
    for pool in (
        [p for p in matching if not looks_like_law_firm(p["name"])],
        matching,
    ):
        if pool:
            # max() returns the first of equal maxima, which keeps list order.
            best = max(pool, key=lambda p: p.get("document_count") or 0)
            return str(best["name"])
    return "Unknown"


def _pick_opposing_name(
    user_set: list[str] | None, parties: list[dict[str, Any]]
) -> str:
    """The opposing party a card names: the user's entry, else the computed one."""
    entries = [str(n).strip() for n in (user_set or []) if n and str(n).strip()]
    if entries:
        return next((n for n in entries if not looks_like_law_firm(n)), entries[0])
    return _pick_party(parties, _OPPOSING_ROLES)


def get_case_opposing_parties(case_id: str, db: Session) -> list[str]:
    """Return the per-case opposing party list, or [] for _TRIAGE / missing case.

    User-set `case.opposing_parties` is authoritative. When unset (no user
    confirmation yet), fall back to `case.parties` entries whose AI-computed
    role is `opposing` — that gives the AI a hint without persisting a
    self-confirming wrong default.
    """
    if not case_id or case_id == _TRIAGE:
        return []
    case = db.query(Case).filter(Case.id == case_id).first()
    if not case:
        return []
    if case.opposing_parties:
        return [p for p in case.opposing_parties if p and str(p).strip()]
    if case.parties:
        return [
            p["name"]
            for p in case.parties
            if isinstance(p, dict) and p.get("name") and p.get("role") == "opposing"
        ]
    return []


def set_case_opposing_parties(case_id: str, parties: list[str], db: Session) -> None:
    """Persist the per-case opposing party list. Caller must commit."""
    if not case_id or case_id == _TRIAGE:
        return
    case = db.query(Case).filter(Case.id == case_id).first()
    if not case:
        return
    case.opposing_parties = [p.strip() for p in parties if p and str(p).strip()]
    db.flush()


def seed_triage_case(db: Session) -> None:
    """Idempotently seed the `_TRIAGE` singleton Case.

    Many ingest paths set `case_id="_TRIAGE"` on Documents and IngestBatches.
    With FK enforcement on, that row must exist before any such insert.
    """
    if db.query(Case).filter_by(id="_TRIAGE").first() is not None:
        return
    db.add(
        Case(
            id="_TRIAGE",
            title="Triage Inbox",
            status=CaseStatus.INTAKE,
            jurisdiction=Jurisdiction.DE,
        )
    )
    db.commit()


DORMANCY_DAYS = 90


# Canonical title shapes:
#   "Lastname1 ./. Lastname2 - Matter"          (two parties + matter)
#   "Matter - Lastname"                         (one party + matter)
#   "Matter"                                    (matter only)
#   any of the above + " (eA)"                  (einstweilige Anordnung)
#
# The normalizer below converts common drift patterns INTO this canonical
# form. Pre-existing titles produced under earlier rules (e.g. parens around
# the matter, or comma-eA suffix) get rewritten on the next AI hit via the
# draft-refresh path in get_or_create_case_from_reference.

# Matches "X ./. Y (Matter)" where the parens contain the matter (not just
# the eA marker). Split below (see _split_paren_matter) into a bounded regex
# for the trailing paren group plus a plain substring scan for the "./."
# separator — a regex with two unbounded `\s+` runs around a literal is
# itself a CodeQL py/polynomial-redos hit (quadratic on long whitespace runs),
# so the separator check is deliberately not a regex at all.
_TRAILING_PAREN_RE = re.compile(r"\(([^()]+)\)\s*$")


def _has_boundaried_dot_slash_dot(s: str) -> bool:
    """True if `s` contains "./." with a whitespace char immediately on both
    sides. Plain str.find loop, not regex — a `\\s+\\./\\.\\s+` pattern is
    itself quadratic on adversarial input (long runs of whitespace)."""
    start = 0
    while True:
        idx = s.find("./.", start)
        if idx == -1:
            return False
        if idx > 0 and s[idx - 1].isspace() and s[idx + 3 : idx + 4].isspace():
            return True
        start = idx + 1


# Matches a leading internal_id-like prefix the AI sometimes echoes, e.g.
# "8372/25 - " or "8372-25: ". Both slash and dash digit-separators.
_INTERNAL_ID_PREFIX_RE = re.compile(r"^\d{3,5}[/-]\d{2,4}\s*[-:/]\s*")
# eA variants we normalize to the canonical " (eA)" suffix.
_EA_TRAILING_COMMA_RE = re.compile(r"\s*,\s*eA\s*$", re.IGNORECASE)
_EA_TRAILING_BARE_RE = re.compile(r"\s+eA\s*$", re.IGNORECASE)
_EA_TRAILING_DASH_RE = re.compile(r"\s*[-–]\s*eA\s*$", re.IGNORECASE)
_EA_FULL_NAME_RE = re.compile(
    r"\s*[-–,(]?\s*einstweilige[r]?\s+Anordnung\s*\)?\s*$", re.IGNORECASE
)
_TRAILING_PUNCT_CHARS = " \t\n\r\v\f-–:/,;"


def _split_paren_matter(s: str) -> tuple[str, str] | None:
    """If `s` ends in a non-eA parenthetical matter preceded by an
    "X ./. Y" party pair, return (parties, matter); else None.

    Equivalent to matching `^(.+?\\s+\\./\\.\\s+.+?)\\s+\\((?!eA\\)$)([^()]+?)\\)\\s*$`
    in one pass, but as a bounded regex plus a substring scan — avoids the
    ambiguous backtracking of two unbounded lazy groups around a shared
    literal (CodeQL py/polynomial-redos).
    """
    m = _TRAILING_PAREN_RE.search(s)
    if not m:
        return None
    matter = m.group(1).strip()
    if matter == "eA":
        return None
    prefix = s[: m.start()].rstrip()
    if not _has_boundaried_dot_slash_dot(prefix):
        return None
    return prefix, matter


def _normalize_case_title(title: str | None) -> str | None:
    """Coerce a raw AI / email-subject-derived title into canonical form.

    Operates in this order:
    1. extract any eA marker into a flag (so other rewrites don't disturb it),
    2. strip a leading echoed internal_id like "8372/25 - ",
    3. strip trailing punctuation artifacts ("-", ":", ",", " "),
    4. convert "X ./. Y (Matter)" → "X ./. Y - Matter",
    5. re-attach the eA marker as " (eA)" if present,
    6. cap at 120 chars.

    Idempotent: feeding the result back in returns the same string.
    """
    if title is None:
        return None
    s = title.strip()
    if not s:
        return None

    # 1. Detect + strip any eA marker. A bare " (eA)" suffix is preserved
    #    verbatim; other variants (", eA" / " - eA" / "einstweilige Anordnung")
    #    are stripped here and re-appended in canonical form at the end.
    has_ea = False
    if s.endswith(" (eA)") or s.endswith("(eA)"):
        has_ea = True
        s = s[: -len("(eA)")].rstrip().rstrip("(").rstrip()
    else:
        for pat in (
            _EA_FULL_NAME_RE,
            _EA_TRAILING_DASH_RE,
            _EA_TRAILING_COMMA_RE,
            _EA_TRAILING_BARE_RE,
        ):
            new_s, n = pat.subn("", s)
            if n:
                has_ea = True
                s = new_s
                break

    # 2. Strip leading internal_id echo.
    s = _INTERNAL_ID_PREFIX_RE.sub("", s, count=1).lstrip()

    # 3. Strip trailing punctuation/whitespace.
    s = s.rstrip(_TRAILING_PUNCT_CHARS)

    # 4. Paren-style matter → dash-style. Only fires for "X ./. Y (Matter)";
    #    matter-only titles like "Kindesunterhalt" are untouched.
    split = _split_paren_matter(s)
    if split:
        parties, matter = split
        s = f"{parties} - {matter}"

    # 5. Re-append eA in canonical form.
    if has_ea:
        s = f"{s} (eA)" if s else "(eA)"

    # 6. Cap. Smart-truncate so we don't slice mid-"(eA)".
    if len(s) > 120:
        if has_ea and s.endswith(" (eA)"):
            s = s[: 120 - len(" (eA)")].rstrip() + " (eA)"
        else:
            s = s[:120].rstrip()

    return s or None


def _is_better_title(new: str, current: str | None, internal_id: str) -> bool:
    """Decide whether to refresh a draft case's title from a fresh AI extract.

    Both sides are normalized first so the comparison is style-invariant.
    "Better" then means one of:
    - current is the bare fallback `Neuer Fall <id>` or empty;
    - current ends with a trailing separator artifact (rare after normalize,
      but defensive);
    - new carries an eA marker and current doesn't (or vice versa — eA is a
      load-bearing distinction the user can't get from internal_id);
    - new is meaningfully longer (50%+) AND adds a matter the current lacks.

    Returns False when current is already a good title and the new one isn't
    a clear improvement — avoids title churn during multi-doc ingestion.
    """
    new = _normalize_case_title(new) or ""
    current = _normalize_case_title(current) or ""
    if not new:
        return False
    if new == current:
        return False
    if not current:
        return True
    if current == f"Neuer Fall {internal_id}":
        return True
    if current.rstrip().endswith(("-", ":", "/", "–")):
        return True
    new_has_ea = new.endswith(" (eA)")
    cur_has_ea = current.endswith(" (eA)")
    if new_has_ea != cur_has_ea:
        # eA presence is a real semantic addition (or removal). Always pick
        # the eA-aware title — even if same length, the marker is signal.
        return new_has_ea
    # New title is at least 50% longer AND adds a "matter" segment (anything
    # after the " - " separator) that current lacks.
    new_has_matter = " - " in new
    cur_has_matter = " - " in current
    return len(new) > len(current) * 1.5 and new_has_matter and not cur_has_matter


def _derive_case_title_from_subject(
    subject: str | None, internal_id: str
) -> str | None:
    """Derive a short case title from an email subject line."""
    if not subject:
        return None
    stripped = strip_reply_prefix(subject).lstrip()
    # Case.id is the dash form ("8372-25"); a subject carries "8372/25".
    prefix = next(
        (
            p
            for p in (internal_id, internal_id.replace("-", "/"))
            if stripped.startswith(p)
        ),
        None,
    )
    remainder = stripped[len(prefix) :].lstrip(" -:/") if prefix else stripped
    for sep in (" vor dem ", " wg. ", " bzgl. ", " betr. "):
        idx = remainder.lower().find(sep)
        if idx != -1:
            remainder = remainder[:idx]
    return remainder.strip()[:80] or None


def _maybe_set_case_type_from_az(case: Case, az: str) -> None:
    """Update case.case_type from a canonical AZ if still at the CIVIL default.

    Only writes when case_type == CIVIL (the unset sentinel).  Also flips
    assume_worst_case → False when transitioning to FAMILY, provided the flag
    is still at its default True (§ 81 FamFG: each party bears own costs).
    """
    from app.services.ingestion.extractors import infer_case_type_from_az

    if case.case_type != CaseType.CIVIL:
        return
    inferred = infer_case_type_from_az(az)
    if not inferred or inferred == CaseType.CIVIL:
        return
    case.case_type = inferred
    if inferred == CaseType.FAMILY and case.assume_worst_case is True:
        case.assume_worst_case = False


def get_or_create_case_from_reference(
    db: Session,
    internal_id: str,
    *,
    az_court: str | None = None,
    court_name: str | None = None,
    court_level: ProceedingCourtLevel | None = None,
    batch_subject: str | None = None,
    ai_case_title: str | None = None,
    is_draft: bool = False,
    owner_id: int | None = None,
) -> tuple[Case, Proceeding | None, bool]:
    """Return (case, proceeding, created).

    Race-safe: SELECT first, then INSERT only when missing. Never overwrites
    an existing case's is_draft flag. Caller is responsible for db.flush()/commit().

    Title logic:
    - On creation: prefer the AI-extracted `ai_case_title` (already a clean
      "Schmidt ./. Schmidt (Sorgerecht)"-style title from the metadata stage)
      over `_derive_case_title_from_subject(batch_subject, …)`, which often
      leaves trailing-dash artifacts after stripping " wg. " etc.
    - On retry while case is still a draft: refresh the existing title from
      `ai_case_title` if the new title looks more useful. Once the user
      ratifies the case (is_draft=False), the title is locked — manual edits
      survive.
    """
    from app.services.ingestion.extractors import infer_court_level, normalize_az_court

    az_court = normalize_az_court(az_court)
    existing = db.query(Case).filter(Case.id == internal_id).first()
    if existing:
        if existing.is_draft and ai_case_title:
            new_candidate = _normalize_case_title(ai_case_title)
            if new_candidate and _is_better_title(
                ai_case_title, existing.title, internal_id
            ):
                existing.title = new_candidate
                db.flush()
        matched_proc = None
        if az_court:
            matched_proc = (
                db.query(Proceeding)
                .filter(
                    Proceeding.case_id == internal_id, Proceeding.az_court == az_court
                )
                .first()
            )
        return existing, matched_proc, False

    title = (
        _normalize_case_title(ai_case_title)
        or _normalize_case_title(
            _derive_case_title_from_subject(batch_subject, internal_id)
        )
        or f"Neuer Fall {internal_id}"
    )
    new_case = Case(
        id=internal_id,
        title=title,
        status=CaseStatus.INTAKE,
        jurisdiction=Jurisdiction.DE,
        is_draft=is_draft,
        owner_id=owner_id,
    )
    db.add(new_case)
    from sqlalchemy.exc import IntegrityError

    try:
        db.flush()
    except IntegrityError:
        # Race condition: someone else created it.
        db.rollback()
        existing = db.query(Case).filter(Case.id == internal_id).first()
        if existing:
            matched_proc = None
            if az_court:
                matched_proc = (
                    db.query(Proceeding)
                    .filter(
                        Proceeding.case_id == internal_id,
                        Proceeding.az_court == az_court,
                    )
                    .first()
                )
            return existing, matched_proc, False
        raise  # Should not happen if it was a UNIQUE constraint on ID

    resolved_level = (
        court_level or infer_court_level(court_name) or ProceedingCourtLevel.OTHER
    )
    # Always ensure a default proceeding exists. Inherit draft state from the
    # case so an AI auto-created proceeding is also marked draft until ratified.
    new_proc = Proceeding(
        case_id=internal_id,
        az_court=az_court,
        court_name=court_name or "Außergerichtlich",
        court_level=resolved_level,
        status=ProceedingStatus.ACTIVE,
        is_draft=is_draft,
    )
    db.add(new_proc)
    db.flush()

    # Infer case type from az_court letter code (e.g. "3 F 426/25" → FAMILY)
    if az_court:
        _maybe_set_case_type_from_az(new_case, az_court)

    return new_case, new_proc, True


def _latest_streitwert(proceeding_id: int, db: Session) -> float | None:
    """Return the EUR amount from the most recent streitwert signal, or None.

    Single-proceeding accessor — kept for callers that only need one
    proceeding (e.g. ad-hoc lookups outside the cost-rollup hot path).
    """
    row = (
        db.query(CostSignal)
        .filter(
            CostSignal.proceeding_id == proceeding_id,
            CostSignal.signal_type == CostSignalType.STREITWERT,
        )
        .order_by(
            CostSignal.issued_at.desc().nullslast(),
            CostSignal.ingest_date.desc(),
        )
        .first()
    )
    if row is None or row.amount is None:
        return None
    return float(row.amount)


def _latest_ruling_allocation(proceeding_id: int, db: Session) -> dict | None:
    """Single-proceeding accessor for the resolved cost-ruling allocation.

    Kept for callers that only need one proceeding; the cost-rollup path
    uses _signals_by_proceeding (one batched query for the whole case).
    """
    row = (
        db.query(CostSignal)
        .filter(
            CostSignal.proceeding_id == proceeding_id,
            CostSignal.signal_type == CostSignalType.COST_RULING,
        )
        .order_by(
            CostSignal.issued_at.desc().nullslast(),
            CostSignal.ingest_date.desc(),
        )
        .first()
    )
    if row is None:
        return None
    return allocation_from_ruling(row.allocation or {})


def _signals_by_proceeding(case_id: str, db: Session) -> dict[int, dict]:
    """Latest streitwert + cost-ruling signal per proceeding, in ONE query.

    Returns ``{proc_id: {"streitwert": float|None, "ruling_allocation": dict|None}}``.

    Rows are ordered so the latest per (proceeding_id, signal_type) comes
    first; we then take only the first hit per slot. This mirrors the
    "issued_at desc nullslast, ingest_date desc" ordering used by the
    single-proceeding accessors, so the result is byte-identical to
    calling those helpers per proceeding — just without the P×2 query
    fan-out.
    """
    out: dict[int, dict] = {}
    if not case_id:
        return out

    rows = (
        db.query(CostSignal)
        .filter(
            CostSignal.case_id == case_id,
            CostSignal.signal_type.in_(
                (CostSignalType.STREITWERT, CostSignalType.COST_RULING)
            ),
            CostSignal.proceeding_id.isnot(None),
        )
        .order_by(
            CostSignal.proceeding_id,
            CostSignal.signal_type,
            CostSignal.issued_at.desc().nullslast(),
            CostSignal.ingest_date.desc(),
        )
        .all()
    )

    for row in rows:
        if row.proceeding_id is None:
            # Unreachable: query filters CostSignal.proceeding_id.isnot(None)
            # above. Guard is here purely to narrow the type for mypy.
            continue
        slot = out.setdefault(
            row.proceeding_id,
            {"streitwert": None, "ruling_allocation": None},
        )
        if (
            row.signal_type == CostSignalType.STREITWERT
            and slot["streitwert"] is None
            and row.amount is not None
        ):
            slot["streitwert"] = float(row.amount)
        elif (
            row.signal_type == CostSignalType.COST_RULING
            and slot["ruling_allocation"] is None
        ):
            slot["ruling_allocation"] = allocation_from_ruling(row.allocation or {})
    return out


def _ledger_net_exposure(
    case_id: str, db: Session, exclude_ids: set[int] | None = None
) -> float:
    """Net open financial exposure from LegalCost ledger rows in EUR.

    - ERSTATTET rows contribute 0 (fully reimbursed).
    - BEZAHLT rows reduce exposure by any overpayment (expected refund).
    - All other rows contribute (amount_gross - amount_paid - amount_reimbursed).
    - Rows in ``exclude_ids`` are skipped — those already counted via the
      per-proceeding projection (rolled up in ``_build_per_instance_exposure``).
    """
    exclude = exclude_ids or set()
    costs = (
        db.query(LegalCost)
        .filter(LegalCost.case_id == case_id, LegalCost.dismissed_at.is_(None))
        .all()
    )
    total = 0.0
    for c in costs:
        if c.id in exclude:
            continue
        gross = c.amount_gross or 0.0
        paid = c.amount_paid or 0.0
        reimbursed = c.amount_reimbursed or 0.0
        if c.status == CostStatus.ERSTATTET:
            continue
        if c.status == CostStatus.BEZAHLT:
            total -= max(0.0, paid - gross)  # overpayment → expected refund
        else:
            total += max(0.0, gross - paid - reimbursed)
    return total


_PROJECTED_CATEGORIES = {
    CostCategory.ANWALTSKOSTEN,
    CostCategory.GERICHTSKOSTEN,
    CostCategory.ANWALTSKOSTEN_GEGNER,
}


def _costs_by_proceeding_and_category(
    case_id: str, db: Session
) -> dict[int | None, dict[CostCategory, list[LegalCost]]]:
    """Group all of a case's LegalCost rows by (proceeding_id, category).

    Used by ``_build_per_instance_exposure`` to attach the actual invoice
    rows alongside the theoretical projection numbers for each bucket, so
    the consolidated UI table can render both.
    """
    out: dict[int | None, dict[CostCategory, list[LegalCost]]] = {}
    rows = (
        db.query(LegalCost)
        .filter(LegalCost.case_id == case_id, LegalCost.dismissed_at.is_(None))
        .all()
    )
    for c in rows:
        per_proc = out.setdefault(c.proceeding_id, {})
        per_proc.setdefault(c.category, []).append(c)
    return out


def _advances(rows: list[LegalCost], advance_for: AdvanceFor) -> list[LegalCost]:
    """The advances among ``rows`` paid towards the ``advance_for`` fee."""
    return [
        c
        for c in rows
        if c.category == CostCategory.VORSCHUSS and c.advance_for == advance_for
    ]


def _build_per_instance_exposure(
    case_id: str, db: Session
) -> tuple[list[dict], set[int]]:
    """Compute the per-proceeding fee breakdown and the set of LegalCost
    IDs whose gross is already represented in those rows.

    Single source of truth for both ``build_proceeding_exposure`` (UI) and
    ``recompute_total_cost_exposure`` (headline). Avoids the prior shape
    where the two functions duplicated allocation/propagation logic.

    The result dicts also carry the bucketed LegalCost rows
    (``invoices_own / invoices_court / invoices_opposing / invoices_other``)
    and the **theoretical** RVG/GKG values per bucket
    (``own_theoretical / court_theoretical / opposing_theoretical``) so the
    consolidated financials UI can show the RVG estimate dimmed alongside
    the real invoice.
    """
    if not case_id or case_id == "_TRIAGE":
        return [], set()

    case = db.query(Case).filter(Case.id == case_id).first()
    if not case:
        return [], set()

    is_family = (
        hasattr(case, "case_type")
        and case.case_type is not None
        and case.case_type == CaseType.FAMILY
    )
    case_type = CaseType.FAMILY if is_family else CaseType.CIVIL

    proceedings = (
        db.query(Proceeding)
        .filter(Proceeding.case_id == case_id)
        .order_by(Proceeding.started_at.asc().nullslast(), Proceeding.id.asc())
        .all()
    )

    signals_by_proc = _signals_by_proceeding(case_id, db)
    costs_by_proc = _costs_by_proceeding_and_category(case_id, db)

    result: list[dict] = []
    consumed_ids: set[int] = set()
    propagated_allocation: dict | None = None

    for proc in proceedings:
        signals = signals_by_proc.get(proc.id, {})
        streitwert = signals.get("streitwert")
        proc_costs = costs_by_proc.get(proc.id, {})

        # "Other" bucket — categories that aren't part of the RVG/GKG
        # projection (Vorschuss, Auslagen, expert fees, enforcement,
        # misc). Surfaced inline so the user can manage them here instead
        # of digging into a separate cost table.
        invoices_other: list[LegalCost] = []
        for cat, rows in proc_costs.items():
            if cat not in _PROJECTED_CATEGORIES:
                invoices_other.extend(rows)
        invoices_own = proc_costs.get(CostCategory.ANWALTSKOSTEN, [])
        invoices_court = proc_costs.get(CostCategory.GERICHTSKOSTEN, [])
        invoices_opposing = proc_costs.get(CostCategory.ANWALTSKOSTEN_GEGNER, [])

        # Proceedings without a Streitwert signal still appear so the user
        # can manage any booked rows attached to them — they just have no
        # projection lines.
        if not streitwert or streitwert <= 0:
            if not any(
                (invoices_own, invoices_court, invoices_opposing, invoices_other)
            ):
                continue
            result.append(
                {
                    "proceeding": proc,
                    "streitwert": None,
                    "allocation_source": "no_projection",
                    "own_lawyer_gross": 0.0,
                    "own_lawyer_source": "rvg",
                    "own_lawyer_breakdown": {},
                    "court_fee": 0.0,
                    "court_fee_share": 0.0,
                    "court_fee_charged": 0.0,
                    "court_fee_source": "gkg",
                    "opposing_gross": 0.0,
                    "opposing_source": "rvg",
                    "subtotal": 0.0,
                    "own_theoretical": 0.0,
                    "court_theoretical": 0.0,
                    "opposing_theoretical": 0.0,
                    "invoices_own": invoices_own,
                    "invoices_court": invoices_court,
                    "invoices_opposing": invoices_opposing,
                    "invoices_other": invoices_other,
                    # Nothing is in the subtotal here, "other" included.
                    "other_gross": 0.0,
                    "counted_in": {},
                }
            )
            # The rows stay out of consumed_ids: nothing in this subtotal
            # represents them, so the ledger sum counts them.
            continue

        ruling_alloc = signals.get("ruling_allocation")
        if ruling_alloc:
            alloc = ruling_alloc
            propagated_allocation = ruling_alloc
        elif propagated_allocation:
            alloc = {**propagated_allocation, "source": "propagated"}
        elif is_family:
            alloc = default_allocation(CaseType.FAMILY, proc.court_level)
        elif getattr(case, "assume_worst_case", True):
            alloc = {
                "own_court_share": 1.0,
                "own_opposing_share": 1.0,
                "source": "worst_case",
            }
        else:
            alloc = default_allocation(case_type, proc.court_level)

        theo_own = lawyer_fees(streitwert, proc.court_level, is_family)
        theo_court_raw = court_fees(
            streitwert, proc.court_level, is_family, proc.subject_matter
        )

        own_theoretical = theo_own["gross"]
        court_theoretical = theo_court_raw * alloc["own_court_share"]
        opposing_theoretical = (
            theo_own["gross"] * alloc["own_opposing_share"]
            if alloc["own_opposing_share"] > 0
            else 0.0
        )

        # Own counsel — invoice supersedes the theoretical RVG line.
        if invoices_own:
            own_gross = sum((c.amount_gross or 0.0) for c in invoices_own)
            own_source = "invoice"
            consumed_ids.update(c.id for c in invoices_own)
        else:
            own_gross = own_theoretical
            own_source = "rvg"

        # Court fees — invoice supersedes the theoretical GKG line. The
        # invoice represents what we were actually charged, so the
        # allocation share no longer applies.
        if invoices_court:
            court_charged = sum((c.amount_gross or 0.0) for c in invoices_court)
            court_source = "invoice"
            consumed_ids.update(c.id for c in invoices_court)
        else:
            court_charged = court_theoretical
            court_source = "gkg"

        # Opposing counsel — invoice (e.g. opposing's bill we have to settle
        # after losing) supersedes the theoretical. Theoretical applies only
        # if a positive own_opposing_share remains.
        if invoices_opposing:
            opp_charged = sum((c.amount_gross or 0.0) for c in invoices_opposing)
            opp_source = "invoice"
            consumed_ids.update(c.id for c in invoices_opposing)
        else:
            opp_charged = opposing_theoretical
            opp_source = "rvg"

        # An advance is a part payment of an estimated fee, so it is not added
        # on top: the line is the larger of the two. A final bill deducts its
        # advances, so next to an invoice they keep counting in "other".
        folded: dict[int, AdvanceFor] = {}
        if own_source != "invoice":
            advances = _advances(invoices_other, AdvanceFor.LAWYER)
            own_gross = max(own_gross, sum(c.amount_gross or 0.0 for c in advances))
            folded.update((c.id, AdvanceFor.LAWYER) for c in advances)
        if court_source != "invoice":
            advances = _advances(invoices_other, AdvanceFor.COURT)
            court_charged = max(
                court_charged, sum(c.amount_gross or 0.0 for c in advances)
            )
            folded.update((c.id, AdvanceFor.COURT) for c in advances)

        # "Other" bucket flows into the subtotal but never into the
        # theoretical projection.
        other_gross = sum(
            (c.amount_gross or 0.0) for c in invoices_other if c.id not in folded
        )
        consumed_ids.update(c.id for c in invoices_other)

        result.append(
            {
                "proceeding": proc,
                "streitwert": streitwert,
                "allocation_source": alloc.get("source", ""),
                "own_lawyer_gross": own_gross,
                "own_lawyer_source": own_source,
                "own_lawyer_breakdown": theo_own.get("breakdown", {}),
                "court_fee": theo_court_raw,
                "court_fee_share": alloc["own_court_share"],
                "court_fee_charged": court_charged,
                "court_fee_source": court_source,
                "opposing_gross": opp_charged,
                "opposing_source": opp_source,
                "subtotal": own_gross + court_charged + opp_charged + other_gross,
                # Audit-trail extras for the consolidated UI.
                "own_theoretical": own_theoretical,
                "court_theoretical": court_theoretical,
                "opposing_theoretical": opposing_theoretical,
                "invoices_own": invoices_own,
                "invoices_court": invoices_court,
                "invoices_opposing": invoices_opposing,
                "invoices_other": invoices_other,
                # Less the advances already counted in a fee line.
                "other_gross": other_gross,
                "counted_in": folded,
            }
        )

    return result, consumed_ids


def build_case_level_costs(case_id: str, db: Session) -> list[LegalCost]:
    """Return LegalCost rows attached to the case but not to any proceeding.

    Surfaced in the financials UI as a separate "Sonstige (kein Verfahren
    zugeordnet)" card so the user can manage retainers / general copies /
    other non-instance costs alongside the per-proceeding view.
    """
    if not case_id or case_id == "_TRIAGE":
        return []
    return (
        db.query(LegalCost)
        .filter(
            LegalCost.case_id == case_id,
            LegalCost.proceeding_id.is_(None),
            LegalCost.dismissed_at.is_(None),
        )
        .order_by(LegalCost.issued_at.asc().nullslast(), LegalCost.id.asc())
        .all()
    )


def recompute_total_cost_exposure(
    case_id: str, db: Session, commit: bool = True
) -> int:
    """Recompute and persist Case.total_cost_exposure in cents.

    Total = sum of per-proceeding subtotals (RVG/GKG theoretical, or actual
    invoice gross when one exists) + net ledger exposure of every booked row
    no subtotal represents (no proceeding, or a proceeding without a
    Streitwert). Rows already counted via the proceeding breakdown are
    skipped to avoid the historical double-count between theoretical and
    actual.
    """
    if not case_id or case_id == "_TRIAGE":
        return 0

    case = db.query(Case).filter(Case.id == case_id).first()
    if not case:
        return 0

    rows, consumed_ids = _build_per_instance_exposure(case_id, db)
    total_eur = sum(r["subtotal"] for r in rows)
    total_eur += _ledger_net_exposure(case_id, db, exclude_ids=consumed_ids)

    total_cents = int(round(total_eur * 100))
    case.total_cost_exposure = total_cents
    if commit:
        db.commit()
    else:
        db.flush()
    logger.info(f"Case {case_id}: total_cost_exposure updated to {total_cents} cents")

    return total_cents


def recompute_split_ruling_exposures(db: Session) -> int:
    """One-off: recompute stored totals of cases with a split cost ruling.

    Totals saved before the fix charged the user the opponent's share of the
    opponent's lawyer. Runs at startup until it has succeeded once (flag in
    AppSettings) and returns the number of cases recomputed. Commits.
    """
    settings = db.query(AppSettings).first()
    if settings and (settings.settings_json or {}).get(_SPLIT_RECOMPUTED_KEY):
        return 0

    rulings = (
        db.query(CostSignal.case_id, CostSignal.allocation)
        .filter(CostSignal.signal_type == CostSignalType.COST_RULING)
        .all()
    )
    case_ids = sorted(
        {
            case_id
            for case_id, allocation in rulings
            if case_id
            and case_id != _TRIAGE
            and allocation
            and "loser" not in allocation
            and not allocation.get("each_own")
            and ("own" in allocation or "opposing" in allocation)
        }
    )
    for case_id in case_ids:
        recompute_total_cost_exposure(case_id, db)

    settings = db.query(AppSettings).first()
    if settings is None:
        settings = AppSettings(settings_json={})
        db.add(settings)
    settings.settings_json = {
        **(settings.settings_json or {}),
        _SPLIT_RECOMPUTED_KEY: True,
    }
    db.commit()
    logger.info("Split-ruling exposure recompute covered %d cases", len(case_ids))
    return len(case_ids)


# Set in the app settings by the migration that shipped the corrected fee
# tables, for a database that already had cases.
FEE_TOTALS_STALE_KEY = "fee_totals_stale"


def recompute_stale_fee_totals(db: Session) -> int:
    """Recompute the stored totals of every case that is not closed, once.

    Does nothing unless an upgrade flagged the totals as stale. The totals and
    the cleared flag are committed together, so a failed run is repeated at the
    next start. Returns the number of cases recomputed.
    """
    # The row the migration flags: the lowest id.
    row = db.query(AppSettings).order_by(AppSettings.id).with_for_update().first()
    settings = dict(row.settings_json or {}) if row else {}
    if row is None or not settings.pop(FEE_TOTALS_STALE_KEY, False):
        db.rollback()  # release the row lock
        return 0

    case_ids = [
        case_id
        for (case_id,) in db.query(Case.id).filter(
            Case.id != "_TRIAGE", Case.status != CaseStatus.CLOSED
        )
    ]
    for case_id in case_ids:
        recompute_total_cost_exposure(case_id, db, commit=False)
    row.settings_json = settings
    db.commit()
    return len(case_ids)


def recompute_unprojected_cost_exposures(db: Session) -> int:
    """One-off: recompute stored totals that miss booked costs of a proceeding
    without a Streitwert.

    Includes closed cases: their stored totals miss the booked costs too.
    Runs at startup until it has succeeded once (flag in AppSettings) and
    returns the number of cases recomputed. The totals and the flag are
    committed together.
    """
    # Locked, lowest id: the same row on every run, one worker at a time.
    row = db.query(AppSettings).order_by(AppSettings.id).with_for_update().first()
    if row and (row.settings_json or {}).get(UNPROJECTED_RECOMPUTED_KEY):
        db.rollback()  # release the row lock
        return 0

    booked = (
        db.query(LegalCost.case_id)
        .filter(LegalCost.proceeding_id.isnot(None), LegalCost.dismissed_at.is_(None))
        .distinct()
        .all()
    )
    case_ids = []
    for case_id in sorted(c for (c,) in booked if c and c != _TRIAGE):
        rows, _ = _build_per_instance_exposure(case_id, db)
        if any(r["allocation_source"] == "no_projection" for r in rows):
            recompute_total_cost_exposure(case_id, db, commit=False)
            case_ids.append(case_id)

    if row is None:
        row = AppSettings(settings_json={})
        db.add(row)
    row.settings_json = {
        **(row.settings_json or {}),
        UNPROJECTED_RECOMPUTED_KEY: True,
    }
    db.commit()
    logger.info("Unprojected-cost exposure recompute covered %d cases", len(case_ids))
    return len(case_ids)


def build_proceeding_exposure(case_id: str, db: Session) -> list[dict]:
    """Return the per-proceeding fee breakdown for the financials UI."""
    rows, _ = _build_per_instance_exposure(case_id, db)
    return rows


def close_case(db: Session, case: Case) -> None:
    """Accept an AI close suggestion: close the case and all its proceedings (commits)."""
    case.status = CaseStatus.CLOSED
    case.closed_at = now_utc()
    case.pending_close = False
    db.query(Proceeding).filter(Proceeding.case_id == case.id).update(
        {"status": ProceedingStatus.CLOSED}
    )
    db.commit()


class CaseIdTaken(ValueError):
    """A case with this id already exists."""

    def __init__(self, case_id: str) -> None:
        super().__init__(f"A case with id {case_id} already exists.")
        self.case_id = case_id


class CaseService:
    """Service layer for Case operations."""

    def __init__(self, db: Session):
        self.db = db
        self.case_repo = CaseRepository(db)
        self.doc_repo = DocumentRepository(db)
        self.action_repo = ActionItemRepository(db)
        self.entity_repo = EntityRepository(db)
        self.cost_repo = LegalCostRepository(db)

    def get_case_with_summary(self, case_id: str, user_id: int | None) -> dict | None:
        """Get case with all related data."""
        from app.services.user_settings_service import count_new_since, get_last_viewed

        case = self.case_repo.get_by_id(case_id)
        if not case:
            return None

        # Eager load proceedings to avoid N+1 in templates
        documents = self.doc_repo.get_by_case(
            case_id, options=[joinedload(Document.proceeding)]
        )
        deadlines = self.action_repo.get_by_case(
            case_id, action_type=ActionItemType.DEADLINE
        )
        hearings = self.action_repo.get_by_case(
            case_id, action_type=ActionItemType.COURT_DATE
        )
        costs = self.cost_repo.get_by_case(case_id)
        entities = self.entity_repo.get_by_case(case_id)

        last_visit = get_last_viewed(case_id, self.db, user_id)
        new_docs = count_new_since(case_id, last_visit, self.db)

        now = now_utc()
        return {
            "case": case,
            "documents": documents,
            "deadlines": deadlines,
            "hearings": hearings,
            "costs": costs,
            "entities": entities,
            "document_count": len(documents),
            "pending_review_count": sum(1 for d in documents if d.needs_review),
            "upcoming_deadlines": sum(
                1 for d in deadlines if d.status == ActionItemStatus.OPEN
            ),
            "upcoming_hearings": sum(1 for h in hearings if h.due_date > now),
            "last_visit": last_visit,
            "new_docs_since_last_visit": new_docs,
        }

    # Significance ranking used both by enrich_case_for_card and the batched
    # max-significance precompute. CRITICAL beats everything.
    _SIG_RANK: dict = {
        SignificanceTier.CRITICAL: 4,
        SignificanceTier.SIGNIFICANT: 3,
        SignificanceTier.INFORMATIONAL: 2,
        SignificanceTier.ADMINISTRATIVE: 1,
    }

    def _batch_card_context(self, case_ids: list[str]) -> tuple[dict, dict, dict]:
        """Precompute the three per-case lookups enrich_case_for_card needs.

        Hoists the per-case ActionItem / last Document / max-significance
        queries to one apiece, partitioned by case_id. Callers iterate the
        precomputed dicts inside the loop.

        Returns:
            next_action_by_case: case_id -> ActionItem (next OPEN, soonest due)
            last_doc_by_case:    case_id -> Document  (most recent by ingest_date)
            max_sig_by_case:     case_id -> SignificanceTier (top of last-20 docs)
        """
        next_action_by_case: dict[str, ActionItem] = {}
        last_doc_by_case: dict[str, Document] = {}
        max_sig_by_case: dict[str, SignificanceTier | None] = {}

        if not case_ids:
            return next_action_by_case, last_doc_by_case, max_sig_by_case

        # 1 query: next open action item per case (earliest due).
        actions = (
            self.db.query(ActionItem)
            .filter(
                ActionItem.case_id.in_(case_ids),
                ActionItem.status == ActionItemStatus.OPEN,
            )
            .order_by(ActionItem.due_date.asc())
            .all()
        )
        for a in actions:
            next_action_by_case.setdefault(a.case_id, a)

        # 2 queries: window-function filter to 1 most-recent document per case,
        # then fetch those Document rows. Avoids pulling every Document for the
        # case set just to keep the first row per case_id in Python.
        rn = (
            func.row_number()
            .over(
                partition_by=Document.case_id,
                order_by=Document.ingest_date.desc(),
            )
            .label("rn")
        )
        last_doc_subq = (
            self.db.query(Document.id, rn)
            .filter(Document.case_id.in_(case_ids))
            .subquery()
        )
        last_doc_ids = [
            r.id
            for r in self.db.query(last_doc_subq.c.id)
            .filter(last_doc_subq.c.rn == 1)
            .all()
        ]
        if last_doc_ids:
            for d in (
                self.db.query(Document).filter(Document.id.in_(last_doc_ids)).all()
            ):
                if d.case_id is None:
                    # Unreachable: these ids came from the case_id.in_(case_ids)
                    # subquery above. Guard is here purely to narrow the type.
                    continue
                last_doc_by_case[d.case_id] = d

        # 1 query: top-significance among the last 20 docs per case via
        # ROW_NUMBER() partition — SQLite has no per-group LIMIT but window
        # functions are supported since 3.25.
        sig_rn = (
            func.row_number()
            .over(
                partition_by=Document.case_id,
                order_by=Document.ingest_date.desc(),
            )
            .label("rn")
        )
        sig_subq = (
            self.db.query(Document.case_id, Document.significance_tier, sig_rn)
            .filter(
                Document.case_id.in_(case_ids),
                Document.significance_tier.isnot(None),
            )
            .subquery()
        )
        sig_rows = (
            self.db.query(sig_subq.c.case_id, sig_subq.c.significance_tier)
            .filter(sig_subq.c.rn <= 20)
            .all()
        )
        for cid, tier in sig_rows:
            cur = max_sig_by_case.get(cid)
            if cur is None or self._SIG_RANK.get(tier, 0) > self._SIG_RANK.get(cur, 0):
                max_sig_by_case[cid] = tier

        return next_action_by_case, last_doc_by_case, max_sig_by_case

    def enrich_case_for_card(
        self,
        case: Case,
        now: datetime,
        last_home_visit: datetime | None = None,
        *,
        _batched: tuple[dict, dict, dict] | None = None,
        own_self_name: str | None = None,
    ) -> dict[str, Any]:
        """Enrich a case with metadata needed for the dashboard/directory card.

        Pass `_batched` (the tuple returned by `_batch_card_context`) to skip
        the three per-case queries when rendering many cards. Falls back to
        per-case queries when omitted so single-card callers still work.
        """
        from app.services.user_settings_service import (
            count_new_since,
            get_party_identity,
        )

        if _batched is not None:
            next_action_by_case, last_doc_by_case, max_sig_by_case = _batched
            next_action = next_action_by_case.get(case.id)
            last_doc = last_doc_by_case.get(case.id)
            max_sig = max_sig_by_case.get(case.id)
        else:
            next_action = (
                self.db.query(ActionItem)
                .filter(
                    ActionItem.case_id == case.id,
                    ActionItem.status == ActionItemStatus.OPEN,
                )
                .order_by(ActionItem.due_date.asc())
                .first()
            )
            last_doc = (
                self.db.query(Document)
                .filter(Document.case_id == case.id)
                .order_by(Document.ingest_date.desc())
                .first()
            )
            recent_docs = (
                self.db.query(Document.significance_tier)
                .filter(
                    Document.case_id == case.id,
                    Document.significance_tier.isnot(None),
                )
                .order_by(Document.ingest_date.desc())
                .limit(20)
                .all()
            )
            max_sig = max(
                (row[0] for row in recent_docs),
                key=lambda t: self._SIG_RANK.get(t, 0),
                default=None,
            )

        new_docs_count = (
            count_new_since(case.id, last_home_visit, self.db) if last_home_visit else 0
        )

        days_since = (
            (now - last_doc.ingest_date).days
            if last_doc
            else (now - (case.ingest_date or now)).days
        )

        # Get active proceeding name (uses joinedload from caller's query).
        active_proc = next((p for p in case.proceedings if p.status == "active"), None)
        if not active_proc and case.proceedings:
            active_proc = case.proceedings[0]

        proceeding_name = active_proc.court_name if active_proc else "Außergerichtlich"

        parties: list[dict[str, Any]] = case.parties or []
        if not isinstance(parties, list):
            parties = []
        own_self = (
            own_self_name
            if own_self_name is not None
            else get_party_identity(self.db)["own_self"]
        )
        client_name = (own_self or "").strip() or _pick_party(parties, _OWN_ROLES)
        opposing_name = _pick_opposing_name(case.opposing_parties, parties)

        return {
            "id": case.id,
            "title": case.title,
            "status": case.status,
            "is_draft": case.is_draft,
            "pending_close": case.pending_close,
            "status_line": CASE_STATUS_META.get(case.status, {}).get(
                "label", case.status.value
            ),
            "next_action": next_action,
            "exposure_eur": case.total_cost_exposure / 100.0
            if case.total_cost_exposure
            else 0.0,
            "new_docs": new_docs_count,
            "days_since_activity": days_since,
            "tier": "delta" if new_docs_count > 0 else "normal",
            "proceeding_name": proceeding_name,
            "max_significance": max_sig,
            "client_name": client_name,
            "opposing_party": opposing_name,
            "is_dormant": days_since > 90,
            "updated_at": last_doc.ingest_date if last_doc else case.ingest_date,
            "active_proceeding": {
                "title": active_proc.court_name,
                "matter_type": active_proc.subject_matter or "",
            }
            if active_proc
            else None,
        }

    def _visible_filter(self, user_id: int | None) -> set[str] | None:
        """Return the set of case ids the user may see (owned ∪ shared), or
        None for the unrestricted admin/dev view."""
        from app.models.database import User
        from app.services import access_service

        user = self.db.get(User, user_id) if user_id is not None else None
        return access_service.visible_case_ids(self.db, user)

    def get_all_cases_directory(self, user_id: int) -> dict:
        """Get all cases with counts for directory view."""
        visible = self._visible_filter(user_id)
        all_cases = self.case_repo.get_all_sorted_by_date(
            include_drafts=True, visible_ids=visible
        )
        now = now_utc()

        from app.services.user_settings_service import (
            get_last_home_visit,
            get_party_identity,
        )

        last_home_visit = get_last_home_visit(self.db, user_id)
        own_self = get_party_identity(self.db)["own_self"]

        batched = self._batch_card_context([c.id for c in all_cases])
        enriched_cases = [
            self.enrich_case_for_card(
                c, now, last_home_visit, _batched=batched, own_self_name=own_self
            )
            for c in all_cases
        ]

        stats_by_status = self.case_repo.count_all_by_status(visible_ids=visible)
        doc_counts = self.doc_repo.bulk_count_by_case([c.id for c in all_cases])
        action_counts = self.action_repo.bulk_count_open_by_case(
            [c.id for c in all_cases]
        )
        review_counts = self.doc_repo.bulk_count_needs_review_by_case(
            [c.id for c in all_cases]
        )

        return {
            "cases": enriched_cases,
            "stats_by_status": stats_by_status,
            "doc_counts": doc_counts,
            "deadline_counts": action_counts,
            "review_counts": review_counts,
            "total": len(all_cases),
        }

    def create_case_with_proceeding(
        self,
        *,
        case_id: str,
        title: str,
        court_name: str,
        jurisdiction: Jurisdiction,
        owner_id: int,
        az_court: str | None = None,
    ) -> Case:
        """Create a case plus its first active proceeding (court level inferred).

        Raises :class:`CaseIdTaken` when ``case_id`` already exists.
        """
        from app.models.database import Proceeding
        from app.models.enums import ProceedingCourtLevel, ProceedingStatus
        from app.services.ingestion.extractors import (
            canonical_az_court,
            infer_court_level,
        )

        az_court = canonical_az_court(az_court)
        if self.db.get(Case, case_id) is not None:
            raise CaseIdTaken(case_id)
        case = Case(
            id=case_id,
            title=title,
            status=CaseStatus.INTAKE,
            jurisdiction=jurisdiction,
            owner_id=owner_id,
        )
        self.db.add(case)
        self.db.add(
            Proceeding(
                case_id=case_id,
                court_name=court_name,
                az_court=az_court,
                court_level=infer_court_level(court_name) or ProceedingCourtLevel.OTHER,
                status=ProceedingStatus.ACTIVE,
            )
        )
        self.db.commit()
        return case

    def create_case(
        self,
        case_id: str,
        title: str,
        status: CaseStatus = CaseStatus.INTAKE,
        jurisdiction: Jurisdiction = Jurisdiction.DE,
        owner_id: int | None = None,
    ) -> Case:
        """Create a new case."""
        return self.case_repo.create_case(
            case_id=case_id,
            title=title,
            status=status,
            jurisdiction=jurisdiction,
            owner_id=owner_id,
        )

    def update_case_status(self, case_id: str, status: CaseStatus) -> Case | None:
        """Update case status."""
        return self.case_repo.update_status(case_id, status)

    def delete_and_revert(self, case_id: str) -> dict | None:
        """Delete a case, revert its docs/batches to triage, cascade dependent rows.

        Returns ``{"docs": [...], "doc_count": N}`` on success so the caller
        can drive re-enrich + OOB rendering. Returns ``None`` when the case
        does not exist (caller decides whether to 404).

        Raises ``ValueError`` for the Triage singleton — it must never be
        deleted (every triage doc references it).
        """
        from app.models.database import (
            Conversation,
            Entity,
            IngestBatch,
            LegalCost,
        )

        if case_id == "_TRIAGE":
            raise ValueError("Triage Inbox cannot be deleted")

        case = self.db.query(Case).filter(Case.id == case_id).first()
        if not case:
            return None

        # Snapshot affected docs + batches before mutating. Eager-load
        # stage_rows so reset_and_reenrich (called below) can read each
        # doc's metadata-stage status without firing a per-doc query.
        docs = (
            self.db.query(Document)
            .options(joinedload(Document.stage_rows))
            .filter(Document.case_id == case_id)
            .all()
        )
        batch_ids = {d.ingest_batch_id for d in docs if d.ingest_batch_id}

        # Revert documents to the Triage Inbox so they re-enter review.
        for doc in docs:
            doc.case_id = "_TRIAGE"
            doc.proceeding_id = None
            doc.confirmed_at = None
            apply_review_reasons(doc)

        # Revert any IngestBatches whose case_id pointed at this case.
        if batch_ids:
            batches = (
                self.db.query(IngestBatch).filter(IngestBatch.id.in_(batch_ids)).all()
            )
            for batch in batches:
                if batch.case_id == case_id:
                    batch.case_id = None
                    batch.proceeding_id = None

        # Hard delete dependent rows scoped to this case.
        self.db.query(Entity).filter(Entity.case_id == case_id).delete(
            synchronize_session=False
        )
        self.db.query(ActionItem).filter(ActionItem.case_id == case_id).delete(
            synchronize_session=False
        )
        self.db.query(LegalCost).filter(LegalCost.case_id == case_id).delete(
            synchronize_session=False
        )
        # Wave 2A: claims are global; their case scope follows their evidence
        # documents. Since docs revert to _TRIAGE rather than being deleted,
        # claims simply re-scope to _TRIAGE alongside their evidence anchors.
        # No explicit claim deletion needed here.

        # Conversations scope_id is a polymorphic string with no FK; clean up
        # case-scoped chats explicitly so they aren't stranded after deletion.
        # Document-scoped chats follow surviving documents back to triage.
        self.db.query(Conversation).filter(
            Conversation.scope_type == "case",
            Conversation.scope_id == case_id,
        ).delete(synchronize_session=False)

        # Case → Proceedings cascade is wired via ORM relationship.
        self.db.delete(case)
        rename_verifier_case(self.db, case_id, None)
        audit_service.record(
            self.db,
            AuditEventType.CASE_DELETED,
            target_type="case",
            target_id=case_id,
        )
        self.db.commit()

        if docs:
            from app.services.triage_confirmation import reset_and_reenrich

            reset_and_reenrich(self.db, docs)

        return {"docs": docs, "doc_count": len(docs)}

    def purge(self, case_id: str) -> dict | None:
        """Hard-delete a case and all its data, including the on-disk directory.

        Unlike ``delete_and_revert``, this permanently erases all documents,
        entities, costs, conversations, and the ``data/{case_id}/`` directory.

        Returns ``{"doc_count": N, "dir_erased": bool}`` on success.
        Returns ``None`` if the case does not exist.
        Raises ``ValueError`` for the Triage singleton or an unsafe path.
        """
        import shutil

        from app.config import DATA_DIR
        from app.models.database import (
            ClaimEvidence,
            Conversation,
            DocumentRelationship,
            Entity,
            IngestBatch,
            LegalCost,
        )

        if case_id == "_TRIAGE":
            raise ValueError("Triage Inbox cannot be purged")

        case = self.db.query(Case).filter(Case.id == case_id).first()
        if not case:
            return None

        from app.core.paths import resolve_storage_path
        from app.services.ingestion.email_sources import sync_document_parts

        purged_batches = (
            self.db.query(IngestBatch)
            .filter(
                IngestBatch.case_id == case_id,
                ~IngestBatch.documents.any(Document.case_id != case_id),
            )
            .all()
        )
        purged_batch_ids = [batch.id for batch in purged_batches]
        raw_sources = [
            resolve_storage_path(batch.raw_source_path)
            for batch in purged_batches
            if batch.raw_source_path
        ]

        # Snapshot document IDs for FK-dependent deletes
        docs = self.db.query(Document).filter(Document.case_id == case_id).all()
        doc_ids = [d.id for d in docs]

        if doc_ids:
            # 1. DocumentRelationship (both directions)
            self.db.query(DocumentRelationship).filter(
                DocumentRelationship.from_document_id.in_(doc_ids)
                | DocumentRelationship.to_document_id.in_(doc_ids)
            ).delete(synchronize_session=False)

            # 1.5. Delete Claims that will become fully evidenceless after this purge
            from app.models.database import Claim

            evidenced_by_case = (
                self.db.query(ClaimEvidence.claim_id)
                .filter(ClaimEvidence.document_id.in_(doc_ids))
                .scalar_subquery()
            )
            still_evidenced_elsewhere = (
                self.db.query(ClaimEvidence.claim_id)
                .filter(
                    ClaimEvidence.claim_id.in_(evidenced_by_case),
                    ClaimEvidence.document_id.notin_(doc_ids),
                )
                .scalar_subquery()
            )
            self.db.query(Claim).filter(
                Claim.id.in_(evidenced_by_case),
                Claim.id.notin_(still_evidenced_elsewhere),
            ).delete(synchronize_session=False)

            # 2. ClaimEvidence for this case's documents
            self.db.query(ClaimEvidence).filter(
                ClaimEvidence.document_id.in_(doc_ids)
            ).delete(synchronize_session=False)

        # 3. ActionItem
        self.db.query(ActionItem).filter(ActionItem.case_id == case_id).delete(
            synchronize_session=False
        )

        # 4. LegalCost
        self.db.query(LegalCost).filter(LegalCost.case_id == case_id).delete(
            synchronize_session=False
        )

        # 5. Entity
        self.db.query(Entity).filter(Entity.case_id == case_id).delete(
            synchronize_session=False
        )

        # 6. Conversation (case-scoped)
        self.db.query(Conversation).filter(
            Conversation.scope_type == "case",
            Conversation.scope_id == case_id,
        ).delete(synchronize_session=False)

        # 6.5. Delete document-scoped conversations for this case's documents
        if doc_ids:
            doc_id_strs = [str(d_id) for d_id in doc_ids]
            self.db.query(Conversation).filter(
                Conversation.scope_type == "document",
                Conversation.scope_id.in_(doc_id_strs),
            ).delete(synchronize_session=False)

        for doc_id in doc_ids:
            sync_document_parts(self.db, doc_id, [])
        # Flush JSON inventory changes before bulk-deleting affected batches.
        self.db.flush()

        # 7. Documents (hard delete)
        if doc_ids:
            self.db.query(Document).filter(Document.case_id == case_id).delete(
                synchronize_session=False
            )

        # 8. IngestBatch rows that belonged to this case
        self.db.query(IngestBatch).filter(IngestBatch.id.in_(purged_batch_ids)).delete(
            synchronize_session=False
        )

        # 9. Case itself (ORM cascade handles Proceedings)
        self.db.delete(case)

        # Flush so any DB constraint violations abort before touching the filesystem
        self.db.flush()

        # Filesystem deletion — path safety guard required
        case_dir = (DATA_DIR / case_id).resolve()
        if not case_dir.is_relative_to(DATA_DIR.resolve()):
            raise ValueError(f"purge: unsafe path {case_id!r}")
        for raw_path in raw_sources:
            if not raw_path.resolve().is_relative_to(DATA_DIR.resolve()):
                raise ValueError("purge: unsafe raw source path")
            raw_path.unlink(missing_ok=True)
        dir_existed = case_dir.exists()
        if dir_existed:
            shutil.rmtree(case_dir)

        rename_verifier_case(self.db, case_id, None)
        audit_service.record(
            self.db,
            AuditEventType.CASE_PURGED,
            target_type="case",
            target_id=case_id,
            payload={"doc_count": len(docs), "dir_erased": dir_existed},
        )

        self.db.commit()

        return {"doc_count": len(docs), "dir_erased": dir_existed}

    def delete_empty_proceeding(self, proceeding_id: int, user_id: int) -> dict:
        """Delete a proceeding that has no attached documents, batches, action items, or costs.

        Refuses to delete the last remaining proceeding of a case.
        Returns {"case_id": str, "was_active": bool} on success.
        Raises ValueError on guard violation (caller maps to 400/404).
        """
        from app.models.database import IngestBatch
        from app.services.user_settings_service import get_active_proceeding

        proceeding = (
            self.db.query(Proceeding).filter(Proceeding.id == proceeding_id).first()
        )
        if not proceeding:
            raise ValueError("Proceeding not found")

        case_id = proceeding.case_id

        doc_count = (
            self.db.query(Document)
            .filter(Document.proceeding_id == proceeding_id)
            .count()
        )
        batch_count = (
            self.db.query(IngestBatch)
            .filter(IngestBatch.proceeding_id == proceeding_id)
            .count()
        )
        action_count = (
            self.db.query(ActionItem)
            .filter(ActionItem.proceeding_id == proceeding_id)
            .count()
        )
        cost_count = (
            self.db.query(LegalCost)
            .filter(LegalCost.proceeding_id == proceeding_id)
            .count()
        )

        signal_count = (
            self.db.query(CostSignal)
            .filter(CostSignal.proceeding_id == proceeding_id)
            .count()
        )

        if doc_count + batch_count + action_count + cost_count + signal_count > 0:
            raise ValueError("Proceeding has attached records and cannot be deleted")

        sibling_count = (
            self.db.query(Proceeding)
            .filter(Proceeding.case_id == case_id, Proceeding.id != proceeding_id)
            .count()
        )
        if sibling_count == 0:
            raise ValueError("Cannot delete the only proceeding of a case")

        active_id = get_active_proceeding(case_id, self.db, user_id)
        was_active = active_id == proceeding_id

        self.db.delete(proceeding)
        self.db.commit()

        return {"case_id": case_id, "was_active": was_active}

    def get_dashboard_stats(self) -> dict:
        """Get statistics for dashboard."""
        all_cases = self.case_repo.get_all()
        active_cases = [c for c in all_cases if c.status != CaseStatus.CLOSED]

        pending_docs = self.doc_repo.get_pending_review()

        court_doc_count = (
            self.db.query(Document)
            .filter(Document.originator_type.in_(["court"]))
            .count()
        )

        upcoming_deadlines = self.action_repo.get_upcoming(
            days=7, action_type=ActionItemType.DEADLINE
        )
        upcoming_hearings = self.action_repo.get_upcoming(
            days=30, action_type=ActionItemType.COURT_DATE
        )

        return {
            "active_case_count": len(active_cases),
            "pending_review_count": len(pending_docs),
            "court_doc_count": court_doc_count,
            "upcoming_deadlines": upcoming_deadlines,
            "upcoming_hearings": upcoming_hearings,
        }


def _compute_dormancy_alert(case, db) -> str | None:
    """Return a textual alert when an active proceeding has been silent past the threshold."""
    now = now_utc()
    active_procs = [
        p for p in (case.proceedings or []) if p.status == ProceedingStatus.ACTIVE
    ]
    if not active_procs:
        return None

    proc_ids = [p.id for p in active_procs]
    last_by_proc: dict[int, datetime | None] = dict.fromkeys(proc_ids)
    rows = (
        db.query(Document.proceeding_id, func.max(Document.ingest_date))
        .filter(Document.proceeding_id.in_(proc_ids))
        .group_by(Document.proceeding_id)
        .all()
    )
    for pid, last in rows:
        last_by_proc[pid] = last

    oldest_silent_proc = None
    oldest_days = 0

    for proc in active_procs:
        last_activity = last_by_proc.get(proc.id) or proc.started_at or proc.ingest_date
        if last_activity is None:
            continue
        days = (now - last_activity).days
        if days > DORMANCY_DAYS and days > oldest_days:
            oldest_silent_proc = proc
            oldest_days = days

    if oldest_silent_proc is None:
        return None

    court = oldest_silent_proc.court_name or "Unknown court"
    az = oldest_silent_proc.az_court or "no docket"
    return f"{court} ({az}) has had no activity for {oldest_days} days."


def backfill_case_types(db: Session) -> dict[str, int]:
    """Scan all Proceedings with az_court and update parent Cases still at CIVIL.

    Iterates by started_at ASC so the earliest AZ wins when a case has multiple
    proceedings.  First non-CIVIL inference locks the case — subsequent calls
    for the same case are no-ops (guard in _maybe_set_case_type_from_az).

    Returns {"updated": N, "skipped": M, "errors": E}.
    """
    counts: dict[str, int] = {"updated": 0, "skipped": 0, "errors": 0}
    proceedings = (
        db.query(Proceeding)
        .filter(Proceeding.az_court.isnot(None))
        .order_by(Proceeding.started_at.asc().nullsfirst())
        .all()
    )
    for proc in proceedings:
        case = proc.case
        if case is None:
            counts["errors"] += 1
            continue
        if case.case_type != CaseType.CIVIL:
            counts["skipped"] += 1
            continue
        if proc.az_court is None:
            # Unreachable: query filters Proceeding.az_court.isnot(None)
            # above. Guard is here purely to narrow the type for mypy.
            counts["errors"] += 1
            continue
        before = case.case_type
        _maybe_set_case_type_from_az(case, proc.az_court)
        if case.case_type != before:
            counts["updated"] += 1
        else:
            counts["skipped"] += 1
    return counts
