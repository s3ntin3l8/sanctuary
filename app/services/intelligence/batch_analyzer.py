"""4a — Per-batch AI pass: cover-letter detection, originator attribution, action items.

Supports multi-bundle format (new):
- bundles: [{"cover_letter_doc_id": int|null, "enclosed": [...]}]
- Each bundle wires its enclosures to its cover letter

Legacy format (backward compat):
- cover_letter_doc_id, is_cover_letter, enclosed_descriptions
"""

import logging
import re
from datetime import datetime

from sqlalchemy.orm import Session

from app.core.safe_error import describe_exception
from app.models.database import Document, DocumentRelationship, IngestBatch
from app.models.enums import (
    DocumentRole,
    DocumentStatus,
    OriginatorType,
    RelationshipConfidence,
    RelationshipType,
    parse_originator_type,
)
from app.repositories.document_relationship import insert_edge_if_absent
from app.services import family_context
from app.services.ai_config import get_chat_config
from app.services.ai_summary import get_content_preview
from app.services.ingestion.extractors import EMAIL_HEADER_CONFIDENCE
from app.services.intelligence._ai_call import call_json_ai
from app.services.intelligence._court_identity import is_confirmed_court_document
from app.services.intelligence._party_context import format_party_context
from app.services.intelligence.ai_options import STAGE_OPTIONS
from app.services.intelligence.prompts import (
    BATCH_ANALYZER_SYSTEM,
    fence,
    sanitize_oneline,
)
from app.services.intelligence.schemas import BatchAnalysis
from app.services.normalization import party_name_keys
from app.services.timezone_service import local_date_str, to_local

logger = logging.getLogger(__name__)


def _local_stamp(iso: str | None) -> str:
    """A manifest's ISO UTC timestamp as the reader's ``dd.mm.yyyy HH:MM``;
    ``?`` when there is none, as stored when unparseable."""
    if not iso:
        return "?"
    try:
        return to_local(datetime.fromisoformat(iso)).strftime("%d.%m.%Y %H:%M")
    except TypeError, ValueError:
        return iso


def _has_user_structure(batch_id: int, db) -> bool:
    """True when the user grouped the batch by hand: sub-groups, a user-set
    role, or a user-created `encloses` edge."""
    if _has_manual_groups(batch_id, db):
        return True
    docs = db.query(Document).filter(Document.ingest_batch_id == batch_id).all()
    if any((d.extraction_confidence or {}).get("role") == "user_set" for d in docs):
        return True
    ids = [d.id for d in docs]
    return bool(ids) and (
        db.query(DocumentRelationship.id)
        .filter(
            DocumentRelationship.relationship_type == RelationshipType.ENCLOSES,
            DocumentRelationship.confidence == RelationshipConfidence.USER_CREATED,
            DocumentRelationship.to_document_id.in_(ids),
        )
        .first()
        is not None
    )


def _has_manual_groups(batch_id: int, db) -> bool:
    """Return True when the user has manually organized this batch into sub-groups.

    When True, batch_analyzer skips all Document.role assignments to preserve
    the user's manually-set cover letter and enclosure roles.
    """
    from app.models.database import BatchSubGroup

    return (
        db.query(BatchSubGroup)
        .filter(BatchSubGroup.batch_id == batch_id)
        .limit(1)
        .count()
        > 0
    )


COVER_LETTER_KEYWORDS = {
    "begleitschreiben",
    "anschreiben",
    "übersendungsschreiben",
    "deckblatt",
    "cover",
}


def _pick_cover_letter_candidate(docs: list[Document]) -> Document | None:
    """Heuristic: pick the most likely cover letter candidate from the batch.
    Only considers documents with actual content.
    """
    healthy_docs = [d for d in docs if d.content and len(d.content.strip()) > 10]

    for doc in healthy_docs:
        lower = (doc.title or "").lower()
        if any(kw in lower for kw in COVER_LETTER_KEYWORDS):
            return doc

    if healthy_docs:
        # Prefer short docs as cover candidates — always provide one so the AI
        # pipeline runs. The AI decides whether the batch has a real relay letter;
        # _apply_batch_results handles the case where it returns no cover_letter_doc_id.
        return min(healthy_docs, key=lambda d: len(d.content or ""))

    return None


_BUDGET_CHARS = 150_000  # total chars across all doc previews
_MIN_PREVIEW = 3_000
_MAX_PREVIEW = 20_000


def _build_manifest_block(manifest: list[dict]) -> str:
    """Format the attachment manifest as a timestamped-group prompt block.

    Groups entries by ISO timestamp (same value = same court transmission).
    Each group is labelled with its timestamp and source court, and lists
    the filename → doc_id mapping so the AI can reference documents by ID.
    """
    from itertools import groupby

    def key(e: dict) -> tuple[str, str]:
        # One normalised key for sorting and grouping: a missing, None or empty
        # timestamp/label is the same group.
        return (e.get("timestamp") or "", e.get("source_label") or "")

    sorted_entries = sorted(manifest, key=key)
    lines = ["### Attachment Manifest (timestamp-grouped transmissions)"]
    label = "A"
    for (ts, court), group_iter in groupby(sorted_entries, key=key):
        lines.append(f'Group {label} — {_local_stamp(ts)} "{court or "?"}":')
        for entry in group_iter:
            fname = entry.get("filename", "?")
            doc_id = entry.get("doc_id")
            doc_ref = f" → doc_{doc_id}" if doc_id is not None else ""
            lines.append(f"  {fname}{doc_ref}")
        label = chr(ord(label) + 1)
    return fence("\n".join(lines), "batch_doc") + "\n"


def _call_batch_analyzer_sync(
    docs: list[Document],
    batch_id: int,
    model: str = "",
    db=None,
    suppress_thinking: bool = False,
    debug_label: str | None = None,
    party_context: str = "",
    attachment_manifest: list[dict] | None = None,
    email_note: str | None = None,
) -> dict:
    """Synchronous AI call for batch analysis.

    All documents receive an equal share of the token budget — no single
    'candidate' is given priority. This lets the model identify all cover
    letters from content rather than from a heuristic hint.
    """
    n = len(docs)
    per_doc = min(_MAX_PREVIEW, max(_MIN_PREVIEW, _BUDGET_CHARS // n))

    # Build a filename→doc_id lookup for the section headers
    filename_to_id: dict[str, int] = {}
    if attachment_manifest:
        for entry in attachment_manifest:
            if entry.get("doc_id") is not None and entry.get("filename"):
                filename_to_id[entry["filename"]] = entry["doc_id"]

    sections = []
    temporal_map = []
    for d in docs:
        preview = get_content_preview(d, per_doc)
        safe_title = sanitize_oneline(d.title, max_len=120)
        # Include original_filename in header so AI sees SCHR_/SS_/ANLAGE prefixes
        orig = getattr(d, "original_filename", None)
        filename_tag = (
            f"[{sanitize_oneline(orig, max_len=240)}] "
            if orig and orig != d.title
            else ""
        )
        sections.append(
            f"=== (doc_id={d.id}) {filename_tag}{safe_title} ===\n{fence(preview, 'batch_doc')}"
        )
        if d.issued_date:
            temporal_map.append(f"doc_{d.id}: {local_date_str(d.issued_date)}")

    temporal_block = (
        ("### Batch Temporal Map (Known Dates):\n" + ", ".join(temporal_map) + "\n\n")
        if temporal_map
        else ""
    )

    manifest_block = (
        (_build_manifest_block(attachment_manifest) + "\n")
        if attachment_manifest
        else ""
    )
    note_block = (
        "### Forwarding context (grouping and attribution only)\n"
        + fence(email_note, "batch_doc")
        + "\n\n"
        if email_note
        else ""
    )
    party_block = (party_context + "\n\n") if party_context else ""
    prompt = (
        party_block
        + manifest_block
        + note_block
        + temporal_block
        + "\n\n".join(sections)
    )

    result = call_json_ai(
        system_prompt=BATCH_ANALYZER_SYSTEM,
        user_prompt=prompt,
        options=STAGE_OPTIONS["batch_analysis"],
        debug_label=debug_label or f"batch_{batch_id}_analyzer",
        schema=BatchAnalysis,
        model=model or None,
        db=db,
        ingest_batch_id=batch_id,
        case_id=docs[0].case_id,
        suppress_thinking=suppress_thinking,
        two_pass=True,
        # Batch-level (but not case-level) stage: suppress the case-narrative
        # preamble. Party identities come from the party_block built above.
        include_user_context=False,
    )
    return result.model_dump()


def _norm_filename(s: str) -> str:
    """Normalize filename for matching."""
    s = re.sub(r"\.[a-zA-Z]{2,5}$", "", s)
    return re.sub(r"[-_.\s]+", " ", s).lower().strip()


def _load_existing_encloses_edges(
    db: Session, doc_ids: list[int]
) -> set[tuple[int, int]]:
    """Return ``{(from_id, to_id), ...}`` for all existing ENCLOSES edges among
    the given doc set. Used to dedupe edge writes in `_apply_batch_results`
    without a per-enclosure SELECT."""
    if not doc_ids:
        return set()
    rows = (
        db.query(
            DocumentRelationship.from_document_id,
            DocumentRelationship.to_document_id,
        )
        .filter(
            DocumentRelationship.from_document_id.in_(doc_ids),
            DocumentRelationship.to_document_id.in_(doc_ids),
            DocumentRelationship.relationship_type == RelationshipType.ENCLOSES,
        )
        .all()
    )
    return {(r[0], r[1]) for r in rows}


def _resolve_enclosure(
    encl: dict,
    docs: list[Document],
    doc_map: dict[int, Document],
    cover_id: int | None,
    cover_ids: set[int],
    claimed_ids: set[int],
    batch_id: int,
) -> Document | None:
    """Resolve an AI-emitted enclosure entry to a sibling Document.

    Primary link: integer ``enclosed_doc_id`` from the new schema.
    Fallback: fuzzy ``matched_filename`` for older AI outputs that pre-date
    the schema change. Returns None when the link is self-referential,
    points outside the batch, hits a cover letter, or is already claimed."""
    enclosed_id = encl.get("enclosed_doc_id")
    if isinstance(enclosed_id, int):
        if (
            enclosed_id == cover_id
            or enclosed_id in cover_ids
            or enclosed_id in claimed_ids
            or enclosed_id not in doc_map
        ):
            logger.warning(
                "Batch #%d: AI returned enclosed_doc_id=%s for cover=%s — "
                "skipping (self-ref, cross-bundle dup, or out-of-batch).",
                batch_id,
                enclosed_id,
                cover_id,
            )
            return None
        return doc_map[enclosed_id]

    matched = encl.get("matched_filename")
    if not matched:
        return None
    matched_norm = _norm_filename(matched)
    candidates = [
        d
        for d in docs
        if d.id != cover_id and d.id not in claimed_ids and d.id not in cover_ids
    ]
    child = next(
        (d for d in candidates if _norm_filename(d.title or "") == matched_norm),
        None,
    )
    if child:
        return child
    subs = [
        d
        for d in candidates
        if matched_norm in _norm_filename(d.title or "")
        or _norm_filename(d.title or "") in matched_norm
    ]
    return subs[0] if len(subs) == 1 else None


def _add_encloses_edge(
    db: Session,
    existing: set[tuple[int, int]],
    cover_id: int,
    enclosure_id: int,
) -> None:
    """Idempotently write a cover→enclosure ENCLOSES edge, tracking writes in
    the supplied ``existing`` set so callers can batch-dedupe across a loop."""
    key = (cover_id, enclosure_id)
    if key in existing:
        return
    insert_edge_if_absent(
        db,
        from_document_id=cover_id,
        to_document_id=enclosure_id,
        relationship_type=RelationshipType.ENCLOSES,
        confidence=RelationshipConfidence.AI_DETECTED,
        notes="batch analyzer: cover→enclosure",
    )
    existing.add(key)


def _party_side(
    name: str | None, own: list[str], opposing: list[str]
) -> OriginatorType | None:
    """OWN or OPPOSING when `name` matches exactly one side's configured parties."""
    keys = party_name_keys(name or "")
    if not keys:
        return None
    on_own = any(keys & party_name_keys(p) for p in own)
    on_opposing = any(keys & party_name_keys(p) for p in opposing)
    if on_own == on_opposing:
        return None
    return OriginatorType.OWN if on_own else OriginatorType.OPPOSING


def _reconcile_originator_side(
    child: Document,
    db: Session,
    batch_id: int,
    cache: dict | None = None,
) -> None:
    """Make `originator_type` agree with a clearly named `attributed_originator`.

    METADATA reads one document and can take the forwarding law firm for the
    sender; the batch pass sees the whole mail and names the true originator,
    but only replaces unknown/court types. When the attributed originator
    matches the configured own side or the case's opposing side (and not both),
    a contradicting OWN/OPPOSING is corrected. Nothing changes without a match,
    for user_set / email_header values or for a confirmed court document.
    """
    current = child.originator_type
    if current not in (OriginatorType.OWN, OriginatorType.OPPOSING):
        return
    if not child.attributed_originator or not child.case_id:
        return
    if (child.extraction_confidence or {}).get("originator_type") in (
        "user_set",
        EMAIL_HEADER_CONFIDENCE,
    ):
        return
    if is_confirmed_court_document(child):
        return

    from app.services.case_service import get_case_opposing_parties
    from app.services.user_settings_service import get_party_identity

    cache = cache if cache is not None else {}
    if "own" not in cache:
        identity = get_party_identity(db)
        own = [identity.get("own_self") or "", *(identity.get("own_parties") or [])]
        cache["own"] = [n for n in own if n and n.strip()]
    opposing = cache.setdefault("opposing", {})
    if child.case_id not in opposing:
        opposing[child.case_id] = get_case_opposing_parties(child.case_id, db)
    side = _party_side(
        child.attributed_originator, cache["own"], opposing[child.case_id]
    )
    if side is None or side == current:
        return
    logger.info(
        "Batch #%d: originator_type of doc #%d corrected %s→%s "
        "(attributed originator names the other side)",
        batch_id,
        child.id,
        current.value,
        side.value,
    )
    child.originator_type = side


def _apply_batch_results(
    batch_id: int,
    docs: list[Document],
    result: dict,
    db: Session,
    skip_role_assignment: bool = False,
    source_membership: dict[int, str] | None = None,
) -> None:
    """Write batch analyzer results to the DB.

    Supports both multi-bundle format (new) and legacy format (backward compat).
    New format: bundles = [{"cover_letter_doc_id": int|null, "enclosed": [...]}]
    Legacy format: cover_letter_doc_id, is_cover_letter, enclosed_descriptions
    """
    reconcile: list[Document] = []
    if skip_role_assignment:
        # Roles and parent links were set by hand (or by slicing); the family
        # still shares its case and proceeding.
        family_context.propagate_batch(db, batch_id)
        db.commit()
        return

    if source_membership is not None:
        # Source-aware emails have hard boundaries. Only this stage's own
        # unconfirmed edges may be rebuilt; user-created/confirmed ones stand.
        ids = [d.id for d in docs]
        protected = (
            db.query(DocumentRelationship)
            .filter(
                DocumentRelationship.from_document_id.in_(ids),
                DocumentRelationship.relationship_type == RelationshipType.ENCLOSES,
                DocumentRelationship.confidence.in_(
                    [
                        RelationshipConfidence.USER_CREATED,
                        RelationshipConfidence.USER_CONFIRMED,
                    ]
                ),
            )
            .first()
        )
        if protected or any(
            d.confirmed_at or (d.meta or {}).get("slice_range") for d in docs
        ):
            family_context.propagate_batch(db, batch_id)
            db.commit()
            return
        db.query(DocumentRelationship).filter(
            DocumentRelationship.from_document_id.in_(ids),
            DocumentRelationship.relationship_type == RelationshipType.ENCLOSES,
            DocumentRelationship.confidence == RelationshipConfidence.AI_DETECTED,
            DocumentRelationship.notes == "batch analyzer: cover→enclosure",
        ).delete(synchronize_session=False)
        for doc in docs:
            doc.parent_id = None
            doc.role = DocumentRole.STANDALONE
        allowed = []
        for bundle in result.get("bundles") or []:
            cover = bundle.get("cover_letter_doc_id")
            group = source_membership.get(cover)
            if group is None:
                continue
            enclosed = [
                e
                for e in bundle.get("enclosed") or []
                if source_membership.get(e.get("enclosed_doc_id")) == group
                and e.get("enclosed_doc_id") != cover
            ]
            if enclosed:
                allowed.append({**bundle, "enclosed": enclosed})
        result = {"bundles": allowed}

    bundles = result.get("bundles")

    doc_map = {d.id: d for d in docs}
    claimed_ids: set[int] = set()
    cover_ids: set[int] = set()
    first_cover: Document | None = None

    # Pre-load existing ENCLOSES edges among this batch's docs once so the
    # enclosure-wiring loops below don't fire one SELECT per enclosure.
    existing_edges = _load_existing_encloses_edges(db, [d.id for d in docs])

    # Check if we have the new multi-bundle format
    if bundles and isinstance(bundles, list):
        # First pass: declare cover letters so the enclosure pass below can
        # block any attempt to wire a cover as the child of another bundle.
        for bundle in bundles:
            cover_id = bundle.get("cover_letter_doc_id")
            if cover_id is None:
                continue
            if cover_id not in doc_map:
                logger.warning(
                    "Batch #%d: AI returned cover_letter_doc_id=%s not in batch — skipping bundle.",
                    batch_id,
                    cover_id,
                )
                continue
            cover_ids.add(cover_id)

        # Second pass: apply each bundle.
        for bundle in bundles:
            cover_id = bundle.get("cover_letter_doc_id")
            enclosed = bundle.get("enclosed") or []

            cover_doc = doc_map.get(cover_id) if cover_id in cover_ids else None
            if cover_doc:
                cover_doc.role = DocumentRole.COVER_LETTER
                # A cover letter cannot also be an enclosure — clear any stale
                # parent_id from a prior run or earlier bundle.
                cover_doc.parent_id = None
                # court_relay is owned by ENRICH (it can only be set once the
                # document's own content has been read).
                # Don't overwrite from enclosure types — direct court rulings with
                # court enclosures are not relays.

                # Fill attribution from first enclosure only when the cover letter
                # does not already have its own attributed_originator (e.g. set by
                # Phase-1 metadata from the letterhead). An unconditional overwrite
                # would replace the cover's true sender with the enclosed party name.
                if not cover_doc.attributed_originator:
                    first_enclosure = next(
                        (
                            e.get("attributed_originator")
                            for e in enclosed
                            if e.get("attributed_originator")
                        ),
                        None,
                    )
                    cover_doc.attributed_originator = first_enclosure
                if first_cover is None:
                    first_cover = cover_doc

            # Without a cover letter the AI is signaling the doc is standalone,
            # not enclosed under anything. Skip enclosure wiring and let the
            # unclaimed-fallback at the end mark the doc STANDALONE.
            if cover_id is None or cover_doc is None:
                continue

            # Wire enclosures to this cover letter. Prefer enclosed_doc_id
            # (load-bearing); fall back to matched_filename for older AI
            # outputs / one-off replays.
            for encl in enclosed:
                child = _resolve_enclosure(
                    encl,
                    docs,
                    doc_map,
                    cover_id,
                    cover_ids,
                    claimed_ids,
                    batch_id,
                )
                if child:
                    claimed_ids.add(child.id)
                    child.role = DocumentRole.ENCLOSURE
                    child.parent_id = cover_id
                    _add_encloses_edge(db, existing_edges, cover_id, child.id)
                    # Prefer batch AI's originator over METADATA's single-doc
                    # guess when batch AI returns a clear party type. Batch
                    # analysis sees all siblings so it's more reliable for
                    # enclosures. METADATA can misfire COURT on party-authored
                    # documents that have a court Rubrum header; allow the
                    # batch AI to correct that — but never downgrade a
                    # confirmed court document (RULING/RELAY type, or sender
                    # naming a recognized court institution).
                    batch_orig = parse_originator_type(encl.get("originator_type"))
                    if (
                        batch_orig
                        and batch_orig != OriginatorType.UNKNOWN
                        and child.originator_type
                        in (
                            None,
                            OriginatorType.UNKNOWN,
                            OriginatorType.COURT,
                        )
                    ):
                        if (
                            child.originator_type == OriginatorType.COURT
                            and is_confirmed_court_document(child)
                        ):
                            logger.info(
                                "Batch #%d: refusing COURT→%s override for "
                                "doc #%d (confirmed court: doc_type=%s, sender=%r)",
                                batch_id,
                                batch_orig.value,
                                child.id,
                                child.document_type,
                                child.sender,
                            )
                        else:
                            child.originator_type = batch_orig
                    if not child.attributed_originator:
                        child.attributed_originator = encl.get("attributed_originator")
                    reconcile.append(child)
    else:
        # Legacy format: single cover letter
        cover_letter_doc_id = result.get("cover_letter_doc_id")
        is_cover_letter = result.get("is_cover_letter", False)
        enclosed_descriptions = result.get("enclosed_descriptions") or []

        if cover_letter_doc_id is not None and cover_letter_doc_id not in doc_map:
            logger.warning(
                "Batch #%d: AI returned cover_letter_doc_id=%s not in batch — skipping bundle.",
                batch_id,
                cover_letter_doc_id,
            )
            cover_letter_doc_id = None

        cover_letter_doc = (
            doc_map.get(cover_letter_doc_id) if cover_letter_doc_id else None
        )
        if cover_letter_doc and is_cover_letter:
            cover_letter_doc.role = DocumentRole.COVER_LETTER
            cover_letter_doc.parent_id = None
            # Fill attribution only when not already set by Phase-1 metadata.
            if not cover_letter_doc.attributed_originator:
                cover_letter_doc.attributed_originator = next(
                    (
                        d.get("attributed_originator")
                        for d in enclosed_descriptions
                        if d.get("attributed_originator")
                    ),
                    None,
                )
            cover_ids.add(cover_letter_doc.id)
            first_cover = cover_letter_doc

        for encl in enclosed_descriptions:
            child = _resolve_enclosure(
                encl,
                docs,
                doc_map,
                cover_letter_doc_id,
                cover_ids,
                claimed_ids,
                batch_id,
            )
            if child:
                claimed_ids.add(child.id)
                child.role = DocumentRole.ENCLOSURE
                child.parent_id = cover_letter_doc_id
                # cover_letter_doc_id can be None here (AI omitted it, or it was
                # normalized to None above for pointing outside the batch) — an
                # ENCLOSES edge needs a real from_document_id, so skip the edge
                # write rather than violate the NOT NULL constraint on commit.
                if cover_letter_doc_id is not None:
                    _add_encloses_edge(
                        db, existing_edges, cover_letter_doc_id, child.id
                    )
                batch_orig = parse_originator_type(encl.get("originator_type"))
                if (
                    batch_orig
                    and batch_orig != OriginatorType.UNKNOWN
                    and child.originator_type
                    in (
                        None,
                        OriginatorType.UNKNOWN,
                        OriginatorType.COURT,
                    )
                ):
                    if (
                        child.originator_type == OriginatorType.COURT
                        and is_confirmed_court_document(child)
                    ):
                        logger.info(
                            "Batch #%d: refusing COURT→%s override for "
                            "doc #%d (confirmed court: doc_type=%s, sender=%r)",
                            batch_id,
                            batch_orig.value,
                            child.id,
                            child.document_type,
                            child.sender,
                        )
                    else:
                        child.originator_type = batch_orig
                if not child.attributed_originator:
                    child.attributed_originator = encl.get("attributed_originator")
                reconcile.append(child)

    # Single-relay fallback: when the AI didn't produce a bundle but exactly
    # one doc in the batch is flagged as a court relay (set by ENRICH from
    # an earlier run), wire the unclaimed siblings as enclosures of that
    # relay. This is the common "court letter + attachments" shape that
    # doesn't read as a Begleitschreiben to the model.
    if source_membership is None and not claimed_ids:
        relays = [d for d in docs if d.court_relay]
        if len(relays) == 1 and len(docs) > 1:
            relay = relays[0]
            relay.role = DocumentRole.COVER_LETTER
            for d in docs:
                if (
                    d.id == relay.id
                    or d.parent_id is not None
                    or d.originator_type
                    in (
                        OriginatorType.OWN,
                        OriginatorType.OPPOSING,
                        OriginatorType.THIRD_PARTY,
                    )
                ):
                    continue
                d.role = DocumentRole.ENCLOSURE
                d.parent_id = relay.id
                claimed_ids.add(d.id)
                if (
                    not d.attributed_originator
                    and d.sender
                    and d.originator_type != OriginatorType.COURT
                ):
                    d.attributed_originator = d.sender

    # Proceeding-grouping fallback: AI returned no bundles AND single-relay
    # didn't apply. Pick the cover-letter candidate the same way analyze()
    # does and wire siblings sharing its proceeding_id as enclosures. This is
    # the common direct-court-letter-with-attachments shape (sender=court,
    # originator=court — not a relay).
    if source_membership is None and not claimed_ids and len(docs) > 1:
        candidate = _pick_cover_letter_candidate(docs)
        if candidate is not None and candidate.proceeding_id:
            siblings_in_proceeding = [
                d
                for d in docs
                if d.id != candidate.id
                and d.proceeding_id == candidate.proceeding_id
                and d.parent_id is None
                # Don't claim other cover letters as enclosures (would create cycles).
                and d.role != DocumentRole.COVER_LETTER
            ]
            if siblings_in_proceeding:
                candidate.role = DocumentRole.COVER_LETTER
                candidate.parent_id = None
                if (
                    not candidate.attributed_originator
                    and candidate.sender
                    and candidate.originator_type != OriginatorType.COURT
                ):
                    candidate.attributed_originator = candidate.sender
                for d in siblings_in_proceeding:
                    if d.originator_type in (
                        OriginatorType.OWN,
                        OriginatorType.OPPOSING,
                        OriginatorType.THIRD_PARTY,
                    ):
                        continue
                    d.role = DocumentRole.ENCLOSURE
                    d.parent_id = candidate.id
                    claimed_ids.add(d.id)
                    if (
                        not d.attributed_originator
                        and d.sender
                        and d.originator_type != OriginatorType.COURT
                    ):
                        d.attributed_originator = d.sender
                logger.info(
                    "Batch #%d: AI bundles empty — applied proceeding-grouping "
                    "fallback (cover=%d, %d enclosure(s) sharing proceeding_id=%s).",
                    batch_id,
                    candidate.id,
                    len(claimed_ids),
                    candidate.proceeding_id,
                )

    # Completion sweep: even when the AI (or an earlier fallback) produced
    # bundles, it can under-claim — e.g. the cover letter says "nebst Anlage"
    # singular but the same email contained additional rulings from the same
    # proceeding. For every doc already promoted to COVER_LETTER, claim any
    # unclaimed sibling that shares the cover's proceeding_id. Originator
    # guard keeps own/opposing letters out.
    covers = [d for d in docs if d.role == DocumentRole.COVER_LETTER]
    # Snapshot the cover-letter set so an earlier cover's sweep can't claim a
    # later cover as its enclosure (which would downgrade the second cover and
    # create a cycle once the second cover's own sweep runs).
    cover_letter_ids = {c.id for c in covers}
    for cover in covers:
        if source_membership is not None or not cover.proceeding_id:
            continue
        swept = 0
        for d in docs:
            if (
                d.id == cover.id
                or d.id in cover_letter_ids
                or d.id in claimed_ids
                or d.parent_id is not None
                or d.proceeding_id != cover.proceeding_id
                or d.originator_type
                in (
                    OriginatorType.OWN,
                    OriginatorType.OPPOSING,
                    OriginatorType.THIRD_PARTY,
                )
            ):
                continue
            d.role = DocumentRole.ENCLOSURE
            d.parent_id = cover.id
            claimed_ids.add(d.id)
            # Propagate attributed_originator from sender when the completion
            # sweep claims a doc that wasn't in any AI-produced bundle (the
            # bundle path sets it via encl.get("attributed_originator"), but
            # the sweep has no bundle data — sender is the best available signal).
            # Skip COURT docs: for court orders the sender is the submitter
            # (the party who filed it), not the court that authored it.
            if (
                not d.attributed_originator
                and d.sender
                and d.originator_type != OriginatorType.COURT
            ):
                d.attributed_originator = d.sender
            swept += 1
        if swept:
            logger.info(
                "Batch #%d cover doc=%d sweep: claimed %d additional sibling(s) "
                "sharing proceeding_id=%s.",
                batch_id,
                cover.id,
                swept,
                cover.proceeding_id,
            )

    # Downgrade cover letters with no enclosures to STANDALONE.
    # Happens when the AI assigned a cover role but matched no enclosures,
    # or a bundle-assignment error left a cover unclaimed after all wiring.
    child_parent_ids = {d.parent_id for d in docs if d.parent_id is not None}
    for cover in covers:
        if cover.id not in child_parent_ids:
            cover.role = DocumentRole.STANDALONE
            cover.parent_id = None
            logger.info(
                "Batch #%d cover doc=%d has no enclosures — downgrading to STANDALONE.",
                batch_id,
                cover.id,
            )

    # Mark unclaimed docs as STANDALONE
    for d in docs:
        if (
            d.id not in claimed_ids
            and not d.parent_id
            and d.role
            not in (
                DocumentRole.COVER_LETTER,
                DocumentRole.ENCLOSURE,
            )
        ):
            d.role = DocumentRole.STANDALONE

    # Every wiring decision is final: the families now share their case and
    # proceeding, and the bundle follows its documents.
    family_context.propagate_batch(db, batch_id)
    # Only now do enclosures that inherited their case from the family have
    # one, so the opposing side can be looked up.
    cache: dict = {}
    for child in reconcile:
        _reconcile_originator_side(child, db, batch_id, cache)
    db.commit()


def _analyze_email_sources(batch, docs, db, model):
    from collections import defaultdict

    from sqlalchemy.orm.attributes import flag_modified

    from app.config import SessionLocal
    from app.services.ingestion.email_sources import (
        needs_source_reimport,
        source_groups,
    )
    from app.services.intelligence.email_context import forwarding_context

    if needs_source_reimport(batch):
        # Legacy imports have no MIME part identities. Preserve their existing
        # families until deliberate replay provides trustworthy boundaries.
        return False

    batch_id = batch.id
    membership, blocked = source_groups(batch, docs)
    partitions = defaultdict(list)
    notes = {}
    manifests = {}
    from app.services.case_service import get_case_opposing_parties
    from app.services.intelligence._party_context import format_party_context
    from app.services.user_settings_service import get_party_identity

    identity = get_party_identity(db)
    parties = {}
    for doc in docs:
        if doc.id in membership and doc.content and len(doc.content.strip()) > 10:
            key = membership[doc.id]
            partitions[key].append(doc)
            notes[key] = forwarding_context(db, doc)
            source = next(
                s for s in batch.email_sources if s["id"] == doc.email_source_id
            )
            manifests[key] = [
                e
                for e in source.get("attachment_manifest", [])
                if e.get("doc_id") in membership
                and membership[e["doc_id"]] == key
                and not e.get("issue")
            ]
            parties[key] = format_party_context(
                own_self=identity.get("own_self", ""),
                own_parties=identity.get("own_parties", []),
                opposing_parties=get_case_opposing_parties(doc.case_id, db)
                if doc.case_id
                else [],
            )
    # Long-note reductions can commit and expire sibling columns.
    for doc in docs:
        db.refresh(doc)
    # JSON scalar snapshots and loaded document columns survive session close.
    db.close()
    combined = []
    unresolved = bool(blocked)
    called = False
    for key, partition in partitions.items():
        if len(partition) < 2:
            continue
        result = {}
        for attempt in range(2):
            try:
                result = _call_batch_analyzer_sync(
                    partition,
                    batch_id,
                    model=model,
                    attachment_manifest=manifests[key],
                    email_note=notes[key],
                    party_context=parties[key],
                    suppress_thinking=bool(attempt),
                )
                called = True
                break
            except ValueError:
                if attempt:
                    unresolved = True
        bundles = result.get("bundles") or []
        # The write path validates again against fresh rows and memberships.
        combined.extend(bundles)
        if not bundles:
            unresolved = True
    write_db = SessionLocal()
    try:
        fresh = write_db.get(IngestBatch, batch_id)
        if not fresh:
            return False
        fresh_docs = (
            write_db.query(Document)
            .filter(
                Document.ingest_batch_id == batch_id,
                Document.status != DocumentStatus.DISMISSED,
            )
            .all()
        )
        fresh_membership, fresh_blocked = source_groups(fresh, fresh_docs)
        _apply_batch_results(
            batch_id,
            fresh_docs,
            {"bundles": combined},
            write_db,
            skip_role_assignment=_has_manual_groups(batch_id, write_db),
            source_membership=fresh_membership,
        )
        from collections import Counter

        counts = Counter(fresh_membership.values())
        accepted_children = {d.id for d in fresh_docs if d.parent_id is not None}
        accepted_covers = {d.parent_id for d in fresh_docs if d.parent_id is not None}
        if any(
            counts[group] > 1 and doc_id not in accepted_children | accepted_covers
            for doc_id, group in fresh_membership.items()
        ):
            unresolved = True
        # Under the batch row lock, so a user's settle_source_group that
        # commits meanwhile is read, not overwritten.
        write_db.refresh(fresh, with_for_update=True)
        reasons = set(fresh.source_review_reasons or [])
        reasons.discard("unresolved_source_group")
        if (unresolved or fresh_blocked) and not _has_user_structure(
            batch_id, write_db
        ):
            reasons.add("unresolved_source_group")
        if reasons - set(fresh.source_review_reasons or []):
            fresh.source_review_acknowledged = False
        fresh.source_review_reasons = sorted(reasons)
        flag_modified(fresh, "source_review_reasons")
        write_db.commit()
        return called
    finally:
        write_db.close()


def analyze(batch_id: int) -> bool:
    """Run the batch-level AI pass for the given IngestBatch.

    Returns True when the AI call ran, False when analysis was skipped
    (single doc or no healthy content). Raises on AI failure so the
    Celery task can retry and update the pipeline stage correctly.

    Three-phase design — see document_enricher.enrich() for the rationale.
    Early-exit writes (standalone assignment) happen in the read session
    because they are fast and don't involve any AI call.
    """
    from app.config import SessionLocal

    # --- Phase 1: read (and handle early-exit writes) ---
    db: Session = SessionLocal()
    try:
        cfg = get_chat_config(db)
        from app.services.ai_provider import chat_provider

        chat_provider.reload_from_db(db)
        batch = db.query(IngestBatch).filter(IngestBatch.id == batch_id).first()
        if not batch:
            logger.warning(f"Batch {batch_id} not found for analysis")
            return False

        docs = (
            db.query(Document)
            .filter(
                Document.ingest_batch_id == batch_id,
                Document.status != DocumentStatus.DISMISSED,
            )
            .all()
        )
        if not docs:
            logger.info(f"Batch {batch_id} has no documents to analyze")
            return False

        if batch.email_sources:
            return _analyze_email_sources(batch, docs, db, cfg.summary_model)

        healthy_docs = [d for d in docs if d.content and len(d.content.strip()) > 10]

        if not healthy_docs or len(healthy_docs) == 1:
            manual_groups = _has_manual_groups(batch_id, db)
            if not manual_groups:
                for d in docs:
                    d.role = DocumentRole.STANDALONE
            family_context.propagate_batch(db, batch_id)
            db.commit()
            return False

        model = cfg.summary_model
        from app.services.case_service import get_case_opposing_parties
        from app.services.user_settings_service import get_party_identity

        party_identity = get_party_identity(db)
        batch_case_id = docs[0].case_id if docs else None
        # get_case_opposing_parties requires a str case_id; a batch not yet
        # assigned to a case has no case-level opposing parties to look up —
        # skip the call (it would return [] anyway).
        case_opposing = (
            get_case_opposing_parties(batch_case_id, db) if batch_case_id else []
        )
        party_context = format_party_context(
            own_self=party_identity.get("own_self", ""),
            own_parties=party_identity.get("own_parties", []),
            opposing_parties=case_opposing,
        )
        # Load manifest / note now while the session is open; they are plain
        # values and remain accessible after db.close().
        attachment_manifest: list[dict] | None = None
        email_note: str | None = None
        # docs objects detach from the session on close but column-level data
        # (content, title, id, …) stays accessible in memory for the AI call.
    finally:
        db.close()

    # --- Phase 2: AI call (no session held) ---
    try:
        result = _call_batch_analyzer_sync(
            healthy_docs,
            batch_id,
            model=model,
            party_context=party_context,
            attachment_manifest=attachment_manifest,
            email_note=email_note,
        )
    except ValueError as first_err:
        # AI returned empty/unparseable. Retry once with /no_think — same
        # pattern as METADATA at ai_summary.py:336-356. If the retry also
        # returns empty, fall through to heuristic fallback in
        # _apply_batch_results.
        logger.info(
            "Batch %d analyzer: empty AI response (%s) — retrying with "
            "thinking suppressed.",
            batch_id,
            describe_exception(first_err),
        )
        try:
            result = _call_batch_analyzer_sync(
                healthy_docs,
                batch_id,
                model=model,
                suppress_thinking=True,
                debug_label=f"batch_{batch_id}_analyzerretry",
                party_context=party_context,
                attachment_manifest=attachment_manifest,
                email_note=email_note,
            )
        except ValueError as retry_err:
            logger.warning(
                "Batch %d: analyzer empty after /no_think retry (%s) — "
                "applying heuristic fallback.",
                batch_id,
                describe_exception(retry_err),
            )
            result = {}
    except Exception as e:
        logger.error(
            f"Batch {batch_id} analysis failed: {describe_exception(e)}", exc_info=True
        )
        db = SessionLocal()
        try:
            has_manual = _has_manual_groups(batch_id, db)
            if not has_manual:
                docs_err = (
                    db.query(Document)
                    .filter(Document.ingest_batch_id == batch_id)
                    .all()
                )
                for d in docs_err:
                    d.role = DocumentRole.STANDALONE
            db.commit()
        finally:
            db.close()
        raise

    # --- Phase 3: write results ---
    db = SessionLocal()
    try:
        docs_write = (
            db.query(Document)
            .filter(
                Document.ingest_batch_id == batch_id,
                Document.status != DocumentStatus.DISMISSED,
            )
            .all()
        )
        has_manual = _has_manual_groups(batch_id, db)
        _apply_batch_results(
            batch_id, docs_write, result, db, skip_role_assignment=has_manual
        )
        logger.info(f"Batch {batch_id} analyzed successfully")
        return True
    finally:
        db.close()
