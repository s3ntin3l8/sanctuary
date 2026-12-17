"""5a — Case-level AI brief: posture, pressure_points, next_move."""

import logging
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session, defer

from app.core.safe_error import describe_exception
from app.models.database import Case, Document
from app.models.enums import (
    BriefState,
    CaseStatus,
    OriginatorType,
)
from app.services.ai_config import get_chat_config
from app.services.intelligence._ai_call import call_json_ai
from app.services.intelligence._court_identity import (
    is_court_name,
    is_third_party_default_name,
)
from app.services.intelligence.ai_options import STAGE_OPTIONS
from app.services.intelligence.brief_inputs import brief_inputs_hash
from app.services.intelligence.chronology_context import format_chronology_for_case
from app.services.intelligence.claim_context import (
    format_claims_for_case,
    format_entities_for_case,
)
from app.services.intelligence.prompts import CASE_BRIEF_SYSTEM, PROMPT_VERSION
from app.services.intelligence.reaction_context import format_reactions_for_case
from app.services.intelligence.schemas import CaseBrief
from app.services.normalization import party_name_keys
from app.services.timezone_service import local_date_or, local_date_str

logger = logging.getLogger(__name__)

_TRIAGE = "_TRIAGE"


def _normalize_originator(name: str, canonical_names: set[str]) -> str:
    """Normalize an attributed_originator string for consistent party grouping.

    Two transformations, both conservative:
    1. Comma reversal: "Liu, Yingying" → "Yingying Liu" (single-token surname before comma).
    2. Sub-unit collapse: "Landratsamt X, Amt Y" → "Landratsamt X" only when the
       prefix "Landratsamt X" already exists as a distinct originator in this case.
    """
    # Comma reversal: "Nachname, Vorname" → "Vorname Nachname"
    if "," in name:
        parts = [p.strip() for p in name.split(",", 1)]
        if len(parts) == 2 and parts[0] and " " not in parts[0]:
            name = f"{parts[1]} {parts[0]}"

    # Sub-unit collapse: only when the parent is already a known canonical name
    if ", " in name:
        prefix = name.split(", ", 1)[0]
        if prefix in canonical_names:
            name = prefix

    return name


def _canonical_name(
    name: str,
    own_self: str,
    own_parties: list[str],
    opposing_parties: list[str],
) -> str:
    """Return the canonical form of name if it matches a known party, else name itself.

    Handles both "Vorname Nachname" and "Nachname Vorname" orderings so that
    "Liu Yingying" and "Yingying Liu" both resolve to the canonical form stored
    in settings (whichever ordering the user used).
    """
    all_known: list[str] = [n for n in [own_self] + own_parties + opposing_parties if n]

    name_cf = name.casefold()
    for canonical in all_known:
        if canonical.casefold() == name_cf:
            return canonical
        parts = canonical.split()
        if len(parts) == 2:
            reversed_form = f"{parts[1]} {parts[0]}"
            if reversed_form.casefold() == name_cf:
                return canonical
    return name


def _merge_name_variants(
    role_counts: dict[str, dict[str, int]], configured: set[str]
) -> dict[str, dict[str, int]]:
    """Fold spellings of one name (another token order) into a single entry.

    Names sharing a `party_name_keys` key are the same party: the counts and
    role votes add up, and the shown spelling is the configured one, else the
    one with the most documents (first seen on a tie). People who share only a
    surname have no key in common and stay apart.
    """
    names = list(role_counts)
    parent = {n: n for n in names}

    def find(n: str) -> str:
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    owner_of_key: dict[str, str] = {}
    for n in names:
        for key in party_name_keys(n):
            if key in owner_of_key:
                parent[find(n)] = find(owner_of_key[key])
            else:
                owner_of_key[key] = n

    groups: dict[str, list[str]] = defaultdict(list)
    for n in names:
        groups[find(n)].append(n)

    merged: dict[str, dict[str, int]] = {}
    for members in groups.values():
        shown = next((n for n in members if n in configured), None)
        if shown is None:
            shown = max(members, key=lambda n: sum(role_counts[n].values()))
        votes: dict[str, int] = defaultdict(int)
        for n in members:
            for role, count in role_counts[n].items():
                votes[role] += count
        merged[shown] = votes
    return merged


def _compute_parties(
    docs: list,
    own_self: str = "",
    own_parties: list[str] | None = None,
    opposing_parties: list[str] | None = None,
) -> list[dict]:
    """Aggregate attributed originators from documents into sorted party list.

    Groups by name only — a party has one stable role within a case.
    When a name appears with multiple roles (e.g. COURT on a cover letter
    and OPPOSING on its enclosures), the most frequent non-COURT role wins.

    own_self / own_parties / opposing_parties canonicalise name variants and
    ensure the user's own name appears even when no document has originator_type=OWN.

    Pure function — never calls db.commit().
    """
    own_self = (own_self or "").strip()
    own_parties = own_parties or []
    opposing_parties = opposing_parties or []

    # First pass: collect raw names to enable sub-unit collapse in normalization.
    raw_names = {doc.attributed_originator for doc in docs if doc.attributed_originator}

    role_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for doc in docs:
        if doc.attributed_originator is None:
            continue
        name = _normalize_originator(doc.attributed_originator, raw_names)
        name = _canonical_name(name, own_self, own_parties, opposing_parties)
        role_counts[name][str(doc.originator_type)] += 1

    role_counts = _merge_name_variants(
        role_counts, {n for n in [own_self, *own_parties, *opposing_parties] if n}
    )

    result: list[dict[str, Any]] = []
    court_role_key = str(OriginatorType.COURT)
    third_party_role_key = str(OriginatorType.THIRD_PARTY)
    for name, counts in role_counts.items():
        total = sum(counts.values())
        # Courts don't switch sides. When the NAME itself identifies the
        # entity as a German court (Amtsgericht, OLG, Verwaltungsgericht,
        # etc.), lock role to COURT — no amount of misclassified docs can
        # flip OLG München into an opposing party. For non-court names,
        # keep the original "discount COURT" heuristic: party documents
        # that misfire as COURT (court Rubrum header) should resolve to
        # the more frequent party role — this is the a73cdcf intent.
        #
        # Round 7: parallel lock for the third_party defaults the metadata
        # system prompt enumerates (Landesjustizkasse, Verfahrensbeistand,
        # banks, notaries, …). Without this, a single misclassified doc
        # (e.g. doc 7 Landesjustizkasse Bamberg voted opposing) propagates
        # into `case.parties` and then feeds back to Phase 1 metadata as
        # "authoritative" via the Known Party Identity block — the prompt
        # rule never wins. Locking here breaks the feedback loop.
        if is_court_name(name):
            canonical_role = court_role_key
        elif is_third_party_default_name(name):
            canonical_role = third_party_role_key
        else:
            non_court = {r: c for r, c in counts.items() if r != court_role_key}
            best_pool = non_court if non_court else counts
            canonical_role = max(best_pool, key=lambda r: best_pool[r])
        result.append(
            {
                "name": name,
                "role": canonical_role,
                "document_count": total,
            }
        )

    # Ensure the user's own self appears in the party list even when no document
    # carries them as attributed_originator (common when all correspondence arrives
    # through their lawyer).
    if own_self and not any(p["name"] == own_self for p in result):
        result.append(
            {
                "name": own_self,
                "role": str(OriginatorType.OWN),
                "document_count": 0,
            }
        )

    result.sort(key=lambda x: x["document_count"], reverse=True)
    return result


def _apply_brief(case: Case, result: dict, db: Session) -> None:
    """Write AI brief results to the case object (caller commits).

    Applies detected_status to case.status when it changed, cascading
    closure to proceedings when the new status is CLOSED. Mirrors the
    cascade in the PATCH /cases/{case_id} handler.

    Never calls db.commit() — the caller owns the transaction.
    """
    posture = str(result.get("posture", ""))

    pressure_raw = result.get("pressure_points") or []
    pressure_points = [p for p in pressure_raw if isinstance(p, str)]

    next_move = str(result.get("next_move", ""))

    detected_status_raw = result.get("detected_status")
    status_rationale = str(result.get("status_rationale", ""))

    new_status: CaseStatus | None = None
    if detected_status_raw:
        try:
            new_status = CaseStatus(detected_status_raw)
        except ValueError:
            logger.warning(
                f"Case {case.id}: invalid detected_status {detected_status_raw!r}, keeping {case.status}"
            )

    if new_status and new_status != case.status:
        if new_status == CaseStatus.CLOSED:
            # Do NOT close silently — raise a pending suggestion for user confirmation.
            logger.info(
                f"Case {case.id}: AI suggests CLOSED ({status_rationale}) → pending_close=True"
            )
            case.pending_close = True
        else:
            logger.info(
                f"Case {case.id}: status {case.status} → {new_status} ({status_rationale})"
            )
            case.status = new_status

    case.ai_brief = {
        "posture": posture,
        "pressure_points": pressure_points,
        "next_move": next_move,
        "detected_status": str(case.status),
        "status_rationale": status_rationale,
        "close_suggestion_rationale": status_rationale if case.pending_close else "",
    }
    case.ai_brief_updated_at = datetime.now(UTC)
    case.brief_state = BriefState.IDLE
    case.brief_error = None


def _mark_processing(case_id: str, db: Session) -> None:
    """Flag the brief as regenerating and commit; the last good brief stays."""
    case = db.query(Case).filter(Case.id == case_id).first()
    if case:
        case.brief_state = BriefState.PROCESSING
        case.brief_error = None
        db.commit()


def _call_brief_sync(
    case: Case,
    docs: list,
    reactions_context: str,
    chronology_context: str = "",
    claims_context: str = "",
    entities_context: str = "",
    party_block: str = "",
    model: str = "",
    db=None,
) -> dict:
    """Synchronous AI call to generate the case brief."""

    def _as_utc(dt: datetime | None) -> datetime:
        if dt is None:
            return datetime.min.replace(tzinfo=UTC)
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)

    proceedings = sorted(case.proceedings, key=lambda p: _as_utc(p.started_at))
    proc_lines = [
        f"- {p.court_level} ({p.status})"
        + (f" — ended {local_date_str(p.ended_at)}" if p.ended_at else "")
        for p in proceedings
    ] or ["None"]

    from app.services.intelligence.prompts import sanitize_oneline

    doc_lines = chr(10).join(
        f"- [{d.significance_tier}/{d.document_type}] "
        f"{sanitize_oneline(d.title, 120) or 'Untitled'} "
        f"({local_date_or(d.issued_date)}) — by "
        f"{sanitize_oneline(d.attributed_originator, 100) or 'unknown'} "
        f"({d.originator_type})\n"
        f"  Summary: {sanitize_oneline((d.ai_summary or {}).get('legal_significance', 'N/A'), 400)}"
        for d in docs
    )

    prompt = f"""{(party_block + chr(10) + chr(10)) if party_block else ""}Case: {sanitize_oneline(case.title, 200)} ({case.id}) — current_status: {case.status}
Cost exposure: {case.total_cost_exposure or 0} cents

Proceedings:
{chr(10).join(proc_lines)}

Documents ({len(docs)}):
{doc_lines}

{("\n" + chronology_context) if chronology_context else ""}
{("\n" + claims_context) if claims_context else ""}
{("\n" + entities_context) if entities_context else ""}
{("\n" + reactions_context) if reactions_context else ""}"""

    result = call_json_ai(
        system_prompt=CASE_BRIEF_SYSTEM,
        user_prompt=prompt,
        options=STAGE_OPTIONS["case_brief"],
        debug_label=f"case_{case.id}_brief",
        schema=CaseBrief,
        model=model or None,
        db=db,
        case_id=case.id,
        two_pass=True,
    )
    return result.model_dump()


def generate(case_id: str) -> None:
    """Run AI case brief generation for a single case."""
    from app.config import SessionLocal

    if case_id == _TRIAGE:
        logger.info("Skipping case brief generation for _TRIAGE")
        return

    db: Session = SessionLocal()
    try:
        cfg = get_chat_config(db)
        from app.services.ai_provider import chat_provider

        chat_provider.reload_from_db(db)
        case = db.query(Case).filter(Case.id == case_id).first()
        if not case:
            raise ValueError(f"Case {case_id} not found")

        _mark_processing(case_id, db)

        # Re-query case after commit (expire_on_commit=True means attributes are stale)
        case = db.query(Case).filter(Case.id == case_id).first()
        if not case:
            raise ValueError(f"Case {case_id} not found after marking processing")

        docs = (
            db.query(Document)
            .options(
                defer(Document.content),
            )
            .filter(Document.case_id == case_id)
            .order_by(Document.issued_date.asc())
            .all()
        )

        # The brief already lists every document, so keep its chronology tighter.
        chronology_context = format_chronology_for_case(db, case_id, max_events=40)
        reactions_context = format_reactions_for_case(db, case_id)
        claims_context = format_claims_for_case(db, case_id)
        entities_context = format_entities_for_case(db, case_id)
        from app.services.user_settings_service import get_party_identity

        party_identity = get_party_identity(db)
        own_self: str = party_identity.get("own_self", "")
        own_parties: list[str] = party_identity.get("own_parties", [])
        # Load per-case opposing parties (may be empty before first brief)
        case_opposing: list[str] = case.opposing_parties or []

        from app.services.case_service import get_case_opposing_parties
        from app.services.intelligence._party_context import format_party_context
        from app.services.intelligence.prompts import sanitize_oneline

        def _clean(names: list[str]) -> list[str]:
            return [c for c in (sanitize_oneline(n, 150) for n in names) if c]

        party_block = format_party_context(
            own_self=sanitize_oneline(own_self, 150),
            own_parties=_clean(own_parties),
            opposing_parties=_clean(get_case_opposing_parties(case.id, db)),
            purpose="brief",
        )

        # Fingerprint the inputs as read now: a change while the call runs
        # leaves the new brief stale, as it should.
        inputs_hash = brief_inputs_hash(db, case)

        try:
            result = _call_brief_sync(
                case,
                docs,
                reactions_context,
                chronology_context=chronology_context,
                claims_context=claims_context,
                entities_context=entities_context,
                party_block=party_block,
                model=cfg.summary_model,
                db=db,
            )
            _apply_brief(case, result, db)
            case.ai_brief_model = cfg.summary_model or None
            case.ai_brief_prompt_version = PROMPT_VERSION
            case.ai_brief_inputs_hash = inputs_hash

            parties = _compute_parties(
                docs,
                own_self=own_self,
                own_parties=own_parties,
                opposing_parties=case_opposing,
            )
            case.parties = parties

            # Pending second opinions on the old brief no longer apply.
            from app.services.ai_review_service import mark_stale

            mark_stale(db, case_id=case_id)

            logger.info(f"Case {case_id} brief generated successfully")
        except Exception as e:
            logger.error(
                f"Case {case_id} brief generation failed: {describe_exception(e)}",
                exc_info=True,
            )
            db.rollback()
            raise

        db.commit()
    finally:
        db.close()


def mark_brief_failed(case_id: str, error: str) -> None:
    """Record a terminal brief-generation failure so the UI doesn't show a
    stuck "processing" state forever (set by _mark_processing above).

    generate() used to write this itself and swallow the exception, which
    meant the task's own retry logic (httpx.ReadTimeout gets one retry,
    other exceptions retry with backoff up to max_retries) never actually
    ran — generate() never raised, so those except clauses were dead code.
    generate() now re-raises on failure; the task calls this only on its own
    terminal-failure branches (retries exhausted), once it actually knows
    this was the last attempt.
    """
    # Local import, not the module-level one generate() uses above: a
    # module-level `from app.config import SessionLocal` binds once at
    # whatever time this module first gets imported — which can happen
    # during pytest collection, before the test harness's session-scoped
    # fixture repoints app.config.SessionLocal at the test database. Same
    # class of bug found and fixed in gmail_sync.py (PR1) and
    # analyze_batch.py (PR2's acceptance test) — this one surfaced when a
    # new test exercised this function directly for the first time.
    from app.config import SessionLocal

    db = SessionLocal()
    try:
        case = db.query(Case).filter(Case.id == case_id).first()
        if case:
            case.brief_state = BriefState.FAILED
            case.brief_error = error
            db.commit()
    finally:
        db.close()
