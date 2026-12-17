"""Turn a scanned multi-page PDF into separate documents at user-chosen cuts."""

from __future__ import annotations

import hashlib
import logging
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.config import CELERY_TASK_TIME_LIMIT
from app.core.paths import resolve_storage_path, to_storage_path
from app.core.timezone import ensure_utc, now_utc
from app.models.database import (
    ActionItem,
    BatchSubGroup,
    ClaimEvidence,
    Conversation,
    Document,
    DocumentPin,
    DocumentRelationship,
    IngestBatch,
    UserReaction,
)
from app.models.enums import (
    ActionItemStatus,
    DocumentRole,
    IngestBatchStatus,
    RelationshipConfidence,
    RelationshipType,
)
from app.repositories.document_relationship import insert_edge_if_absent
from app.schemas.slicing import CutKind, SliceCut, SuggestedCut
from app.services import family_context
from app.services.ingestion import page_text

logger = logging.getLogger(__name__)

# ``Document.meta`` key of the cuts an agent suggested (see ``suggest_cuts``).
SPLIT_SUGGESTION_KEY = "split_suggestion"


class Unsliceable(ValueError):
    """Not a PDF with more than one page."""


class SlicingPreparing(ValueError):
    """The split proposal of this document is being computed right now."""


def require_sliceable(doc: Document) -> None:
    """Raise :class:`Unsliceable` unless the document can be split."""
    if not (doc.file_path or "").lower().endswith(".pdf") or (doc.page_count or 0) < 2:
        raise Unsliceable("Only a PDF with more than one page can be split.")


def is_stale(slicing: dict) -> bool:
    """A "preparing" mark whose task was lost: older than any task may run.

    Celery kills a task at CELERY_TASK_TIME_LIMIT, so a mark older than that has
    no live task behind it (the clock is the dispatch time the API stamped).
    """
    try:
        stamped = ensure_utc(datetime.fromisoformat(slicing["dispatched_at"]))
    except KeyError, ValueError, TypeError:
        return True
    return stamped is None or stamped < now_utc() - timedelta(
        seconds=CELERY_TASK_TIME_LIMIT
    )


def suggested_cuts(suggestion: dict) -> list[dict[str, Any]]:
    """A stored suggestion as the ``proposed_cuts`` of a split review."""
    return [
        {
            "page": c["page"],
            "confidence": "high",
            "kind": c["kind"],
            "notes": c.get("note"),
        }
        for c in suggestion["cuts"]
    ]


def suggest_cuts(
    db: Session, doc: Document, cuts: list[SuggestedCut], agent_token_id: int
) -> bool:
    """Store an agent's suggestion for where to split ``doc``; True when a ready
    review now shows it (otherwise the next preparation uses it).

    Replaces an earlier suggestion. Splits nothing, releases no hold and starts
    no task. Raises :class:`Unsliceable`, :class:`SlicingPreparing` or
    ``ValueError`` for pages that cannot open a new part. Commits nothing: the
    caller commits it together with its audit row, which releases the row lock.
    """
    require_sliceable(doc)
    pages = [c.page for c in cuts]
    if len(set(pages)) != len(pages):
        raise ValueError("Each page may be given only once.")
    if not all(2 <= page <= doc.page_count for page in pages):
        raise ValueError(
            f"A new part starts on a page from 2 to {doc.page_count}, the page count."
        )
    locked = db.query(Document).filter(Document.id == doc.id).with_for_update().one()
    db.refresh(locked)
    meta = dict(locked.meta or {})
    slicing = meta.get("slicing") or {}
    if slicing.get("status") == "preparing" and not is_stale(slicing):
        raise SlicingPreparing(
            "The split review is being prepared right now; try again later."
        )
    suggestion = {
        "cuts": [c.model_dump() for c in sorted(cuts, key=lambda c: c.page)],
        "page_count": locked.page_count,
        "agent_token_id": agent_token_id,
        "suggested_at": now_utc().isoformat(),
    }
    meta[SPLIT_SUGGESTION_KEY] = suggestion
    ready = slicing.get("status") == "ready"
    if ready:
        meta["slicing"] = {
            **slicing,
            "proposed_cuts": suggested_cuts(suggestion),
            "suggested_by_agent": True,
            # The unchecked page breaks were the replaced proposal's.
            "ai_failed": 0,
        }
    locked.meta = meta
    db.flush()
    return ready


class SlicingFailed(RuntimeError):
    """A slice could not be written; everything written so far was removed."""


class SourceInFlight(ValueError):
    """The document, or a sibling in its batch, is still being processed."""


class SourceHasUserData(ValueError):
    """The document carries work of the user (or an agent) that a split would lose."""

    def __init__(self, reasons: list[str]):
        super().__init__(
            "The document has your own work attached: " + ", ".join(reasons)
        )
        self.reasons = reasons


class SourceHasUserEdits(SourceHasUserData):
    """Only edited fields stand in the way; the user may give them up."""


def confirm_slices(
    db: Session,
    batch: IngestBatch,
    cuts: list[SliceCut],
    discard: list[int] | None = None,
) -> list[int]:
    """Split the batch's source PDF after each page in ``cuts``.

    Creates one ``_TRIAGE`` document per slice and groups them into bundles: a
    ``letter`` cut opens a new bundle; ``forwarded`` and ``attachment`` cuts add
    the next part to the current one (the first part always opens the first
    bundle). Pages in ``discard`` are left out of every part; a part left with no
    pages is skipped and its kind carries to the next kept part if it ranks
    higher. A bundle of several parts gets its first part as cover letter and the
    rest as enclosures: a forwarded letter of the cover letter, an attachment of
    the letter before it. Each bundle becomes a ``BatchSubGroup``, so the
    structure is the user's and batch analysis leaves roles alone. Flips the batch to OPEN
    and returns the new document ids. The caller dispatches processing and must
    hold the batch row lock. Raises ``ValueError`` when the batch cannot be
    sliced and :class:`SlicingFailed` when writing fails (slice files are
    cleaned up).
    """
    if batch.status != IngestBatchStatus.AWAITING_SLICING:
        raise ValueError("Batch is not awaiting slicing")
    slicing_meta = (batch.meta or {}).get("slicing", {})
    page_count = slicing_meta.get("page_count", 0)
    if not page_count:
        raise ValueError("Batch slicing metadata missing")
    _, kept = _plan_parts(page_count, cuts, discard)
    if not batch.raw_source_path:
        raise ValueError("Source PDF no longer available")
    pdf_path = resolve_storage_path(batch.raw_source_path)
    if not pdf_path.exists():
        raise ValueError("Source PDF no longer available")

    # Uploads are stored as original.pdf; the batch subject keeps the real name.
    base_name = Path(batch.subject).stem if batch.subject else pdf_path.stem

    import pypdfium2 as pdfium

    docs_to_process: list[Document] = []
    written_slice_paths: list[Path] = []

    try:
        src_pdf = pdfium.PdfDocument(str(pdf_path))

        parts: list[tuple[Document, CutKind]] = []
        for slice_idx, (page_indices, kind) in enumerate(kept):
            slice_pdf = pdfium.PdfDocument.new()
            slice_pdf.import_pages(src_pdf, page_indices)

            slice_filename = pdf_path.parent / f"slice_{slice_idx + 1}.pdf"
            slice_pdf.save(str(slice_filename))
            slice_pdf.close()
            written_slice_paths.append(slice_filename)

            slice_bytes = slice_filename.read_bytes()
            content_hash = hashlib.sha256(slice_bytes).hexdigest()

            doc = Document(
                title=f"{base_name} – Part {slice_idx + 1}",
                owner_id=batch.owner_id,  # sliced docs inherit the batch's owner
                file_path=to_storage_path(slice_filename),
                original_filename=slice_filename.name,
                content_hash=content_hash,
                case_id="_TRIAGE",
                ingest_batch_id=batch.id,
                meta={
                    "slice_range": [page_indices[0] + 1, page_indices[-1] + 1],
                    "pages": [p + 1 for p in page_indices],
                },
                page_count=len(page_indices),
            )
            from app.services.pipeline_status import initialize as _pipeline_init

            db.add(doc)
            db.flush()
            _pipeline_init(doc, batched=True, db=db)
            docs_to_process.append(doc)
            parts.append((doc, kind))

        src_pdf.close()

        _wire_bundles(db, batch.id, _group_bundles(parts))

        batch.status = IngestBatchStatus.OPEN
        db.commit()

    except Exception as exc:
        db.rollback()
        # The DB rows for these slices are gone (rolled back), but the slice
        # PDFs already written to disk are not — remove them so a retry
        # doesn't inherit stale/orphaned files from this failed attempt.
        for path in written_slice_paths:
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass
        raise SlicingFailed(f"Slicing failed: {exc}") from exc

    return [d.id for d in docs_to_process]


# A higher rank opens a higher level of the family.
_KIND_RANK: dict[CutKind, int] = {"attachment": 0, "forwarded": 1, "letter": 2}


def _plan_parts(
    page_count: int, cuts: list[SliceCut], discard: list[int] | None
) -> tuple[set[int], list[tuple[list[int], CutKind]]]:
    """Turn cuts and discarded pages into the parts to write.

    Returns the discarded pages and, per kept part, its 0-based page indices and
    kind. The first kept part is always a ``letter``. A part left with no pages is
    skipped and its kind carries to the next kept part if it ranks higher.
    """
    kinds: dict[int, CutKind] = {}
    for cut in cuts:
        if 1 <= cut.page < page_count:
            kinds.setdefault(cut.page, cut.kind)
    cut_positions = sorted(kinds)
    discard_set = {p for p in discard or [] if 1 <= p <= page_count}
    if len(discard_set) >= page_count:
        raise ValueError("Every page is discarded; nothing to slice")

    boundaries = [0] + cut_positions + [page_count]
    kept: list[tuple[list[int], CutKind]] = []
    carried: CutKind = "attachment"
    for slice_idx in range(len(boundaries) - 1):
        kind: CutKind = "letter" if slice_idx == 0 else kinds[boundaries[slice_idx]]
        kind = max(kind, carried, key=_KIND_RANK.__getitem__)
        indices = [
            p - 1
            for p in range(boundaries[slice_idx] + 1, boundaries[slice_idx + 1] + 1)
            if p not in discard_set
        ]
        if not indices:
            carried = kind
            continue
        kept.append((indices, kind))
        carried = "attachment"
    return discard_set, kept


class _Member(NamedTuple):
    doc: Document
    kind: CutKind
    # The part of the same bundle it hangs under; None for the bundle's lead.
    parent: Document | None


def _group_bundles(parts: list[tuple[Document, CutKind]]) -> list[list[_Member]]:
    """Group the parts (in page order) into bundles and give each its parent: a
    forwarded letter hangs under the bundle's covering letter, an attachment under
    the letter or forwarded letter before it."""
    bundles: list[list[_Member]] = []
    anchor: Document | None = None
    for doc, kind in parts:
        if kind == "letter" or anchor is None:
            bundles.append([_Member(doc, kind, None)])
            anchor = doc
        elif kind == "forwarded":
            bundles[-1].append(_Member(doc, kind, bundles[-1][0].doc))
            anchor = doc
        else:
            bundles[-1].append(_Member(doc, kind, anchor))
    return bundles


def _enclose(db: Session, parent: Document, child: Document, notes: str) -> None:
    child.role = DocumentRole.ENCLOSURE
    child.parent_id = parent.id
    insert_edge_if_absent(
        db,
        from_document_id=parent.id,
        to_document_id=child.id,
        relationship_type=RelationshipType.ENCLOSES,
        confidence=RelationshipConfidence.USER_CREATED,
        notes=notes,
    )


def _wire_bundles(db: Session, batch_id: int, bundles: list[list[_Member]]) -> None:
    """Roles, parent links, ENCLOSES edges and one sub-group per bundle."""
    grouped = sum(len(members) for members in bundles) > 1
    for order, members in enumerate(bundles):
        lead = members[0].doc
        lead.role = (
            DocumentRole.COVER_LETTER if len(members) > 1 else DocumentRole.STANDALONE
        )
        for doc, kind, parent in members[1:]:
            assert parent is not None  # only the lead has none
            _enclose(db, parent, doc, f"scan slicing: {kind}")
        if grouped:
            group = BatchSubGroup(batch_id=batch_id, label=None, sort_order=order)
            db.add(group)
            db.flush()
            for pos, (doc, _, _) in enumerate(members):
                doc.sub_group_id = group.id
                doc.sub_group_sort_order = pos


def _edited_fields(doc: Document) -> list[str]:
    """Fields the user set by hand that a split would lose.

    The case carries over to the parts, and the title describes the whole
    packet, so neither counts.
    """
    return sorted(
        key
        for key, value in (doc.extraction_confidence or {}).items()
        if key not in ("case_id", "role", "title") and value == "user_set"
    )


def user_data_reasons(db: Session, doc: Document) -> list[str]:
    """What on ``doc`` was made by a person or an agent, not by the pipeline."""
    reasons: list[str] = []
    if db.query(Document.id).filter(Document.parent_id == doc.id).first():
        reasons.append("enclosures")
    if db.query(DocumentPin.id).filter(DocumentPin.document_id == doc.id).first():
        reasons.append("pins")
    if db.query(UserReaction.id).filter(UserReaction.document_id == doc.id).first():
        reasons.append("reactions")
    human = (
        RelationshipConfidence.USER_CONFIRMED,
        RelationshipConfidence.USER_CREATED,
    )
    if (
        db.query(ClaimEvidence.id)
        .filter(
            ClaimEvidence.document_id == doc.id,
            or_(
                ClaimEvidence.confidence.in_(human),
                ClaimEvidence.agent_token_id.isnot(None),
            ),
        )
        .first()
    ):
        reasons.append("claim evidence")
    if (
        db.query(DocumentRelationship.id)
        .filter(
            or_(
                DocumentRelationship.from_document_id == doc.id,
                DocumentRelationship.to_document_id == doc.id,
            ),
            or_(
                DocumentRelationship.confidence.in_(human),
                DocumentRelationship.agent_token_id.isnot(None),
            ),
        )
        .first()
    ):
        reasons.append("relationships")
    if edited := _edited_fields(doc):
        reasons.append("edited " + "/".join(edited))
    if (
        db.query(ActionItem.id)
        .filter(
            ActionItem.source_document_id == doc.id,
            or_(
                ActionItem.status != ActionItemStatus.OPEN,
                ActionItem.agent_token_id.isnot(None),
            ),
        )
        .first()
    ):
        reasons.append("action items")
    if (
        db.query(Conversation.id)
        .filter(
            Conversation.scope_type == "document",
            Conversation.scope_id == str(doc.id),
        )
        .first()
    ):
        reasons.append("chats")
    return reasons


def confirm_document_slices(
    db: Session,
    doc: Document,
    cuts: list[SliceCut],
    discard: list[int] | None = None,
    discard_edits: bool = False,
) -> list[int]:
    """Replace an extracted PDF document by parts cut at ``cuts``.

    The same cuts, ``letter`` / ``forwarded`` / ``attachment`` kinds and discarded
    pages as :func:`confirm_slices`, for a PDF that is already a document (it arrived in
    an email). Parts stay in the document's batch, case and proceeding; each
    bundle's lead takes the document's place in its family (same parent, same
    sub-group) and the rest of the bundle become enclosures under it, as in
    :func:`confirm_slices`. A part gets the
    source's reading of its own pages, so it is not OCR'd again. The source
    document and its derived rows are deleted. Parts are named after a title the
    user set, else after the file. Raises :class:`SourceHasUserData`
    when that would lose work of the user (:class:`SourceHasUserEdits` when that
    is only edited fields, which ``discard_edits`` gives up), ``ValueError``
    when the document cannot be split and :class:`SlicingFailed` when writing fails. Commits; the
    caller dispatches processing of the returned ids.
    """
    from app.services.document_service import DocumentService
    from app.services.pipeline_status import initialize as _pipeline_init

    slicing_meta = (doc.meta or {}).get("slicing", {})
    page_count = slicing_meta.get("page_count", 0)
    if not page_count:
        raise ValueError("Document slicing metadata missing")
    _, kept = _plan_parts(page_count, cuts, discard)
    if not doc.file_path:
        raise ValueError("Source PDF no longer available")
    pdf_path = resolve_storage_path(doc.file_path)
    if not pdf_path.exists():
        raise ValueError("Source PDF no longer available")
    from app.services.triage_dismissal import _has_in_flight_stage

    if _has_in_flight_stage(db, doc_id=doc.id) or (
        doc.ingest_batch_id is not None
        and _has_in_flight_stage(db, batch_id=doc.ingest_batch_id)
    ):
        raise SourceInFlight("The document is still being processed; try again later.")
    reasons = user_data_reasons(db, doc)
    if reasons:
        # "edited …" is one reason, so a single reason plus edits means only edits.
        if len(reasons) > 1 or not _edited_fields(doc):
            raise SourceHasUserData(reasons)
        if not discard_edits:
            raise SourceHasUserEdits(reasons)

    title_set = (doc.extraction_confidence or {}).get("title") == "user_set"
    if title_set:
        base_name = doc.title
    else:
        base_name = Path(doc.original_filename or "").stem or pdf_path.stem
    case_mark = (doc.extraction_confidence or {}).get("case_id")
    import pypdfium2 as pdfium

    new_docs: list[Document] = []
    written_slice_paths: list[Path] = []
    try:
        src_pdf = pdfium.PdfDocument(str(pdf_path))
        parts: list[tuple[Document, CutKind]] = []
        for part_idx, (page_indices, kind) in enumerate(kept):
            slice_pdf = pdfium.PdfDocument.new()
            slice_pdf.import_pages(src_pdf, page_indices)
            # The document's folder is shared with other files: name by source.
            part_path = pdf_path.parent / f"{pdf_path.stem}_part{part_idx + 1}.pdf"
            clash = 2
            while part_path.exists():  # a sibling attachment may already use the name
                part_path = part_path.with_name(
                    f"{pdf_path.stem}_part{part_idx + 1}_{clash}.pdf"
                )
                clash += 1
            slice_pdf.save(str(part_path))
            slice_pdf.close()
            written_slice_paths.append(part_path)

            pages = [p + 1 for p in page_indices]
            meta: dict = {"slice_range": [pages[0], pages[-1]], "pages": pages}
            if title_set:
                # Read by EXTRACT and METADATA, which otherwise reset the title
                # from the file name or heading; ENRICH may still rename the part.
                meta["slice_title"] = f"{base_name} – Part {part_idx + 1}"
            prefilled = page_text.extraction_for_pages(doc, pages)
            if prefilled is not None:
                meta["prefilled_extraction"] = prefilled
            part = Document(
                title=f"{base_name} – Part {part_idx + 1}",
                owner_id=doc.owner_id,
                file_path=to_storage_path(part_path),
                original_filename=part_path.name,
                email_source_id=doc.email_source_id,
                email_part_id=doc.email_part_id,
                content_hash=hashlib.sha256(part_path.read_bytes()).hexdigest(),
                case_id=doc.case_id,
                proceeding_id=doc.proceeding_id,
                ingest_batch_id=doc.ingest_batch_id,
                internal_id=doc.internal_id,
                received_date=doc.received_date,
                meta=meta,
                page_count=len(pages),
            )
            if family_context.has_case(part):
                family_context.mark_case(
                    part, "user_set" if case_mark == "user_set" else "inherited"
                )
            db.add(part)
            db.flush()
            _pipeline_init(part, batched=doc.ingest_batch_id is not None, db=db)
            new_docs.append(part)
            parts.append((part, kind))
        src_pdf.close()

        _wire_document_bundles(db, doc, _group_bundles(parts))
    except Exception as exc:
        _discard_parts(db, written_slice_paths)
        raise SlicingFailed(f"Slicing failed: {exc}") from exc

    source_id = doc.id
    source_file = pdf_path
    failure: Exception | None = None
    try:
        # The pipeline's own action items would otherwise be orphaned (and
        # raised again by the parts); delete_document only detaches them.
        db.query(ActionItem).filter(ActionItem.source_document_id == source_id).delete(
            synchronize_session=False
        )
        # delete_document unlinks the file before it commits. Keep it until the
        # commit has gone through: a failed delete must not leave a document
        # row without its PDF.
        doc.file_path = None
        # Cascades the source's chunks, stages, claim evidence and edges away
        # and commits the parts with it. Its folder-mates (the other
        # attachments of the email) stay.
        from app.services.ingestion.email_sources import sync_document_parts

        sync_document_parts(db, source_id, [part.id for part in new_docs])
        removed = DocumentService(db).delete_document(source_id)
    except Exception as exc:
        removed = False
        failure = exc
    if not removed:
        db.rollback()
        if db.get(Document, source_id) is not None:
            _discard_parts(db, written_slice_paths)
            raise SlicingFailed(
                f"Slicing failed: {failure or 'the source could not be removed'}"
            ) from failure
        # The delete committed and only its aftermath failed: the parts stand.
    try:
        source_file.unlink(missing_ok=True)
    except OSError:
        pass

    # The slicer wrote the proposal's thumbnails into this folder, next to the PDF.
    shutil.rmtree(source_file.parent / f"{source_file.stem}_thumbs", ignore_errors=True)
    return [d.id for d in new_docs]


def _discard_parts(db: Session, paths: list[Path]) -> None:
    """Undo an uncommitted split: roll back and remove the part files written."""
    db.rollback()
    for path in paths:
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass


def _wire_document_bundles(
    db: Session, source: Document, bundles: list[list[_Member]]
) -> None:
    """Family structure of the parts that replace ``source``.

    A bundle's lead stands where the source stood: under the source's parent
    (when it has one) and in its sub-group. Without a parent the first lead is
    cover letter or standalone, like a scan.
    """
    parent_id = source.parent_id
    parent = db.get(Document, parent_id) if parent_id is not None else None
    batch_id = source.ingest_batch_id
    group_id = source.sub_group_id or (parent.sub_group_id if parent else None)
    if (
        group_id is None
        and batch_id is not None
        and (parent is not None or len(bundles) > 1 or any(len(b) > 1 for b in bundles))
    ):
        # The family is now the user's structure (it keeps batch analysis from
        # reassigning roles), so it holds the parent too.
        group = BatchSubGroup(batch_id=batch_id, label=None, sort_order=0)
        db.add(group)
        db.flush()
        group_id = group.id
        if parent is not None:
            parent.sub_group_id = group_id
            parent.sub_group_sort_order = 0
    for members in bundles:
        lead = members[0].doc
        if parent_id is not None and parent is not None:
            _enclose(db, parent, lead, "split from an attachment")
        else:
            lead.role = (
                DocumentRole.COVER_LETTER
                if len(members) > 1
                else DocumentRole.STANDALONE
            )
        for doc, kind, above in members[1:]:
            assert above is not None  # only the lead has none
            _enclose(db, above, doc, f"split: {kind}")

    if group_id is not None:
        parts = [m.doc for members in bundles for m in members]
        db.flush()
        others = (
            db.query(Document)
            .filter(
                Document.sub_group_id == group_id,
                Document.id != source.id,
                Document.id.notin_([d.id for d in parts]),
            )
            .order_by(Document.sub_group_sort_order, Document.id)
            .all()
        )
        # The parts stand where the source stood.
        slot = len(others)
        if source.sub_group_id == group_id:
            before = source.sub_group_sort_order or 0
            slot = sum(1 for d in others if (d.sub_group_sort_order or 0) < before)
        for pos, d in enumerate(others[:slot] + parts + others[slot:]):
            d.sub_group_id = group_id
            d.sub_group_sort_order = pos
