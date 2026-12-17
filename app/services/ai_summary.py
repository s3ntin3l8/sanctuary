import json
import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from difflib import SequenceMatcher

from sqlalchemy.orm import Session

from app.core.safe_error import describe_exception
from app.models.database import Document, Proceeding
from app.models.enums import OriginatorType, ProceedingCourtLevel, ProceedingStatus
from app.services import family_context
from app.services.ai_config import get_chat_config
from app.services.content_text import condense_image_descriptions
from app.services.document_proceeding import (
    proceeding_user_set,
    set_proceeding,
    sync_derived_case,
)
from app.services.ingestion.extractors import (
    EMAIL_HEADER_CONFIDENCE,
    date_presence,
    extract_internal_id,
    infer_court_level,
    issued_date_is_weak,
    normalize_az_court,
    normalize_internal_id,
    plausible_filename_date,
    reference_format_only,
)
from app.services.intelligence._ai_call import call_json_ai
from app.services.intelligence._party_context import format_party_context
from app.services.intelligence.ai_options import (
    AI_CONTEXT_CHARS,
    AI_MAX_WINDOWS,
    STAGE_OPTIONS,
)
from app.services.intelligence.prompts import PHASE1_METADATA_SYSTEM, fence
from app.services.intelligence.schemas import Phase1Metadata

logger = logging.getLogger(__name__)


_SAME_NOTE_RATIO = 0.8


def _already_acknowledged(notes: list, acknowledged: list | None) -> bool:
    """True when every note matches one the user already dismissed.

    The model rewords the same finding between runs, so notes are compared
    fuzzily (case and spacing ignored); a note that matches nothing is new.
    """
    if not acknowledged:
        return False

    def norm(text: object) -> str:
        return " ".join(str(text).casefold().split())

    known = [norm(a) for a in acknowledged]
    return all(
        any(
            SequenceMatcher(None, norm(n), k).ratio() >= _SAME_NOTE_RATIO for k in known
        )
        for n in notes
    )


_LAW_FIRM_INDICATORS = re.compile(
    r"\b(?:rechtsanw[äa]lt(?:e|in)?|kanzlei|partnerschaft|partner\b)",
    re.IGNORECASE,
)

# Strip Docling-rendered markdown image alt-text that occasionally leaks into
# the AI-extracted `sender` when the document's first visible token is a red
# court stamp rendered as ` ![Red stamp of …](…) `. Pure transport-layer
# pollution removal — not an AI judgment override.
_MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def _sanitize_sender(raw: str | None) -> str | None:
    """Strip markdown image alt-text from an AI-emitted sender string.

    Returns None when the entire string was alt-text (so the caller can leave
    `doc.sender` unchanged rather than overwriting a clean prior value with
    garbage). Also normalizes whitespace.
    """
    if not raw or not isinstance(raw, str):
        return raw
    cleaned = _MARKDOWN_IMAGE_RE.sub("", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or None


def _looks_like_court(name: str | None) -> bool:
    """Return False if name looks like a law firm rather than a court."""
    if not name:
        return False
    return not (_LAW_FIRM_INDICATORS.search(name) and "gericht" not in name.lower())


def get_content_preview(doc: Document, max_chars: int = AI_CONTEXT_CHARS) -> str:
    """Get a representative preview of document content using proportional windowing.

    When content exceeds max_chars, returns a composite view:
    - Head: 25% of max_chars
    - Middle: 50% of max_chars (centered)
    - Tail: 25% of max_chars
    """
    content = condense_image_descriptions(doc.content or "")

    # If content fits within max_chars, return as-is
    if len(content) <= max_chars:
        return content

    # Calculate window sizes
    head_size = int(max_chars * 0.25)
    tail_size = int(max_chars * 0.25)
    mid_size = max_chars - head_size - tail_size

    head = content[:head_size]

    # Center the middle window
    mid_start = (len(content) // 2) - (mid_size // 2)
    mid = content[mid_start : mid_start + mid_size]

    tail = content[-tail_size:]

    separator = "\n\n[... Omitted for brevity ...]\n\n"
    return f"{head}{separator}{mid}{separator}{tail}"


# The marker the page-by-page extractor writes (chandra_extractor); text from
# another extractor has none and is cut at blank lines instead.
_PAGE_MARK = re.compile(r"(?m)^--- PAGE (\d+) ---$")


@dataclass(frozen=True)
class ContentWindow:
    """One slice of a document, small enough for a single LLM call."""

    text: str
    index: int  # 1-based
    total: int
    first_page: int | None
    last_page: int | None

    @property
    def is_part(self) -> bool:
        return self.total > 1

    def note(self, what: str) -> str:
        """Tell the model it reads one part of a longer document ('' for a whole one)."""
        if not self.is_part:
            return ""
        pages = (
            f", pages {self.first_page}-{self.last_page}"
            if self.first_page is not None
            else ""
        )
        return (
            f"This is PART {self.index} of {self.total} of a longer document{pages}. "
            f"{what}\n\n"
        )


def _segments(content: str, max_chars: int) -> list[tuple[int | None, str]]:
    """The document cut at page markers (else at blank lines) into pieces no larger
    than ``max_chars``, each with the page it starts on."""
    marks = list(_PAGE_MARK.finditer(content))
    if marks:
        bounds = [m.start() for m in marks] + [len(content)]
        pieces: list[tuple[int | None, str]] = [
            (int(m.group(1)), content[bounds[i] : bounds[i + 1]])
            for i, m in enumerate(marks)
        ]
        if bounds[0] > 0:
            # Text before the first marker belongs to the first page: it must not
            # become a window of its own ahead of the letterhead.
            pieces[0] = (pieces[0][0], content[: bounds[0]] + pieces[0][1])
    else:
        pieces = [(None, p) for p in re.split(r"(?<=\n\n)", content) if p]
    out: list[tuple[int | None, str]] = []
    for page, text in pieces:
        while len(text) > max_chars:
            cut = text.rfind("\n", 0, max_chars)
            cut = cut if cut > max_chars // 2 else max_chars
            out.append((page, text[:cut]))
            text = text[cut:]
        if text:
            out.append((page, text))
        else:
            logger.debug("Empty block at page %s while cutting the text", page)
    return out


def content_windows(
    doc: Document, max_chars: int = AI_CONTEXT_CHARS, max_windows: int = AI_MAX_WINDOWS
) -> list[ContentWindow]:
    """The document's text, in order, as windows of at most ``max_chars``.

    A document that fits is one window. A longer one is cut at page boundaries
    (blank lines when there are no page markers) into the fewest windows, filled
    evenly, so nothing is left unread. Beyond ``max_windows`` the rest is not
    read (each window is an LLM call); the windows then cover less than the text.
    """
    content = condense_image_descriptions(doc.content or "")
    if len(content) <= max_chars:
        pages = [int(m.group(1)) for m in _PAGE_MARK.finditer(content)]
        return [
            ContentWindow(
                content, 1, 1, pages[0] if pages else None, pages[-1] if pages else None
            )
        ]
    count = math.ceil(len(content) / max_chars)
    target = math.ceil(len(content) / count)
    grouped: list[list[tuple[int | None, str]]] = [[]]
    size = 0
    for piece in _segments(content, max_chars):
        if grouped[-1] and (size >= target or size + len(piece[1]) > max_chars):
            grouped.append([])
            size = 0
        grouped[-1].append(piece)
        size += len(piece[1])
    if len(grouped) > max_windows:
        logger.warning(
            "Doc %s: %d windows needed, reading the first %d (windows %d-%d are not read; "
            "the document is marked truncated)",
            doc.id,
            len(grouped),
            max_windows,
            max_windows + 1,
            len(grouped),
        )
        grouped = grouped[:max_windows]
    out = []
    for i, group in enumerate(grouped, start=1):
        numbered = [p for p, _ in group if p is not None]
        out.append(
            ContentWindow(
                "".join(t for _, t in group),
                i,
                len(grouped),
                numbered[0] if numbered else None,
                numbered[-1] if numbered else None,
            )
        )
    return out


def _is_department_misread(
    doc: Document, current_proc: Proceeding, extracted_az: str, db: Session
) -> bool:
    """The extracted Aktenzeichen differs from the proceeding's only in the department,
    and the bundle's other documents still agree with the proceeding.

    That reads as one misread digit, not a new instance: moving the whole
    bundle to a new proceeding (and closing the right one) on a single page's
    OCR would drag every sibling along. The ``az_conflict`` review flag asks
    the user to look instead. An Aktenzeichen the user confirmed is never doubted.
    """
    from app.services.ingestion.plausibility import az_department_variants

    if (doc.extraction_confidence or {}).get("az_court") == "user_set":
        return False
    if not doc.ingest_batch_id or not az_department_variants(
        extracted_az, current_proc.az_court
    ):
        return False
    return (
        db.query(Document.id)
        .filter(
            Document.ingest_batch_id == doc.ingest_batch_id,
            Document.id != doc.id,
            Document.proceeding_id == current_proc.id,
            Document.az_court == current_proc.az_court,
        )
        .first()
        is not None
    )


def _apply_proceeding_extraction(
    doc: Document, summary_data: dict, db: Session
) -> str | None:
    """Create or update the Proceeding for this document based on METADATA extraction.

    Returns a skip reason string, or None on success.
    """
    from app.services.ingestion.extractors import infer_court_level as _infer_level

    if not doc.case_id or doc.case_id == "_TRIAGE":
        return "no case assigned"

    # An exhibit's own Aktenzeichen belongs to whatever it copies, not to the
    # filing it is attached to: it never creates, forks or closes a proceeding.
    # (fill_proceeding_from_az still matches it to an existing one.)
    if family_context.is_exhibit(doc):
        return "exhibit: matched by its own AZ only"

    data = dict(summary_data)

    # Fallback: AI flagged not-court but metadata signals court origin.
    if (
        not doc.proceeding_id
        and not data.get("is_court_document")
        and doc.az_court
        and doc.originator_type == OriginatorType.COURT
        and _looks_like_court(doc.sender)
    ):
        inferred_level = _infer_level(doc.sender)
        court_name = (
            data.get("court_name")
            if _looks_like_court(data.get("court_name"))
            else (doc.sender if _looks_like_court(doc.sender) else None)
        )
        data = {
            **data,
            "is_court_document": True,
            "az_court": doc.az_court,
            "court_name": court_name,
            "court_level": data.get("court_level")
            or (inferred_level.value if inferred_level else None),
        }
        logger.info(
            "Doc %d: proceeding AI empty/uncertain — falling back to Document.az_court=%s.",
            doc.id,
            doc.az_court,
        )

    if not data.get("is_court_document"):
        return "not a court document"

    extracted_az = normalize_az_court(data.get("az_court"))
    # An Aktenzeichen the user typed or confirmed outranks what the AI reads.
    if doc.az_court and (doc.extraction_confidence or {}).get("az_court") == "user_set":
        extracted_az = doc.az_court

    # Secondary fallback: court doc but invalid AZ — use METADATA hint.
    if (
        not doc.proceeding_id
        and data.get("is_court_document")
        and not extracted_az
        and doc.az_court
        and doc.originator_type == OriginatorType.COURT
    ):
        extracted_az = normalize_az_court(doc.az_court)
        if extracted_az:
            logger.info(
                "Doc %d: invalid az_court=%r — falling back to Document.az_court=%s.",
                doc.id,
                data.get("az_court"),
                extracted_az,
            )

    extracted_level_str = data.get("court_level")
    try:
        extracted_level = (
            ProceedingCourtLevel(extracted_level_str.lower())
            if extracted_level_str
            else None
        )
    except ValueError:
        extracted_level = None

    if proceeding_user_set(doc):
        # A person filed (or cleared) this document's proceeding: neither
        # match, create, fork nor rename one for it.
        return "proceeding set by user"

    if not doc.proceeding_id:
        existing = None
        if extracted_az:
            existing = (
                db.query(Proceeding)
                .filter(
                    Proceeding.case_id == doc.case_id,
                    Proceeding.az_court == extracted_az,
                )
                .first()
            )
        if existing:
            set_proceeding(db, doc, existing.id)
        else:
            placeholder = None
            if extracted_az:
                placeholder = (
                    db.query(Proceeding)
                    .filter(
                        Proceeding.case_id == doc.case_id,
                        Proceeding.court_name.in_(
                            ["General", "Unknown Court", "Außergerichtlich"]
                        ),
                        Proceeding.az_court.is_(None),
                    )
                    .first()
                )
            if placeholder:
                placeholder.az_court = extracted_az
                if extracted_level:
                    placeholder.court_level = extracted_level
                if data.get("court_name") and _looks_like_court(data.get("court_name")):
                    placeholder.court_name = data["court_name"]
                if data.get("subject_matter") and not placeholder.subject_matter:
                    placeholder.subject_matter = data["subject_matter"]
                set_proceeding(db, doc, placeholder.id)
            elif extracted_az:
                new_proc = Proceeding(
                    case_id=doc.case_id,
                    court_name=data.get("court_name")
                    if _looks_like_court(data.get("court_name"))
                    else "Unknown Court",
                    court_level=extracted_level or ProceedingCourtLevel.AG,
                    az_court=extracted_az,
                    subject_matter=data.get("subject_matter"),
                    status=ProceedingStatus.ACTIVE,
                    started_at=datetime.now(UTC),
                    is_draft=True,
                )
                db.add(new_proc)
                db.flush()
                set_proceeding(db, doc, new_proc.id)
            else:
                return "no az extracted"

        # Infer case type from the AZ letter code (e.g. "3 F 426/25" → FAMILY)
        if extracted_az and doc.case_id:
            from app.models.database import Case
            from app.services.case_service import _maybe_set_case_type_from_az

            parent_case = db.query(Case).filter(Case.id == doc.case_id).first()
            if parent_case:
                _maybe_set_case_type_from_az(parent_case, extracted_az)

        return None

    current_proc = (
        db.query(Proceeding).filter(Proceeding.id == doc.proceeding_id).first()
    )
    if not current_proc:
        return "proceeding not found"
    # A new instance needs a different Aktenzeichen. The court level alone never
    # forks one: the same AZ is the same proceeding, and a level the model
    # misreads (or "other") must not close it and strand its documents.
    is_new_instance = bool(
        extracted_az
        and current_proc.az_court
        and extracted_az != current_proc.az_court
        and not _is_department_misread(doc, current_proc, extracted_az, db)
    )

    if is_new_instance:
        existing_match = None
        if extracted_az:
            existing_match = (
                db.query(Proceeding)
                .filter(
                    Proceeding.case_id == current_proc.case_id,
                    Proceeding.az_court == extracted_az,
                    Proceeding.id != current_proc.id,
                )
                .first()
            )

        if existing_match:
            new_proc = existing_match
            if current_proc.az_court != extracted_az:
                current_proc.status = ProceedingStatus.CLOSED
                current_proc.ended_at = datetime.now(UTC)
        else:
            new_proc = Proceeding(
                case_id=current_proc.case_id,
                court_name=data.get("court_name")
                if _looks_like_court(data.get("court_name"))
                else "Unknown Court",
                court_level=extracted_level or ProceedingCourtLevel.AG,
                az_court=extracted_az,
                subject_matter=data.get("subject_matter"),
                status=ProceedingStatus.ACTIVE,
                started_at=datetime.now(UTC),
                is_draft=True,
            )
            db.add(new_proc)
            current_proc.status = ProceedingStatus.CLOSED
            current_proc.ended_at = datetime.now(UTC)
            db.flush()

        set_proceeding(db, doc, new_proc.id)
        # Members of the family without an AZ of their own follow the document
        # into the new instance; the bundle follows its documents.
        for member in family_context.family_members(db, doc):
            if (
                member.id != doc.id
                and not family_context.own_az(member)
                and member.confirmed_at is None
            ):
                set_proceeding(db, member, new_proc.id)
        if doc.ingest_batch:
            from app.services.proceeding_rematch import sync_batch_proceeding

            sync_batch_proceeding(db, doc.ingest_batch)
    else:
        if not current_proc.az_court and extracted_az:
            current_proc.az_court = extracted_az
        extracted_court_name = data.get("court_name")
        if (
            (
                not current_proc.court_name
                or current_proc.court_name
                in ("Unknown Court", "General", "Außergerichtlich")
            )
            and extracted_court_name
            and _looks_like_court(extracted_court_name)
        ):
            current_proc.court_name = extracted_court_name
        if not current_proc.subject_matter and data.get("subject_matter"):
            current_proc.subject_matter = data.get("subject_matter")
        if (
            extracted_level
            and extracted_level != ProceedingCourtLevel.OTHER
            and (
                current_proc.court_level == ProceedingCourtLevel.OTHER
                or current_proc.court_name
                in ("Unknown Court", "General", "Außergerichtlich")
            )
        ):
            current_proc.court_level = extracted_level

    # Infer case type from the AZ letter code whenever we have one
    if extracted_az and doc.case_id:
        from app.models.database import Case
        from app.services.case_service import _maybe_set_case_type_from_az

        parent_case = db.query(Case).filter(Case.id == doc.case_id).first()
        if parent_case:
            _maybe_set_case_type_from_az(parent_case, extracted_az)

    return None


_GENERIC_FILENAME_RE = re.compile(r"^(email_body_|attachment_)", re.IGNORECASE)


def _filename_hint(filename: str | None) -> str | None:
    """The file's name, unless it is one the ingest made up."""
    if not filename or _GENERIC_FILENAME_RE.match(filename):
        return None
    return filename


def enrich_document_with_ai(doc: Document, summary_data: dict, db: Session) -> None:
    """Refine document properties based on deep AI extraction."""
    from app.models.database import Case
    from app.models.enums import parse_originator_type
    from app.services.ingestion.service import (
        refresh_bundle_review_reasons,
        refresh_review_reasons,
    )
    from app.services.intelligence._court_identity import reconcile_ai_fields

    # Resolve self-contradictions in the AI output before writing any fields.
    # Mutates summary_data in place; logs any rule that fired.
    reconcile_ai_fields(doc, summary_data)

    # 1. Update core fields (AI is authoritative, except where the user has
    #    already set the value in triage: confirm_document stamps those
    #    "user_set" and a re-run must not undo them).
    user_set = {
        key
        for key, val in (doc.extraction_confidence or {}).items()
        if val == "user_set"
    }

    sender_raw = summary_data.get("sender")
    cleaned_sender = _sanitize_sender(sender_raw)
    if cleaned_sender and "sender" not in user_set:
        conf = doc.extraction_confidence or {}
        if (
            cleaned_sender != doc.sender
            and conf.get("sender") == EMAIL_HEADER_CONFIDENCE
        ):
            # The AI read a better sender than the header: the value is its own now.
            doc.extraction_confidence = {k: v for k, v in conf.items() if k != "sender"}
        doc.sender = cleaned_sender

    header_set = {
        key
        for key, val in (doc.extraction_confidence or {}).items()
        if val == EMAIL_HEADER_CONFIDENCE
    }

    # The user's own mail is OWN by its From address (set at ingest): the model's
    # reading of the text does not override a fact the headers prove.
    parsed_ot = parse_originator_type(summary_data.get("originator_type"))
    if (
        parsed_ot is not None
        and "originator_type" not in user_set
        and "originator_type" not in header_set
    ):
        doc.originator_type = parsed_ot
    if (
        summary_data.get("issued_date")
        and "issued_date" not in user_set
        and "issued_date" not in header_set
    ):
        raw_date = str(summary_data["issued_date"]).strip()
        parsed_date = None
        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
            try:
                parsed_date = datetime.strptime(raw_date[:10], fmt)
                break
            except ValueError:
                pass
        if parsed_date is None:
            # ISO-8601 with time component: "2025-03-11T00:00:00"
            try:
                parsed_date = datetime.fromisoformat(raw_date)
            except ValueError:
                pass
        # The model can pick a birth date off a subject line: never stored.
        presence = (
            date_presence(parsed_date, doc.content or "")
            if parsed_date is not None
            else None
        )
        if parsed_date is not None and presence != "birthdate":
            # A date already read from the text outranks one the model cannot
            # show in it (it can slip a year).
            unverifiable = presence == "absent"
            if doc.issued_date is None or not unverifiable:
                doc.issued_date = parsed_date.replace(tzinfo=UTC)
            else:
                # A weak regex date (first date in the text, or the file name's)
                # yields to a model date the file name agrees with; a date in
                # neither text nor file name is still not used.
                filename = doc.original_filename or (
                    os.path.basename(doc.file_path) if doc.file_path else ""
                )
                from_name = plausible_filename_date(filename)
                if (
                    from_name is not None
                    and from_name.date() == parsed_date.date()
                    and issued_date_is_weak(
                        doc.content or "", filename, doc.issued_date
                    )
                ):
                    doc.issued_date = parsed_date.replace(tzinfo=UTC)

    # 2. Update confidence scores — only accept schema keys; drop unknown ones
    #    (e.g. case_id) so prompt drift can't inject bogus confidence values.
    _KNOWN_CONF_KEYS = {
        "sender",
        "issued_date",
        "originator_type",
        "az_court",
        "internal_id",
        "title",
    }
    ai_conf = summary_data.get("confidence")
    if ai_conf and isinstance(ai_conf, dict):
        new_conf = dict(doc.extraction_confidence or {})
        # A grade on a field the model left empty says nothing; drop it rather
        # than let "low" on an absent reference raise a review flag.
        empty_keys = {
            key for key in ("az_court", "internal_id") if not summary_data.get(key)
        }
        for key, val in ai_conf.items():
            if not isinstance(val, str):
                continue
            v = val.strip().lower()
            if v not in ("high", "medium", "low"):
                continue
            if key not in _KNOWN_CONF_KEYS or key in user_set or key in header_set:
                continue
            if key in empty_keys:
                new_conf.pop(key, None)
                continue
            new_conf[key] = v
        doc.extraction_confidence = new_conf

    # Update intelligence flags in meta
    new_meta = dict(doc.meta or {})
    # Code compares references: "3 F 1221/26" vs "003 F 1221/26" is formatting.
    contradictions = [
        n
        for n in summary_data.get("contradictions") or []
        if not reference_format_only(str(n))
    ]
    if contradictions:
        new_meta["contradiction_notes"] = contradictions
        # The user dismissed these notes; only genuinely new ones re-raise it.
        new_meta["ai_contradiction"] = not _already_acknowledged(
            contradictions, new_meta.get("contradiction_acknowledged")
        )
    else:
        new_meta["ai_contradiction"] = False

    doc.meta = new_meta

    # 3. Auto-Triage: internal_id leads (Case.id is primary identity per CLAUDE.md);
    #    az_court (Proceeding.az_court) is secondary context used as fallback.
    az_court = normalize_az_court(summary_data.get("az_court"))
    # The model sometimes returns the firm's whole reference ("8441/25 L02 RS
    # D4/2247-25") or an unrelated number; only the leading file number
    # identifies the matter, and anything else must not create a draft case.
    internal_id = normalize_internal_id(summary_data.get("internal_id"))
    ai_case_title = summary_data.get("case_title")
    # Discard case_title when it's just the internal_id echoed back (prompt drift)
    if ai_case_title and internal_id and ai_case_title.strip() == internal_id:
        ai_case_title = None

    # Persist the extracted reference so the triage form can display and edit it
    # independently of whether auto-triage resolves to an existing Case.
    if internal_id and not doc.internal_id:
        doc.internal_id = internal_id
    if az_court and not doc.az_court:
        doc.az_court = az_court

    # A case taken over from the family yields to the document's own reference,
    # except for an exhibit: whatever matter it copies, it is evidence in the
    # filing it is attached to and belongs to that filing's case.
    if (
        doc.case_id == "_TRIAGE" or family_context.case_source(doc) == "inherited"
    ) and not family_context.is_exhibit(doc):
        from app.models.database import User
        from app.services import access_service

        owner = db.get(User, doc.owner_id) if doc.owner_id is not None else None
        editable = access_service.editable_case_ids(db, owner)

        matching_case = None
        matching_proceeding = None

        if internal_id:
            matching_case = db.query(Case).filter(Case.id == internal_id).first()
            if matching_case:
                if az_court:
                    matching_proceeding = (
                        db.query(Proceeding)
                        .filter(
                            Proceeding.case_id == matching_case.id,
                            Proceeding.az_court == az_court,
                        )
                        .first()
                    )
                else:
                    # Pre-trial correspondence with no court Aktenzeichen:
                    # attach to the case's existing pre-trial proceeding (az_court is None)
                    matching_proceeding = (
                        db.query(Proceeding)
                        .filter(
                            Proceeding.case_id == matching_case.id,
                            Proceeding.az_court.is_(None),
                        )
                        .order_by(Proceeding.id.asc())
                        .first()
                    )

        if not matching_case and az_court:
            # internal_id/az_court came straight out of AI-extracted document
            # text — the same "sniffed from content" vector ingest_file's/
            # _apply_script_extractors' guards close. Filtering by editable
            # case ids *inside* the query (rather than checking after
            # .first()) matters here: an Aktenzeichen is shared by both
            # sides of the same lawsuit, so an unfiltered query could match
            # a different user's Proceeding row first and shadow the
            # owner's own legitimate match.
            proc_query = db.query(Proceeding).filter(Proceeding.az_court == az_court)
            if editable is not None:
                proc_query = proc_query.filter(Proceeding.case_id.in_(editable))
            matching_proceeding = proc_query.first()
            if matching_proceeding:
                matching_case = matching_proceeding.case

        # A match against an existing case the doc's owner can't edit (the
        # internal_id path above isn't pre-filtered like az_court is, since
        # Case.id is a primary key — no shadowing is possible there, a plain
        # post-fetch check is enough) must not move the doc there, and must
        # not fall through to the auto-create-draft branch either:
        # get_or_create_case_from_reference does its own `Case.id ==
        # internal_id` lookup, which would just re-find and reattach the
        # same blocked case (a `Case.id` collision can't create a second row
        # with that id).
        case_access_denied = False
        if matching_case and not (editable is None or matching_case.id in editable):
            case_access_denied = True
            matching_case = None
            matching_proceeding = None

        if matching_case:
            doc.case_id = matching_case.id
            sync_derived_case(db, doc)
            if matching_proceeding:
                set_proceeding(db, doc, matching_proceeding.id)
            logger.info(
                f"AI Auto-Triage: moved doc {doc.id} to case {matching_case.id}"
                + (
                    f" / proceeding {matching_proceeding.id}"
                    if matching_proceeding
                    else ""
                )
            )
            family_context.mark_case(doc, None)
            family_context.propagate(db, doc)

        elif internal_id and not case_access_denied:
            # No existing case matched — auto-create a draft for user confirmation.
            from app.services.case_service import get_or_create_case_from_reference

            batch_subject = doc.ingest_batch.subject if doc.ingest_batch else None

            # Prefer AI-extracted court_name; fall back to sender heuristic.
            court_name_for_proc = (
                summary_data.get("court_name")
                if _looks_like_court(summary_data.get("court_name"))
                else (
                    doc.sender
                    if (doc.sender and infer_court_level(doc.sender) is not None)
                    else None
                )
            )

            draft_case, draft_proc, created = get_or_create_case_from_reference(
                db,
                internal_id=internal_id,
                az_court=az_court,
                court_name=court_name_for_proc,
                batch_subject=batch_subject,
                ai_case_title=ai_case_title,
                is_draft=True,
                # AI-auto-created draft cases are owned by whoever ingested the
                # document (so they appear in that user's case directory).
                owner_id=doc.owner_id,
            )
            db.flush()
            doc.case_id = draft_case.id
            sync_derived_case(db, doc)
            if draft_proc:
                set_proceeding(db, doc, draft_proc.id)
            family_context.mark_case(doc, None)
            family_context.propagate(db, doc)
            if created:
                logger.info(
                    f"AI Auto-Triage: draft case {draft_case.id} created for doc {doc.id}"
                )

    # 4. Re-evaluate review status
    refresh_review_reasons(doc, db, commit=False)
    # A new Aktenzeichen can put the bundle's other documents in conflict.
    refresh_bundle_review_reasons(doc, db, commit=False)

    # 5. Create/update Proceeding (merged from former PROCEEDING_ANALYSIS stage).
    #    Must run after auto-triage above so doc.case_id is set.
    skip_reason = _apply_proceeding_extraction(doc, summary_data, db)
    if skip_reason:
        logger.debug("Doc %d: proceeding extraction skipped: %s", doc.id, skip_reason)
    # A letter the model didn't read as a court document (a Begleitschreiben)
    # still carries the Aktenzeichen of a proceeding the case already has.
    from app.services.proceeding_rematch import (
        fill_proceeding_from_az,
        sync_batch_proceeding,
    )

    fill_proceeding_from_az(db, doc)
    # Deliberately not folded into the earlier calls: the proceeding extraction
    # above may have created or matched a proceeding the family has not seen yet.
    family_context.propagate(db, doc)
    sync_batch_proceeding(db, doc.ingest_batch)
    # The extraction above may have filed the document (and family members
    # without an Aktenzeichen) under a proceeding after the refresh in step 4.
    from app.services.ingestion.service import apply_review_reasons

    affected = {doc.id: doc}
    for member in family_context.family_members(db, doc):
        affected[member.id] = member
    for member in affected.values():
        apply_review_reasons(member)

    # 6. AI case_type fallback — only fires when AZ inference (step 5) left the
    #    case at the CIVIL default AND the AI extracted a non-CIVIL type from text.
    ai_ct_raw = summary_data.get("case_type")
    if ai_ct_raw and doc.case_id and doc.case_id != "_TRIAGE":
        from app.models.database import Case
        from app.models.enums import CaseType, parse_case_type

        parsed_ct = parse_case_type(ai_ct_raw)
        if parsed_ct and parsed_ct != CaseType.CIVIL:
            ai_case = db.query(Case).filter(Case.id == doc.case_id).first()
            if ai_case and ai_case.case_type == CaseType.CIVIL:
                ai_case.case_type = parsed_ct
                if parsed_ct == CaseType.FAMILY and ai_case.assume_worst_case is True:
                    ai_case.assume_worst_case = False
                logger.info(
                    "Doc %d: AI inferred case_type=%s for case %s",
                    doc.id,
                    parsed_ct,
                    doc.case_id,
                )


def generate_summary_sync(doc: Document, db=None, model: str = "") -> dict:
    """Synchronous version of generate_summary using configured AI provider."""
    cfg = get_chat_config(db)
    content_preview = get_content_preview(doc, AI_CONTEXT_CHARS)

    # Heuristic hints for verification
    batch_subject = None
    batch_sender_email = None
    if doc.ingest_batch_id and db is not None:
        from app.models.database import IngestBatch

        row = (
            db.query(IngestBatch.subject, IngestBatch.sender_email)
            .filter(IngestBatch.id == doc.ingest_batch_id)
            .first()
        )
        if row:
            batch_subject, batch_sender_email = row
    content_for_hints = doc.content or ""

    # Only what the page itself carries: a proceeding's stored AZ (inherited by an
    # exhibit from its filing, and in normalised form) is not a regex finding, and
    # fed back as one it makes the model "contradict" the page.
    az_hint = doc.az_court
    internal_id_hint = (
        doc.internal_id
        if doc.internal_id
        else extract_internal_id(content_for_hints)["value"]
    )

    hints = {
        "az_court": az_hint,
        "internal_id": internal_id_hint,
        # sender intentionally omitted: the regex-extracted sender is frequently
        # the email address (info@haidlfunk.de) or the court Eingangsstempel,
        # neither of which is the letterhead organization. Feeding it back biases
        # the AI toward emitting that value instead of reading the letterhead.
        # Mirrors the rationale for omitting `originator` and `issued_date`.
        "email_subject": batch_subject if batch_sender_email else None,
        "filename": _filename_hint(doc.original_filename),
    }
    hints = {k: v for k, v in hints.items() if v is not None}

    prompt = ""

    # Inject known-party identity context so the AI can resolve originator_type
    # correctly even when the email sender domain doesn't match the document author.
    from app.services.case_service import get_case_opposing_parties
    from app.services.user_settings_service import get_party_identity

    party_identity = get_party_identity(db) if db is not None else {}
    case_opposing = (
        get_case_opposing_parties(doc.case_id, db)
        if db is not None and doc.case_id
        else []
    )
    party_block = format_party_context(
        own_self=party_identity.get("own_self", ""),
        own_parties=party_identity.get("own_parties", []),
        opposing_parties=case_opposing,
    )
    if party_block:
        prompt += party_block + "\n\n"

    if db is not None:
        filing_block = family_context.filing_context(db, doc)
        if filing_block:
            prompt += filing_block + "\n"

    if hints:
        prompt += f"### Heuristic Hints (found by regex, please verify):\n{json.dumps(hints, indent=2)}\n\n"
    from app.services.intelligence.email_context import forwarding_context

    prompt += forwarding_context(db, doc)
    prompt += f"### Document Content Preview:\n{fence(content_preview, 'document')}"

    try:
        result = call_json_ai(
            system_prompt=PHASE1_METADATA_SYSTEM,
            user_prompt=prompt,
            options=STAGE_OPTIONS["metadata"],
            debug_label=f"doc_{doc.id}_sync",
            schema=Phase1Metadata,
            model=model or cfg.summary_model,
            db=db,
            ingest_batch_id=doc.ingest_batch_id,
            case_id=doc.case_id,
            two_pass=True,
            # Per-doc stage: suppress the case-narrative preamble (Issue #5).
            include_user_context=False,
        )
    except ValueError as e:
        if "empty response" in str(e):
            logger.info(
                "Doc %s metadata: empty AI response (thinking-only) — retrying without thinking",
                doc.id,
            )
            result = call_json_ai(
                system_prompt=PHASE1_METADATA_SYSTEM,
                user_prompt=prompt,
                options=STAGE_OPTIONS["metadata"],
                debug_label=f"doc_{doc.id}_syncretry",
                schema=Phase1Metadata,
                model=model or cfg.summary_model,
                db=db,
                ingest_batch_id=doc.ingest_batch_id,
                case_id=doc.case_id,
                suppress_thinking=True,
                two_pass=True,
                include_user_context=False,
            )
        else:
            raise
    logger.debug(f"AI response parsed for '{doc.title}'")
    return result.model_dump()


def _summarize_document_sync(doc_id: int, db: Session) -> Document | None:
    """Synchronous wrapper for fire-and-forget background summary generation.

    Returns None only when doc_id doesn't resolve to a row (e.g. deleted
    between task dispatch and execution). When the doc exists but has no
    content or failed conversion, the (unmodified) Document is still
    returned — AI summarization is just skipped.
    """
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc or not doc.content or doc.content.startswith("Conversion failed:"):
        return doc

    # Reset to original filename before each metadata run so that AI-enriched
    # titles from prior runs don't anchor the next extraction pass.
    if slice_title := (doc.meta or {}).get("slice_title"):
        # A title the user set on the part since the split stays.
        if (doc.extraction_confidence or {}).get("title") != "user_set":
            doc.title = slice_title
    elif (
        doc.original_filename
        and (doc.extraction_confidence or {}).get("title") != "user_set"
    ):
        from app.services.ingestion.service import extract_clean_title

        doc.title = extract_clean_title(doc.original_filename, doc.content)

    db.commit()

    try:
        summary_data = generate_summary_sync(doc, db=db)

        # Phase 1: only apply metadata fields (az_court, sender, issued_date, originator_type)
        # The 3-bullet ai_summary is now written by Phase 4 document_enricher
        enrich_document_with_ai(doc, summary_data, db)
    except Exception as e:
        logger.error(
            f"Failed to generate summary for doc {doc_id} (sync): {describe_exception(e)}",
            exc_info=True,
        )
        if not doc.ai_summary_created_at:
            # Only stamp a placeholder error when there's no real summary
            # yet. ai_summary_created_at is set exclusively by the ENRICH
            # stage's document_enricher — a later METADATA retry (e.g. after
            # a full pipeline retry) failing must not clobber a valid
            # 3-bullet summary ENRICH already produced.
            doc.ai_summary = {"error": describe_exception(e)}
        db.commit()
        raise

    db.commit()
    db.refresh(doc)
    return doc
