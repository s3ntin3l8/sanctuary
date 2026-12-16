"""4a — Per-document AI enrichment: significance_tier, document_type, key_passages, cost_delta."""

import hashlib
import logging
from datetime import UTC, datetime
from typing import cast

from sqlalchemy.orm import Session

from app.core.safe_error import describe_exception
from app.models.database import Document, IngestBatch
from app.models.enums import (
    DocumentRole,
    DocumentType,
    OriginatorType,
    SignificanceTier,
)
from app.models.schemas import (
    AISummarySchema,
    CostDeltaKind,
    CostDeltaSchema,
    KeyPassageSchema,
)
from app.services import family_context
from app.services.ai_config import get_chat_config
from app.services.ai_summary import ContentWindow, content_windows
from app.services.content_text import condense_image_descriptions
from app.services.intelligence._ai_call import call_json_ai
from app.services.intelligence._party_context import format_party_context
from app.services.intelligence.ai_options import STAGE_OPTIONS
from app.services.intelligence.content_gate import is_content_ai_ready
from app.services.intelligence.prompts import DOCUMENT_ENRICHER_SYSTEM
from app.services.intelligence.reaction_context import format_reactions_for_document
from app.services.intelligence.schemas import DocumentEnrichment
from app.services.text_offsets import find_text_offsets
from app.services.timezone_service import local_date_str

logger = logging.getLogger(__name__)

VALID_SIGNIFICANCE_TIERS = {e.value for e in SignificanceTier}
VALID_DOCUMENT_TYPES = {e.value for e in DocumentType}
VALID_PASSAGE_KINDS = {
    "ruling",
    "holding",
    "deadline",
    "finding",
    "concession",
    "neutral",
}
VALID_COST_DIRECTIONS = {"incoming", "outgoing", "ruling", "none"}

# Placeholder values the AI occasionally emits when it has no real answer.
# Any management_summary field matching these is treated as missing.
_PLACEHOLDER_VALUES = frozenset({"...", "…", "tbd", "n/a", "none", ""})


def _is_placeholder(s: str | None) -> bool:
    """Return True if `s` is a known AI placeholder rather than real content."""
    return not s or s.strip().lower() in _PLACEHOLDER_VALUES or len(s.strip()) < 4


# Key passages of each part that the summary reduction sees: enough to anchor the
# summary without handing it the whole passage list.
_REDUCE_PASSAGES_PER_PART = 3

# What a court relay may still set: its own instruction to the user's side.
_RELAY_ACTION_TYPES = {"response_required", "deadline", "filing_required", "court_date"}

THREAD_OPEN_TYPES = {
    DocumentType.STATEMENT,
    DocumentType.MOTION,
    DocumentType.REPORT,
    DocumentType.CORRESPONDENCE,
}


def _call_enricher_sync(
    doc: Document,
    model: str = "",
    reactions_block: str = "",
    party_context: str = "",
    filing_context: str = "",
) -> dict:
    """Synchronous AI calls to enrich a single document. No DB session held.

    A document that fits one window is enriched in one call. A longer one is
    read window by window; the first window (letterhead, Lead Document) decides
    title, type, tier and the relay flag, every window contributes key passages,
    action items and cost signals, and one more call writes the summary from
    what each part found.
    """
    batch_context = ""
    if doc.role == DocumentRole.COVER_LETTER:
        batch_context = (
            "\nBatch context: This document is flagged as a cover letter (Begleitschreiben/"
            "Schreiben). If it is a pure relay, title it as such. If it contains "
            "substantive primary content (like a Motion/Antrag) that just happens "
            "to have attachments, prioritize the substantive content for the title. "
            "Keep document_type as 'relay' and significance_tier as 'administrative' "
            "unless you are certain this is NOT a relay at all."
        )
    elif doc.role == DocumentRole.ENCLOSURE and doc.attributed_originator:
        batch_context = f"\nBatch context: This document was enclosed in a cover letter. True originator: {doc.attributed_originator}"

    dates_context = ""
    if doc.received_date:
        dates_context += f"\nReceived date: {local_date_str(doc.received_date)}"

    # What the METADATA stage settled (read from the doc now, so BATCH_ANALYSIS
    # overrides are included). Handing these over keeps ENRICH from re-deriving
    # them and disagreeing with METADATA.
    settled_lines = []
    if doc.sender:
        settled_lines.append(f"Sender: {doc.sender}")
    if doc.originator_type and doc.originator_type != OriginatorType.UNKNOWN:
        settled_lines.append(f"Originator type: {doc.originator_type.value}")
    if doc.issued_date:
        settled_lines.append(f"Issued date: {local_date_str(doc.issued_date)}")
    settled_context = (
        "\n\nSettled by metadata stage (authoritative — do not re-derive):\n"
        + "\n".join(settled_lines)
        if settled_lines
        else ""
    )

    party_block = (party_context + "\n\n") if party_context else ""
    filing_block = (filing_context + "\n") if filing_context else ""

    from app.services.intelligence.prompts import fence

    def enrich_window(window: ContentWindow) -> dict:
        part_note = (
            window.note(
                "Report the key passages, action items and cost signals found in "
                "THIS part. Title, type and significance are decided from the "
                "first part, so keep them as the document opens."
            )
            if window.index > 1
            else window.note(
                "Later parts are read separately; judge the document by how it opens."
            )
        )
        prompt = (
            f"{party_block}{filing_block}{batch_context}{dates_context}{settled_context}"
            f"{reactions_block}\n\n{part_note}{fence(window.text, 'document')}"
        ).lstrip("\n")
        result = call_json_ai(
            system_prompt=DOCUMENT_ENRICHER_SYSTEM,
            user_prompt=prompt,
            options=STAGE_OPTIONS["enrich"],
            debug_label=f"doc_{doc.id}_enricher"
            + (f"-w{window.index}" if window.is_part else ""),
            schema=DocumentEnrichment,
            model=model or None,
            ingest_batch_id=doc.ingest_batch_id,
            case_id=doc.case_id,
            two_pass=True,
            # Per-doc stage: suppress the case-narrative preamble. The enricher was
            # the worst offender — doc 44 (ICBC bank cert about Teilungsversteigerung)
            # got `required_action="File as supporting evidence in custody
            # proceedings"` because the preamble framed everything as custody.
            include_user_context=False,
        )
        part = result.model_dump()
        # The text is usable (``enrich`` checked), so an answer naming neither
        # tier nor type is no result. Raised before anything is written.
        if (
            window.index == 1
            and not part.get("significance_tier")
            and not part.get("document_type")
        ):
            raise ValueError(
                "Enrichment returned neither a significance tier nor a document "
                "type; nothing was written"
            )
        return part

    windows = content_windows(doc)
    parts = [enrich_window(w) for w in windows]
    if len(parts) == 1:
        return parts[0]
    merged = _merge_parts(parts)
    summary = _reduce_summary(doc, merged, parts, windows, model)
    if summary is not None:
        merged["management_summary"] = summary
    return merged


def _merge_parts(parts: list[dict]) -> dict:
    """One enrichment from the per-window ones.

    The first window is the Lead Document (see DOCUMENT_ENRICHER_SYSTEM), so its
    title, type, tier, date and relay flag stand. Passages, action items and the
    cost signal are collected from every window.
    """
    merged = dict(parts[0])
    passages: list[dict] = []
    seen_passages: set[str] = set()
    items: list[dict] = []
    seen_items: set[tuple] = set()
    for part in parts:
        for passage in part.get("key_passages") or []:
            key = " ".join((passage.get("text") or "").lower().split())[:80]
            if key and key not in seen_passages:
                seen_passages.add(key)
                passages.append(passage)
        for item in part.get("action_items") or []:
            item_key = ((item.get("title") or "").lower(), item.get("due_date"))
            if item_key not in seen_items:
                seen_items.add(item_key)
                items.append(item)
    merged["key_passages"] = passages
    merged["action_items"] = items
    if not merged.get("cost_delta"):
        merged["cost_delta"] = next(
            (p["cost_delta"] for p in parts[1:] if p.get("cost_delta")), None
        )
    return merged


def _reduce_summary(
    doc: Document,
    merged: dict,
    parts: list[dict],
    windows: list[ContentWindow],
    model: str,
) -> dict | None:
    """The management summary of a document read in parts, from what each part found.

    None when the call fails: the first part's summary then stands.
    """
    from app.services.intelligence.prompts import (
        ENRICH_SUMMARY_REDUCE_SYSTEM,
        fence,
        sanitize_oneline,
    )
    from app.services.intelligence.schemas import SummaryReduction

    lines = [
        f"DOCUMENT TITLE: {sanitize_oneline(merged.get('title') or doc.title, 200)}",
        f"DOCUMENT TYPE: {merged.get('document_type') or 'unknown'}",
        "",
    ]
    for window, part in zip(windows, parts, strict=True):
        pages = (
            f" (pages {window.first_page}-{window.last_page})"
            if window.first_page is not None
            else ""
        )
        summary = part.get("management_summary") or {}
        lines.append(f"PART {window.index} of {window.total}{pages}:")
        for label, key in (
            ("legal significance", "legal_significance"),
            ("required action", "required_action"),
            ("financial impact", "financial_impact"),
        ):
            if not _is_placeholder(summary.get(key)):
                lines.append(f"- {label}: {summary[key]}")
        for passage in (part.get("key_passages") or [])[:_REDUCE_PASSAGES_PER_PART]:
            lines.append(f"- key passage: {(passage.get('text') or '')[:200]}")
        lines.append("")
    try:
        result = call_json_ai(
            system_prompt=ENRICH_SUMMARY_REDUCE_SYSTEM,
            user_prompt=fence("\n".join(lines), "part_findings"),
            options=STAGE_OPTIONS["enrich"],
            debug_label=f"doc_{doc.id}_enricherreduce",
            schema=SummaryReduction,
            model=model or None,
            ingest_batch_id=doc.ingest_batch_id,
            case_id=doc.case_id,
            two_pass=False,
            include_user_context=False,
        )
    except Exception as exc:
        logger.warning(
            "Doc %d: summary reduction failed: %s", doc.id, describe_exception(exc)
        )
        return None
    return result.model_dump()


def _repair_passage_offsets(doc: Document, passage_dict: dict) -> dict:
    """Locate the passage text inside ``doc.content`` and stamp offsets on it.

    See :func:`app.services.text_offsets.find_text_offsets` for the matching
    cascade. Sets ``start_offset/end_offset`` to ``None`` when all passes fail.
    """
    text = passage_dict.get("text", "")
    offsets = find_text_offsets(doc.content or "", text)
    if offsets:
        passage_dict["start_offset"] = offsets[0]
        passage_dict["end_offset"] = offsets[1]
    else:
        passage_dict["start_offset"] = None
        passage_dict["end_offset"] = None
        logger.debug(f"Doc {doc.id}: passage text not located, no offset")
    return passage_dict


def _apply_enrichment(doc: Document, result: dict, db=None) -> None:
    """Write AI enrichment results to the document (caller commits)."""
    from app.services.intelligence._court_identity import reconcile_ai_fields

    # Resolve self-contradictions in the AI output before writing any fields.
    # In particular: court_relay=true requires a court sender; MOTION/STATEMENT
    # doc types cannot have originator=court. Mutates `result` in place.
    reconcile_ai_fields(doc, result)

    # title — only overwrite when AI returns a clean, non-empty title
    user_set = {
        key
        for key, val in (doc.extraction_confidence or {}).items()
        if val == "user_set"
    }
    ai_title = (result.get("title") or "").strip()
    if ai_title and len(ai_title) <= 255 and "title" not in user_set:
        doc.title = ai_title
        doc.extraction_confidence = {
            **(doc.extraction_confidence or {}),
            "title": "high",
        }

    # issued_date — parse ISO date from document content (skip if already set by METADATA)
    # Confidence is tracked in METADATA; ENRICH does not override it.
    if not doc.issued_date:
        issued_date_str = (result.get("issued_date") or "").strip()
        if issued_date_str:
            try:
                parsed = datetime.strptime(issued_date_str[:10], "%Y-%m-%d").replace(
                    tzinfo=UTC
                )
                doc.issued_date = parsed
            except ValueError, TypeError:
                pass

    # significance_tier
    tier_raw = (result.get("significance_tier") or "").lower()
    if tier_raw in VALID_SIGNIFICANCE_TIERS and "significance_tier" not in user_set:
        doc.significance_tier = SignificanceTier(tier_raw)

    # document_type
    dtype_raw = (result.get("document_type") or "").lower()
    if dtype_raw in VALID_DOCUMENT_TYPES and "document_type" not in user_set:
        doc.document_type = DocumentType(dtype_raw)

    # thread_open — derived from document_type, not AI-set
    if doc.document_type in THREAD_OPEN_TYPES:
        doc.thread_open = True

    # key_passages — validate schema, stamp kind fallback, repair offsets
    passages = result.get("key_passages")
    if isinstance(passages, list):
        validated = []
        for p in passages:
            if isinstance(p, dict) and p.get("text"):
                try:
                    passage_dict = KeyPassageSchema(**p).model_dump()
                    kind_raw = (passage_dict.get("kind") or "").strip().lower()
                    passage_dict["kind"] = (
                        kind_raw if kind_raw in VALID_PASSAGE_KINDS else "neutral"
                    )
                    if not passage_dict.get("id"):
                        text = passage_dict["text"]
                        passage_dict["id"] = hashlib.sha1(
                            f"{text}|{passage_dict['kind']}".encode()
                        ).hexdigest()[:12]
                    passage_dict = _repair_passage_offsets(doc, passage_dict)
                    validated.append(passage_dict)
                except Exception as e:
                    logger.warning(
                        f"Doc {doc.id}: invalid key_passage skipped: {describe_exception(e)}"
                    )
        doc.key_passages = validated or None

    # court_relay — set BEFORE cost_delta + action_items so downstream gates
    # (Streitwert source check, action-item court gate) see the AI's current
    # value, not the prior-run value loaded from the DB.
    court_relay_raw = result.get("court_relay")
    if isinstance(court_relay_raw, bool):
        doc.court_relay = court_relay_raw

    # Proactive stale-Streitwert cleanup — runs regardless of whether the
    # AI emits a cost_delta this run. Handles the re-enrichment case where
    # the AI correctly emits no Streitwert but a prior run's bad row needs
    # to vanish (e.g. doc #98 from ib-0033 after originator flipped to OPPOSING).
    if db is not None:
        try:
            from app.services.cost_service import purge_disqualified_streitwert

            purge_disqualified_streitwert(doc, db)
        except Exception as purge_err:
            logger.warning(
                f"Doc {doc.id}: proactive Streitwert purge failed: {describe_exception(purge_err)}"
            )

    # cost_delta — validate and normalise the typed signal
    cost_delta = result.get("cost_delta")
    if isinstance(cost_delta, dict):
        try:
            direction = (cost_delta.get("direction") or "none").lower()
            if direction not in VALID_COST_DIRECTIONS:
                direction = "none"
            # Infer kind from direction when the AI response pre-dates the kind field.
            # Not whitelisted here (unlike direction above) because CostDeltaSchema's
            # Pydantic validation already rejects any value outside CostDeltaKind —
            # an invalid AI-emitted kind raises, and is caught by the except below.
            kind = cast(
                CostDeltaKind,
                cost_delta.get("kind")
                or (
                    "invoice_court"
                    if direction in {"incoming", "outgoing"}
                    else "cost_ruling"
                ),
            )
            validated_delta = CostDeltaSchema(
                kind=kind,
                amount=float(cost_delta["amount"])
                if cost_delta.get("amount") is not None
                else None,
                direction=direction,
                description=str(cost_delta.get("description", "") or ""),
                allocation=cost_delta.get("allocation"),
                vat_included=cost_delta.get("vat_included"),
                offsets_signal_id=cost_delta.get("offsets_signal_id"),
                due_date=cost_delta["due_date"]
                if isinstance(cost_delta.get("due_date"), str)
                else None,
                payer=cost_delta.get("payer"),
            )
            # Route the validated signal to its destination: LegalCost for
            # invoice/vorschuss kinds, CostSignal for streitwert/cost_ruling/pkh.
            # No persistent JSON column — the signal is materialised once.
            if db is not None:
                try:
                    from app.services.cost_service import materialize_cost_signal

                    materialize_cost_signal(doc, validated_delta.model_dump(), db)
                except Exception as mat_err:
                    logger.warning(
                        f"Doc {doc.id}: cost signal materialisation failed: {describe_exception(mat_err)}"
                    )
        except Exception as e:
            logger.warning(
                f"Doc {doc.id}: invalid cost_delta skipped: {describe_exception(e)}"
            )

    # ai_summary — must use exact keys that templates expect.
    # Reject all-placeholder responses (AI returned "..." for every field) so
    # the doc stays with ai_summary=NULL and can be re-enriched rather than
    # permanently storing useless placeholder text.
    mgmt = result.get("management_summary") or {}
    legal_sig = mgmt.get("legal_significance")
    req_action = mgmt.get("required_action")
    fin_impact = mgmt.get("financial_impact")
    if family_context.is_relay(doc):
        # A relay's substance lives in what it forwards; all it adds is the
        # court's instruction ("zur Kenntnisnahme", "Stellungnahme binnen X").
        legal_sig = fin_impact = None

    if all(_is_placeholder(v) for v in (legal_sig, req_action, fin_impact)):
        logger.warning(
            "Doc %d: AI returned all-placeholder management_summary — leaving null",
            doc.id,
        )
    else:
        try:
            validated_summary = AISummarySchema(
                legal_significance=None if _is_placeholder(legal_sig) else legal_sig,
                required_action=None if _is_placeholder(req_action) else req_action,
                financial_impact=None if _is_placeholder(fin_impact) else fin_impact,
            )
            new_summary = validated_summary.model_dump()
            # An identical rewrite (the re-enrich right after confirm) keeps the
            # approval; only changed text needs a fresh look. A failed
            # validation keeps the old summary and its approval too.
            if new_summary != doc.ai_summary:
                doc.ai_summary_approved_at = None
            doc.ai_summary = new_summary
            doc.ai_summary_created_at = datetime.now(UTC)
        except Exception as e:
            logger.warning(
                "Doc %d: invalid ai_summary skipped: %s", doc.id, describe_exception(e)
            )

    # Track strategy and character count for UI transparency
    windows = content_windows(doc)
    read_chars = sum(len(w.text) for w in windows)
    total_chars = len(condense_image_descriptions(doc.content or ""))
    new_meta = dict(doc.meta or {})
    new_meta["ai_context_strategy"] = "chunked" if len(windows) > 1 else "full"
    new_meta["ai_context_windows"] = len(windows)
    new_meta["ai_context_chars"] = read_chars
    # Past AI_MAX_WINDOWS the rest of the text is not read; say so.
    new_meta["ai_context_truncated"] = read_chars < total_chars
    doc.meta = new_meta

    # (court_relay was already applied above — moved earlier so the
    # Streitwert and action-item gates see the AI's current value.)


def _apply_relay_filing(db: Session, doc: Document) -> None:
    """File a relay's family under the relay's proceeding, now that ENRICH knows
    the cover letter is one; a cover letter without an Aktenzeichen of its own
    takes its enclosures' proceeding instead (``adopt_enclosures_proceeding``).

    METADATA and BATCH_ANALYSIS propagate before ``document_type``/``court_relay``
    exist, so the ordinary "own Aktenzeichen wins" rule ran. Runs for the relay
    and for each enclosure enriched after it, so either order gives the same
    result. The family heads are locked first: enclosures enriched
    concurrently serialise on it (``enrich`` takes the lock before writing). Documents a
    person confirmed are never moved (``propagate`` skips them). Does not commit.
    """
    from app.services.proceeding_rematch import sync_batch_proceeding

    db.flush()
    relay = family_context.relay_head(db, doc)
    if relay is not None:
        family_context.propagate(db, doc)
    # A relay (or court_relay) cover letter without an Aktenzeichen follows its
    # enclosures too; adopt returns False whenever its own conditions fail.
    if not family_context.adopt_enclosures_proceeding(db, doc) and relay is None:
        return
    if doc.ingest_batch_id:
        sync_batch_proceeding(db, db.get(IngestBatch, doc.ingest_batch_id))


def enrich(doc_id: int) -> None:
    """Run AI enrichment for a single document.

    Three-phase design to avoid holding a DB session open during the AI call
    (which takes 10–60 s and would otherwise hold row locks against other
    workers racing to commit their results against the same rows):
      1. Read phase  — fetch all needed data, close session.
      2. AI phase    — call the model with no session held.
      3. Write phase — open a fresh session, apply results, commit, close.
    """
    from app.config import SessionLocal

    # --- Phase 1: read ---
    db: Session = SessionLocal()
    try:
        cfg = get_chat_config(db)
        from app.services.ai_provider import chat_provider

        chat_provider.reload_from_db(db)
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if not doc:
            logger.warning(f"Doc {doc_id} not found for enrichment")
            return
        if not is_content_ai_ready(doc):
            logger.info(f"Doc {doc_id} has no usable content for enrichment, skipping")
            return
        # Pre-format reactions while session is still open.
        formatted_reactions = format_reactions_for_document(db, doc_id)
        reactions_block = f"\n\n{formatted_reactions}" if formatted_reactions else ""
        model = cfg.summary_model
        # Capture metadata needed for the write phase before detaching.
        case_id = doc.case_id
        proceeding_id = doc.proceeding_id
        issued_date = doc.issued_date
        # Load party identity so the enricher can resolve originator roles and
        # determine court_relay without a hint-feedback loop.
        from app.services.case_service import get_case_opposing_parties
        from app.services.user_settings_service import get_party_identity

        party_identity = get_party_identity(db)
        # get_case_opposing_parties requires a str case_id; a doc not yet
        # assigned to a case (case_id is None) has no case-level opposing
        # parties to look up — skip the call (it would return [] anyway).
        case_opposing = (
            get_case_opposing_parties(doc.case_id, db) if doc.case_id else []
        )
        party_context = format_party_context(
            own_self=party_identity.get("own_self", ""),
            own_parties=party_identity.get("own_parties", []),
            opposing_parties=case_opposing,
        )
        # Built while the session is open: it reads the parent and proceeding.
        filing_context = family_context.filing_context(db, doc)
    finally:
        db.close()

    # --- Phase 2: AI call (no session held) ---
    result = _call_enricher_sync(
        doc,
        model=model,
        reactions_block=reactions_block,
        party_context=party_context,
        filing_context=filing_context,
    )

    # --- Phase 3: write ---
    db = SessionLocal()
    try:
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if not doc:
            logger.warning(f"Doc {doc_id} disappeared before write phase")
            return
        # Lock the family before anything is written (a dirtied row would be
        # locked ahead of the heads) and reload it, so what another writer
        # committed meanwhile (a confirmation) is not overwritten.
        family_context.lock_family(db, doc)
        _apply_enrichment(doc, result, db=db)
        _apply_relay_filing(db, doc)
        # The filing may have moved the document: action items follow it.
        case_id = doc.case_id
        proceeding_id = doc.proceeding_id

        from app.services.intelligence.action_items import (
            create_from_payload,
            purge_action_items_from_doc,
        )

        # Action item court gate (mirrors the Streitwert gate, same rationale):
        # only direct court documents authoritatively set Termine/Fristen.
        # Opposing party letters and court relays carrying party submissions
        # may quote court-set deadlines but the source isn't authoritative,
        # so we don't persist their action items. On rejection, also erase
        # any stale non-superseded items from prior runs (tombstones stay).
        # An exhibit is evidence a party attached to its filing, whoever wrote
        # it: a court letter inside the opposing side's motion sets no deadline
        # for us. (What a court *relays* is not an exhibit: see is_exhibit.)
        exhibit = family_context.is_exhibit(doc)
        is_court_source = doc.originator_type == OriginatorType.COURT and not exhibit
        action_payload = result.get("action_items") or []
        if doc.court_relay:
            # A relay keeps only the court's own instruction to us, not the
            # demands and dates quoted from the filing it forwards.
            action_payload = [
                a
                for a in action_payload
                if a.get("addressee") == "user"
                and a.get("action_type") in _RELAY_ACTION_TYPES
            ]
        if is_court_source:
            # create_from_payload no-ops for a falsy case_id anyway (docs not
            # yet assigned to a case have nothing to attach action items to);
            # guard here so the call site matches its str (non-Optional) signature.
            if case_id:
                create_from_payload(
                    case_id,
                    doc_id,
                    proceeding_id,
                    action_payload,
                    db,
                    source_doc_date=issued_date,
                )
        else:
            purged = purge_action_items_from_doc(doc_id, db)
            if purged:
                logger.info(
                    "Doc %s: purged %d stale action item(s) — non-court "
                    "source (originator=%s, exhibit=%s)",
                    doc_id,
                    purged,
                    doc.originator_type,
                    exhibit,
                )

        db.commit()
        logger.info(f"Doc {doc_id} enriched successfully")
    finally:
        db.close()

    # --- After the write phase: side cost rulings the model left without a
    # winner (own sessions, never fails ENRICH). ---
    from app.services.intelligence.cost_ruling_sider import (
        detect_missing_roles_for_document,
    )

    detect_missing_roles_for_document(doc_id)
