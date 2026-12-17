import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.core.db_locks import COSTS_NS, advisory_xact_lock
from app.core.timezone import ensure_utc, now_utc
from app.models.database import CostSignal, Document, LegalCost
from app.models.enums import (
    AdvanceFor,
    CostCategory,
    CostSignalType,
    CostStatus,
    DocumentRole,
    OriginatorType,
)
from app.repositories.legal_cost import LegalCostRepository

logger = logging.getLogger(__name__)

# Maps cost_delta kind to (CostCategory, vat_rate) — invoice/vorschuss signals
# promote to LegalCost rows.
_KIND_TO_CATEGORY: dict[str, tuple[CostCategory, float]] = {
    "invoice_lawyer": (CostCategory.ANWALTSKOSTEN, 0.19),
    "invoice_court": (CostCategory.GERICHTSKOSTEN, 0.0),
    "vorschuss_lawyer": (CostCategory.VORSCHUSS, 0.19),
    "vorschuss_court": (CostCategory.VORSCHUSS, 0.0),
}

_KIND_TO_ADVANCE_FOR: dict[str, AdvanceFor] = {
    "vorschuss_lawyer": AdvanceFor.LAWYER,
    "vorschuss_court": AdvanceFor.COURT,
}

# Non-cost metadata signals — promote to CostSignal rows (sibling table).
_KIND_TO_SIGNAL_TYPE: dict[str, CostSignalType] = {
    "streitwert": CostSignalType.STREITWERT,
    "cost_ruling": CostSignalType.COST_RULING,
    "pkh_grant": CostSignalType.PKH_GRANT,
    "pkh_denied": CostSignalType.PKH_DENIED,
}

# Phrases that indicate a Streitwert false positive — the AI sometimes
# extracts the EUR ceiling from these boilerplate clauses as Verfahrenswert.
# Match is case-insensitive substring against the cost_delta description.
_STREITWERT_FALSE_POSITIVE_FRAGMENTS = (
    "ordnungsgeld",
    "§ 33 famfg",
    "§33 famfg",
    "§ 890 zpo",
    "§890 zpo",
    "bußgeld",
    "bussgeld",
    "bis zu",
    "höchstens",
    "hoechstens",
    "maximal",
)


def _looks_like_streitwert_false_positive(description: str | None) -> bool:
    """Detect cost_delta descriptions that quote a statutory penalty ceiling
    rather than a court-set Verfahrenswert. Defense in depth alongside the
    prompt anti-patterns — prompts drift, code rejection sticks."""
    if not description:
        return False
    lower = description.lower()
    return any(fragment in lower for fragment in _STREITWERT_FALSE_POSITIVE_FRAGMENTS)


def _erase_streitwert_for_doc(doc_id: int, db: Session, *, reason: str) -> int:
    """Erase any CostSignal(type=STREITWERT, source=doc_id). Returns rows deleted."""
    deleted = (
        db.query(CostSignal)
        .filter(
            CostSignal.source_document_id == doc_id,
            CostSignal.signal_type == CostSignalType.STREITWERT,
        )
        .delete(synchronize_session=False)
    )
    if deleted:
        logger.info(
            "Doc %s: erased %d Streitwert signal(s) (%s)", doc_id, deleted, reason
        )
    return deleted


def purge_disqualified_streitwert(doc: Document, db: Session) -> int:
    """Proactively erase any prior STREITWERT signal that the current doc
    state would no longer qualify to create.

    Called from the enricher BEFORE the AI's cost_delta is consulted, so
    re-enrichment that emits no cost_delta still cleans stale rows. The
    in-`_ensure_cost_signal` gate continues to handle the case where the AI
    re-emits the bad value.
    """
    # Disqualified when not a direct court doc, OR (we can't see the AI's
    # current description here, so the description-based false-positive
    # check fires only in `_ensure_cost_signal` when the AI re-submits).
    is_court_source = (
        doc.originator_type == OriginatorType.COURT and not doc.court_relay
    )
    if not is_court_source:
        return _erase_streitwert_for_doc(
            doc.id,
            db,
            reason=f"non-court source: originator={doc.originator_type}, "
            f"court_relay={doc.court_relay}",
        )
    return 0


# Marker in a cost ruling's ``allocation``: the user decided who won (or reset
# it to "unset"), so nothing automatic may change the role.
ROLE_USER_SET = "client_role_user_set"


def materialize_cost_signal(
    doc: Document, cost_delta: dict, db: Session
) -> LegalCost | CostSignal | None:
    """Dispatch a cost_delta dict to LegalCost (invoice/vorschuss) or CostSignal (others).

    The single materialisation entry point. Returns the created/updated row, or
    None for unknown kinds, and for a payment the document asks of somebody
    other than the user. Idempotent per (source_document_id, kind).
    """
    kind = cost_delta.get("kind", "")
    if kind in _KIND_TO_CATEGORY:
        if cost_delta.get("payer") in ("opposing", "other"):
            _remove_untouched_row(doc, db)
            return None
        return _ensure_ledger_row(doc, cost_delta, db)
    if kind in _KIND_TO_SIGNAL_TYPE:
        return _ensure_cost_signal(doc, cost_delta, db)
    return None


def _remove_untouched_row(doc: Document, db: Session) -> None:
    """The user's side is not asked to pay: drop the row an earlier run booked
    for this document, unless somebody has worked on it or removed it."""
    _lock_family(doc, db)
    for row in db.query(LegalCost).filter(LegalCost.source_document_id == doc.id):
        if row.dismissed_at is None and _is_untouched_auto_row(row):
            # Deleted, not dismissed: a later run may resolve the payer to the
            # user. The FK clears offset links that pointed at it.
            db.delete(row)
    db.flush()


def _amount_printed(text: str | None, amount: float) -> bool:
    """True when `amount` is printed in `text` in German (1.190,00 / 1190,00)
    or plain (1190.00) notation, not as part of a longer number."""
    if not text:
        return False
    whole, cents = f"{amount:.2f}".split(".")
    grouped = f"{int(whole):,}".replace(",", ".")
    forms = {f"{grouped},{cents}", f"{whole},{cents}", f"{whole}.{cents}"}
    pattern = (
        r"(?<![\d.,])(?:"
        + "|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True))
        + r")(?![.,]?\d)"
    )
    return re.search(pattern, text) is not None


def _payment_dates(
    doc: Document, cost_delta: dict
) -> tuple[datetime | None, datetime | None]:
    """(issued_at, due_at) for a booked invoice. The due date is dropped when it
    is unreadable or falls before the document's own date; the cost is booked
    either way."""
    issued = doc.issued_date
    due: datetime | None = None
    raw = cost_delta.get("due_date")
    if isinstance(raw, str):
        try:
            due = datetime.strptime(raw.strip(), "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            due = None
    if due is not None and issued is not None and due.date() < issued.date():
        due = None
    return issued, due


def _ensure_ledger_row(
    doc: Document, cost_delta: dict, db: Session
) -> LegalCost | None:
    """Idempotently materialise a LegalCost row from an invoice/vorschuss signal.

    Keyed on source_document_id — re-enrichment updates the row in place rather
    than creating a duplicate.
    """
    kind = cost_delta.get("kind", "")
    if kind not in _KIND_TO_CATEGORY:
        return None

    category, default_vat = _KIND_TO_CATEGORY[kind]
    advance_for = _KIND_TO_ADVANCE_FOR.get(kind)
    amount = cost_delta.get("amount")
    if amount is None:
        return None
    amount = float(amount)

    # The amount is the invoice's final payable total (gross) unless the
    # document itself prints the gross it would come to with VAT added.
    if default_vat <= 0:
        amount_net = amount_gross = amount
    elif cost_delta.get("vat_included") is False and _amount_printed(
        doc.content, round(amount * (1 + default_vat), 2)
    ):
        amount_net = amount
        amount_gross = round(amount * (1 + default_vat), 2)
    else:
        amount_gross = amount
        amount_net = round(amount / (1 + default_vat), 2)

    issued_at, due_at = _payment_dates(doc, cost_delta)

    _lock_family(doc, db)

    # Check for existing row
    existing = (
        db.query(LegalCost).filter(LegalCost.source_document_id == doc.id).first()
    )
    if existing and existing.dismissed_at is not None:
        # The user removed this row: it stays removed, and no second one is booked.
        return existing
    if existing:
        was_untouched = _is_untouched_auto_row(existing)
        if not existing.user_edited:
            # A row the user corrected keeps their amounts, VAT and category.
            existing.amount_net = amount_net
            existing.amount_gross = amount_gross
            existing.vat_rate = default_vat
            existing.category = category
            existing.advance_for = advance_for
        # Only fill what is empty: a proceeding or date the user set stays.
        if existing.proceeding_id is None:
            existing.proceeding_id = doc.proceeding_id
        if existing.issued_at is None:
            existing.issued_at = issued_at
        if existing.due_at is None:
            existing.due_at = due_at
        if was_untouched:
            # A row somebody worked on keeps the status they gave it.
            _derive_status(existing)
        db.flush()
        if doc.role == DocumentRole.COVER_LETTER:
            kept = _enclosure_row_twin(doc, existing, db)
            if kept is not None and _fold_cover_row(
                existing, kept, db, untouched=was_untouched
            ):
                return kept
        else:
            _fold_cover_rows(doc, existing, db)
        return existing

    probe = _Probe(
        category=category, amount_gross=amount_gross, advance_for=advance_for
    )
    if doc.role == DocumentRole.COVER_LETTER:
        # The cover letter repeats (part of) what its enclosure already booked.
        twin = _enclosure_row_twin(doc, probe, db)
        if twin is not None:
            return twin

    # A sibling's row for this invoice was removed: it stays removed.
    tombstone = _family_tombstone(doc, probe, db)
    if tombstone is not None:
        return tombstone

    row = LegalCost(
        case_id=doc.case_id,
        proceeding_id=doc.proceeding_id,
        category=category,
        advance_for=advance_for,
        title=cost_delta.get("description") or doc.title or f"{kind} (auto)",
        rvg_position=None,
        amount_net=amount_net,
        vat_rate=default_vat,
        amount_gross=amount_gross,
        amount_paid=0.0,
        amount_reimbursed=0.0,
        status=CostStatus.OFFEN,
        issued_at=issued_at,
        due_at=due_at,
        source_document_id=doc.id,
        auto_created=True,
    )
    db.add(row)
    db.flush()

    # Link to a prior Vorschuss row if the AI identified one
    offsets_signal_id = cost_delta.get("offsets_signal_id")
    if offsets_signal_id and kind.startswith("invoice_"):
        prior = (
            db.query(LegalCost)
            .filter(LegalCost.source_document_id == offsets_signal_id)
            .first()
        )
        if prior:
            prior.offsets_cost_id = row.id
            db.flush()

    if doc.role != DocumentRole.COVER_LETTER:
        _fold_cover_rows(doc, row, db)
    return row


@dataclass(frozen=True)
class _Probe:
    category: CostCategory
    amount_gross: float
    advance_for: AdvanceFor | None


def _same_amount(a: float | None, b: float | None) -> bool:
    return round(a or 0.0, 2) == round(b or 0.0, 2)


def _same_kind(a: LegalCost | _Probe, b: LegalCost | _Probe) -> bool:
    """Same category; advances must also pay towards the same fee."""
    return a.category == b.category and (
        a.category != CostCategory.VORSCHUSS or a.advance_for == b.advance_for
    )


def _same_booking(a: LegalCost | _Probe, b: LegalCost | _Probe) -> bool:
    """Same kind of cost and the same gross amount."""
    return _same_kind(a, b) and _same_amount(a.amount_gross, b.amount_gross)


def _is_untouched_auto_row(row: LegalCost) -> bool:
    """An automatic row nobody has worked on: safe to remove or skip."""
    return (
        row.auto_created
        and not row.user_edited
        and (row.amount_paid or 0.0) <= 0
        and (row.amount_reimbursed or 0.0) <= 0
        and row.status == CostStatus.OFFEN
    )


def _family_rows(
    doc: Document, db: Session, *, cover: bool | None, dismissed: bool = False
) -> list[LegalCost]:
    """Live automatic rows (``dismissed=True``: removed ones) of the family's
    cover letters (cover=True), of its other documents (cover=False) or of
    both (cover=None), excluding ``doc`` itself."""
    from app.services.family_context import family_members

    ids = [
        m.id
        for m in family_members(db, doc)
        if m.id != doc.id
        and (cover is None or (m.role == DocumentRole.COVER_LETTER) == cover)
    ]
    if not ids:
        return []
    return (
        db.query(LegalCost)
        .filter(
            LegalCost.source_document_id.in_(ids),
            LegalCost.auto_created.is_(True),
            LegalCost.dismissed_at.is_not(None)
            if dismissed
            else LegalCost.dismissed_at.is_(None),
        )
        .order_by(LegalCost.id)
        .all()
    )


def _repeats_bill(cover: Document, part: LegalCost | _Probe, bill: LegalCost) -> bool:
    """True when ``part``, booked from the cover letter ``cover``, asks for what
    ``bill`` already books: the same gross amount, or part of a higher one that
    the cover letter prints."""
    if not _same_kind(part, bill):
        return False
    if _same_amount(part.amount_gross, bill.amount_gross):
        return True
    return (bill.amount_gross or 0.0) > (part.amount_gross or 0.0) and _amount_printed(
        cover.content, bill.amount_gross
    )


def _family_tombstone(
    doc: Document, row: LegalCost | _Probe, db: Session
) -> LegalCost | None:
    """A removed automatic row of the family booking what ``row`` would: the
    user took this invoice out of the ledger, so no sibling books it again, and
    no cover letter books part of a removed enclosed bill (``_repeats_bill``)."""
    for other in _family_rows(doc, db, cover=None, dismissed=True):
        if _same_booking(other, row):
            return other
    if doc.role != DocumentRole.COVER_LETTER:
        return None
    enclosed = _family_rows(doc, db, cover=False, dismissed=True)
    return next((o for o in enclosed if _repeats_bill(doc, row, o)), None)


def _enclosure_row_twin(
    doc: Document, row: LegalCost | _Probe, db: Session
) -> LegalCost | None:
    """The enclosure's automatic row that already books what the cover letter
    ``doc`` asks for: an equal amount first, else a printed higher one."""
    others = _family_rows(doc, db, cover=False)
    for other in others:
        if _same_booking(other, row):
            return other
    return next((o for o in others if _repeats_bill(doc, row, o)), None)


def _lock_family(doc: Document, db: Session) -> None:
    """Serialise ledger decisions within a family: a cover letter and its
    enclosure are enriched by parallel workers, and each must see the other's
    committed row before deciding whether to book its own."""
    from app.services.family_context import family_root

    root = family_root(doc)
    anchor = root.sub_group_id or doc.sub_group_id
    key = f"sg:{anchor}" if anchor is not None else f"doc:{root.id}"
    advisory_xact_lock(db, COSTS_NS, key)


def _fold_cover_row(
    cover_row: LegalCost,
    kept: LegalCost,
    db: Session,
    *,
    untouched: bool | None = None,
) -> bool:
    """Remove an untouched cover-letter row in favour of ``kept``; offset links
    that pointed at it move to ``kept``. False when the row must stay."""
    if untouched is None:
        untouched = _is_untouched_auto_row(cover_row)
    if cover_row.id == kept.id or not untouched:
        return False
    db.query(LegalCost).filter(LegalCost.offsets_cost_id == cover_row.id).update(
        {LegalCost.offsets_cost_id: kept.id}, synchronize_session="fetch"
    )
    db.delete(cover_row)
    db.flush()
    return True


def _fold_cover_rows(doc: Document, kept: LegalCost, db: Session) -> None:
    """``kept`` belongs to an enclosure: drop the family's cover-letter rows
    that ask for all or part of it (see ``_repeats_bill``)."""
    for cover_row in _family_rows(doc, db, cover=True):
        cover = db.get(Document, cover_row.source_document_id)
        if cover is not None and _repeats_bill(cover, cover_row, kept):
            _fold_cover_row(cover_row, kept, db)


def _ensure_cost_signal(
    doc: Document, cost_delta: dict, db: Session
) -> CostSignal | None:
    """Idempotently materialise a CostSignal row from a non-cost signal.

    Keyed on (source_document_id, signal_type) — re-enrichment updates in place.
    Handles the four orphan kinds: streitwert, cost_ruling, pkh_grant, pkh_denied.
    """
    kind = cost_delta.get("kind", "")
    signal_type = _KIND_TO_SIGNAL_TYPE.get(kind)
    if signal_type is None or not doc.case_id:
        return None

    # Streitwert gates — both must pass for a STREITWERT signal to materialise.
    # (1) Originator gate: only direct court documents are authoritative.
    #     Opposing letters quoting prior rulings and court relays carrying
    #     party submissions are both disqualified.
    # (2) Description gate: the AI sometimes extracts Ordnungsgeld ceilings
    #     (§ 33 FamFG: "Das einzelne Ordnungsgeld kann bis zu 1.000,00 €
    #     betragen") and other "bis zu" statutory maxima as Streitwert.
    #     Reject these by keyword. Defense in depth alongside the prompt
    #     anti-patterns.
    # On rejection from either gate, also erase any stale row from prior runs.
    if signal_type == CostSignalType.STREITWERT:
        is_court_source = (
            doc.originator_type == OriginatorType.COURT and not doc.court_relay
        )
        description = cost_delta.get("description")
        if not is_court_source:
            _erase_streitwert_for_doc(
                doc.id,
                db,
                reason=f"non-court source: originator={doc.originator_type}, "
                f"court_relay={doc.court_relay}",
            )
            return None
        if _looks_like_streitwert_false_positive(description):
            _erase_streitwert_for_doc(
                doc.id,
                db,
                reason="false-positive description",
            )
            return None

    issued_at = doc.issued_date or doc.ingest_date
    if issued_at is not None:
        issued_at = ensure_utc(issued_at)

    amount = cost_delta.get("amount")
    if amount is not None:
        amount = float(amount)

    existing = (
        db.query(CostSignal)
        .filter(
            CostSignal.source_document_id == doc.id,
            CostSignal.signal_type == signal_type,
        )
        .first()
    )
    if existing:
        existing.case_id = doc.case_id
        existing.proceeding_id = doc.proceeding_id
        existing.amount = amount
        existing.allocation = (
            _keep_role_decisions(existing.allocation, cost_delta.get("allocation"))
            if signal_type == CostSignalType.COST_RULING
            else cost_delta.get("allocation")
        )
        existing.description = cost_delta.get("description") or doc.title
        existing.issued_at = issued_at
        db.flush()
        return existing

    row = CostSignal(
        case_id=doc.case_id,
        proceeding_id=doc.proceeding_id,
        source_document_id=doc.id,
        signal_type=signal_type,
        amount=amount,
        allocation=cost_delta.get("allocation"),
        description=cost_delta.get("description") or doc.title,
        issued_at=issued_at,
    )
    db.add(row)
    db.flush()
    return row


def gross_amount(amount_net: float | None, vat_rate: float | None) -> float:
    return round((amount_net or 0) * (1 + (vat_rate or 0)), 2)


def update_cost(db: Session, cost: LegalCost, data: dict) -> None:
    """Apply a user's edit (``PATCH /costs/{id}``, or a confirmed second-opinion
    finding) to a ledger row; the caller commits and recomputes the exposure.

    ``None`` leaves a field alone, except on the nullable ones, where a present
    key clears the value."""
    # A user edit makes the row theirs: automatic dedup never removes it.
    cost.user_edited = True
    if (title := data.get("title")) is not None:
        cost.title = title.strip() or cost.title
    if (category := data.get("category")) is not None:
        cost.category = category
    if (amount_net := data.get("amount_net")) is not None:
        cost.amount_net = amount_net
    if (vat_rate := data.get("vat_rate")) is not None:
        cost.vat_rate = vat_rate
    if amount_net is not None or vat_rate is not None:
        cost.amount_gross = gross_amount(cost.amount_net, cost.vat_rate)
    if (amount_paid := data.get("amount_paid")) is not None:
        cost.amount_paid = amount_paid
    if (amount_reimbursed := data.get("amount_reimbursed")) is not None:
        cost.amount_reimbursed = amount_reimbursed
    if amount_paid is not None or amount_reimbursed is not None:
        _derive_status(cost)
    if (status := data.get("status")) is not None:
        # An explicit status wins over the one derived from the amounts.
        cost.status = status
    if (is_reimbursable := data.get("is_reimbursable")) is not None:
        cost.is_reimbursable = is_reimbursable
    for field in ("streitwert", "gebuehren_faktor", "issued_at", "due_at", "notes"):
        if field in data:
            setattr(cost, field, data[field])
    db.flush()


def remove_cost(db: Session, cost: LegalCost) -> None:
    """Take a row out of the ledger; the caller commits.

    An automatic row is kept with ``dismissed_at`` so re-enrichment of its
    document does not book it again; a manual row is deleted. Offset links that
    point at the row are cleared either way."""
    db.query(LegalCost).filter(LegalCost.offsets_cost_id == cost.id).update(
        {LegalCost.offsets_cost_id: None}, synchronize_session="fetch"
    )
    if cost.auto_created:
        cost.dismissed_at = now_utc()
        db.flush()
    else:
        db.delete(cost)
        db.flush()


def restore_cost(db: Session, cost: LegalCost) -> None:
    """Bring a removed automatic row back; the caller commits."""
    cost.dismissed_at = None
    # Restoring is a user decision: automatic dedup never removes the row.
    cost.user_edited = True
    db.flush()


SETTLED_STATUSES = (CostStatus.BEZAHLT, CostStatus.ERSTATTET)


@dataclass(frozen=True)
class CostDue:
    """An unsettled cost whose due date has passed (``overdue``) or falls
    inside the look-ahead window."""

    cost: LegalCost
    open_amount: float
    overdue: bool


def costs_due(
    costs: Sequence[LegalCost], now: datetime, *, within_days: int = 7
) -> list[CostDue]:
    """Overdue and soon-due costs out of ``costs``, soonest first.

    Shared by the ledger's alert strip and the rail notifications so both
    agree on what "overdue" means: not paid or reimbursed, with a due date
    before ``now``."""
    soon = now + timedelta(days=within_days)
    due: list[CostDue] = []
    for c in costs:
        if c.status in SETTLED_STATUSES or c.due_at is None:
            continue
        if c.due_at > soon:
            continue
        due.append(
            CostDue(
                cost=c,
                open_amount=max((c.amount_gross or 0) - (c.amount_paid or 0), 0.0),
                overdue=c.due_at < now,
            )
        )
    due.sort(key=lambda d: d.cost.due_at or now)
    return due


def _derive_status(cost: LegalCost) -> None:
    """Update cost.status based on paid/reimbursed amounts (in place, no flush)."""
    gross = cost.amount_gross or 0.0
    paid = cost.amount_paid or 0.0
    reimbursed = cost.amount_reimbursed or 0.0
    if gross <= 0:
        return
    if reimbursed >= gross:
        cost.status = CostStatus.ERSTATTET
    elif paid >= gross:
        cost.status = CostStatus.BEZAHLT
    elif paid > 0:
        cost.status = CostStatus.TEILWEISE
    else:
        cost.status = CostStatus.OFFEN


class CostSummary:
    def __init__(self, costs: list[LegalCost]):
        self.costs = costs
        self._calculate_totals()

    def _calculate_totals(self):
        self.total_gross = sum(c.amount_gross or 0 for c in self.costs)
        self.total_paid = sum(c.amount_paid or 0 for c in self.costs)
        self.total_reimbursed = sum(c.amount_reimbursed or 0 for c in self.costs)
        self.total_outstanding = sum(
            (c.amount_gross or 0) - (c.amount_paid or 0)
            for c in self.costs
            if c.status not in (CostStatus.BEZAHLT, CostStatus.ERSTATTET)
        )
        self.total_reimbursable = sum(
            (c.amount_gross or 0) - (c.amount_reimbursed or 0)
            for c in self.costs
            if c.is_reimbursable and c.status != CostStatus.ERSTATTET
        )

    def to_dict(self) -> dict:
        return {
            "total_gross": self.total_gross,
            "total_paid": self.total_paid,
            "total_reimbursed": self.total_reimbursed,
            "total_outstanding": self.total_outstanding,
            "total_reimbursable": self.total_reimbursable,
        }


class CostService:
    """Service layer for LegalCost operations."""

    def __init__(self, db: Session):
        self.db = db
        self.cost_repo = LegalCostRepository(db)

    def get_costs_by_case(self, case_id: str) -> Sequence[LegalCost]:
        """Get all costs for a case."""
        return self.cost_repo.get_by_case(case_id)

    def get_cost_summary(self, case_id: str) -> CostSummary:
        """Get cost summary for a case."""
        costs = self.get_costs_by_case(case_id)
        return CostSummary(list(costs))

    def get_costs_by_status(self, status: CostStatus) -> Sequence[LegalCost]:
        """Get costs by payment status."""
        return self.cost_repo.get_by_status(status)

    def create_cost(
        self,
        case_id: str,
        category: CostCategory,
        title: str,
        amount_net: float,
        amount_gross: float,
        status: CostStatus = CostStatus.OFFEN,
        **kwargs,
    ) -> LegalCost:
        """Create a new cost."""
        return self.cost_repo.create_cost(
            case_id=case_id,
            category=category,
            title=title,
            amount_net=amount_net,
            amount_gross=amount_gross,
            status=status,
            **kwargs,
        )

    def update_cost_status(
        self, cost_id: int, status: CostStatus, paid_at: datetime | None = None
    ) -> LegalCost | None:
        """Update cost payment status."""
        cost = self.cost_repo.update_status(cost_id, status, paid_at)
        if cost is not None:
            cost.user_edited = True  # a user decision: dedup never removes it
        return cost

    def mark_as_paid(self, cost_id: int) -> LegalCost | None:
        """Mark cost as paid in full and stamp the paid amount on the row.

        Updating the status alone leaves ``amount_paid`` at zero, which
        causes the PAID / OUTSTANDING KPIs to disagree with the row's BEZAHLT
        badge. Setting both fields keeps the headline numbers in sync.
        """
        cost = self.cost_repo.get(cost_id)
        if not cost:
            return None
        cost.amount_paid = cost.amount_gross or 0.0
        cost.user_edited = True
        cost.status = CostStatus.BEZAHLT
        cost.paid_at = now_utc()
        self.db.flush()
        self.db.refresh(cost)
        return cost

    def mark_as_reimbursed(self, cost_id: int, amount: float) -> LegalCost | None:
        """Mark cost as reimbursed."""
        cost = self.cost_repo.get(cost_id)
        if cost:
            cost.amount_reimbursed = amount
            cost.user_edited = True
            cost.status = CostStatus.ERSTATTET
            self.db.flush()
            self.db.refresh(cost)
        return cost

    def mark_as_unpaid(self, cost_id: int) -> LegalCost | None:
        """Reverse a mark-paid: clear amount_paid + paid_at and re-derive status
        from the remaining amounts. If the row was partially reimbursed before
        being paid, status falls back to TEILWEISE / ERSTATTET accordingly."""
        cost = self.cost_repo.get(cost_id)
        if not cost:
            return None
        cost.amount_paid = 0.0
        cost.paid_at = None
        cost.user_edited = True
        _derive_status(cost)
        self.db.flush()
        self.db.refresh(cost)
        return cost

    def mark_as_unreimbursed(self, cost_id: int) -> LegalCost | None:
        """Reverse a mark-reimbursed: clear amount_reimbursed and re-derive
        status. If the row was also paid, it falls back to BEZAHLT; otherwise
        OFFEN / TEILWEISE as appropriate."""
        cost = self.cost_repo.get(cost_id)
        if not cost:
            return None
        cost.amount_reimbursed = 0.0
        cost.user_edited = True
        _derive_status(cost)
        self.db.flush()
        self.db.refresh(cost)
        return cost

    def update_amounts_and_derive_status(
        self,
        cost_id: int,
        amount_paid: float | None = None,
        amount_reimbursed: float | None = None,
    ) -> LegalCost | None:
        """Update paid/reimbursed amounts and auto-derive status."""
        cost = self.cost_repo.get(cost_id)
        if not cost:
            return None
        if amount_paid is not None:
            cost.amount_paid = amount_paid
        if amount_reimbursed is not None:
            cost.amount_reimbursed = amount_reimbursed
        cost.user_edited = True
        _derive_status(cost)
        self.db.flush()
        self.db.refresh(cost)
        return cost


def set_client_role(db: Session, signal: CostSignal, role: str) -> None:
    """Who won the cost ruling, from the client's side (``winner``/``loser``, or
    ``unset``); overrides any auto-detect and recomputes the case exposure.
    Commits. Access checks are the caller's job."""
    from app.services.case_service import recompute_total_cost_exposure

    allocation = dict(signal.allocation or {})
    if role == "unset":
        allocation.pop("client_role", None)
    else:
        allocation["client_role"] = role
    # A manual choice supersedes any prior auto-detect, so drop its markers.
    allocation.pop("auto_detected", None)
    allocation.pop("rationale", None)
    # The user's decision, "unset" included: neither re-enrichment nor the
    # automatic detection touches it (an absent role alone could not tell
    # "unset by the user" from "never determined").
    allocation[ROLE_USER_SET] = True
    signal.allocation = allocation
    db.commit()
    if signal.case_id:
        recompute_total_cost_exposure(signal.case_id, db)


def save_detected_allocation(
    db: Session,
    signal: CostSignal,
    allocation: dict,
    *,
    only_if_undetermined: bool = False,
) -> bool:
    """Store an allocation the cost-ruling sider produced and recompute the case
    exposure. Commits. With ``only_if_undetermined`` the row is locked and
    re-read first, and nothing is written when a role was decided meanwhile
    (returns False)."""
    from app.services.case_service import recompute_total_cost_exposure

    if only_if_undetermined:
        db.refresh(signal, with_for_update=True)
        if not needs_role_detection(signal.allocation):
            db.rollback()
            return False
    signal.allocation = allocation
    db.commit()
    if signal.case_id:
        recompute_total_cost_exposure(signal.case_id, db)
    return True


def needs_role_detection(allocation: dict | None) -> bool:
    """True for a ruling whose winning side was never determined: it names a
    loser (or is empty), carries no ``client_role``, is not ``each_own`` and
    no user has decided it."""
    alloc = allocation or {}
    if alloc.get(ROLE_USER_SET) or alloc.get("client_role") or alloc.get("each_own"):
        return False
    return not alloc or "loser" in alloc


_ROLE_SHAPE_KEYS = ("loser", "each_own", "own", "opposing")


def has_single_winner(allocation: dict | None) -> bool:
    """True for a ruling one side wins: it names a loser, or no shape at all (it
    is empty, or only carries a role), as opposed to an explicit
    ``own``/``opposing`` split or ``each_own``."""
    alloc = allocation or {}
    if alloc.get("each_own") or alloc.get("client_role") in ("shared", "each_own"):
        return False
    return "loser" in alloc or not any(key in alloc for key in _ROLE_SHAPE_KEYS)


def _keep_role_decisions(old: dict | None, new: dict | None) -> dict | None:
    """Carry what was decided about a ruling's winning side over a re-enrichment.

    A user's decision (a role, or none) always wins. Any other stored role
    (detected by the sider, or set before the marker existed) stays unless the
    enricher states a role itself. The shape that gives the role its meaning
    (``loser``/``each_own``/``own``/``opposing``) is carried with it, so the
    role stays effective even when the new allocation is empty."""
    old = old or {}
    new = new or {}
    user_set = bool(old.get(ROLE_USER_SET))
    role = old.get("client_role")
    if not user_set and (not role or new.get("client_role") or new.get("each_own")):
        return new or None

    source = old if any(k in old for k in _ROLE_SHAPE_KEYS) else new
    merged = {k: source[k] for k in _ROLE_SHAPE_KEYS if k in source}
    if role:
        merged["client_role"] = role
    if user_set:
        merged[ROLE_USER_SET] = True
    else:
        for key in ("auto_detected", "rationale"):
            if key in old:
                merged[key] = old[key]
    return merged
