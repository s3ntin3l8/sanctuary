"""The triage inbox: feed, bundle actions, case routing and sub-groups.

Every by-id route resolves its target with an explicit owner check: the
legacy router-level guard only read ids from the path/query/form, which a
JSON body never satisfies.
"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.api.v1.errors import ApiError
from app.core.rate_limit import limiter
from app.dependencies import get_current_user, get_db
from app.models.database import Case, Document, IngestBatch, Proceeding, User
from app.models.enums import (
    DocumentStatus,
    IngestBatchSourceType,
    IngestBatchStatus,
    PipelineState,
    StageStatus,
)
from app.repositories.case import CaseRepository
from app.schemas.email_source import EmailProvenance
from app.schemas.triage import (
    BatchAssign,
    BatchKeys,
    BatchRemoveResult,
    BatchResult,
    BatchRetryResult,
    BundlePipeline,
    ConfirmedCase,
    ConfirmedProceeding,
    CoverUpdate,
    GroupOrder,
    GroupRename,
    GroupTarget,
    ParentUpdate,
    PickerCase,
    PickerOption,
    PickerProceeding,
    SlicingQueueItem,
    TitleUpdate,
    TriageActionDate,
    TriageBundle,
    TriageCaseSuggestion,
    TriageConfirm,
    TriageConfirmResult,
    TriageDocument,
    TriageProceeding,
    TriageStats,
    TriageSubGroup,
    TriageView,
)
from app.services import access_service, family_context
from app.services.pipeline_status import retry_on_db_locked, stages_dict
from app.services.stage_retry import RetryRefused, retry_batch
from app.services.triage_bundles import (
    BundleView,
    _bundle_pipeline_label,
    get_bundle_by_batch_id,
    get_slicing_queue,
    get_triage_bundles,
    get_triage_filter_options,
    summary_awaits_approval,
)
from app.services.triage_confirmation import (
    cleanup_orphaned_drafts,
    get_bundle_suggestion,
    proceeding_outcome,
)
from app.services.triage_dismissal import delete_bundle, dismiss_bundle
from app.services.triage_grouping import group_depths
from app.services.triage_retry import dispatch_batch_retry, reset_batch_for_retry
from app.services.triage_routing_service import (
    RoutingError,
    check_proceeding,
    require_editable_target,
    resolve_case,
    route_batch,
    route_bundle_document,
    route_document,
)
from app.services.triage_view import failed_doc_summary, stats_for_chips

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/triage", tags=["triage"])


# --- Ownership ---------------------------------------------------------------


def owned_batch(
    batch_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> IngestBatch:
    batch = db.get(IngestBatch, batch_id)
    if batch is None or batch.owner_id != user.id:
        raise ApiError(404, "not_found", "Bundle not found.")
    return batch


def owned_document(
    doc_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> Document:
    doc = db.get(Document, doc_id)
    if doc is None or doc.owner_id != user.id:
        raise ApiError(404, "not_found", "Document not found.")
    return doc


def _parse_key(key: str) -> tuple[int | None, int | None]:
    kind, _, raw = key.partition("-")
    if not raw.isdigit():
        return None, None
    if kind == "batch":
        return int(raw), None
    if kind == "loose":
        return None, int(raw)
    return None, None


def _key_owned(
    db: Session, user: User, batch_id: int | None, doc_id: int | None
) -> bool:
    if batch_id is not None:
        batch = db.get(IngestBatch, batch_id)
        return batch is not None and batch.owner_id == user.id
    if doc_id is not None:
        doc = db.get(Document, doc_id)
        return doc is not None and doc.owner_id == user.id
    return False


# --- DTO mapping -------------------------------------------------------------


def _failed_error(bundle: BundleView) -> str | None:
    for doc in bundle.documents:
        if doc.pipeline_state == PipelineState.FAILED:
            for rec in stages_dict(doc).values():
                if isinstance(rec, dict) and rec.get("status") == StageStatus.FAILED:
                    return rec.get("error") or "Pipeline failed"
            return "Pipeline failed"
    return None


def _bundle_title(bundle: BundleView) -> str:
    """Email subject, else (scan / upload, where the subject is a file name)
    the first group's lead title, noting how many more documents follow."""
    if bundle.source_type == IngestBatchSourceType.EMAIL and bundle.subject:
        return bundle.subject
    groups = bundle.sub_bundles
    if bundle.source_type != IngestBatchSourceType.EMAIL and groups:
        first = groups[0]
        if first.lead_doc is not None and first.lead_doc.title:
            # The lead document's own title, not the group's label — a group
            # label can be generic ("Standalone documents").
            # Documents, not groups: a bundle of loose attachments is one
            # group but still holds every document.
            more = bundle.doc_count - 1
            title = first.lead_doc.title
            return f"{title} (+{more} more)" if more else title
    return (
        bundle.subject
        or (bundle.documents[0].title if bundle.documents else None)
        or "Untitled bundle"
    )


def bundle_dto(bundle: BundleView) -> TriageBundle:
    summary = bundle.pipeline_summary
    counts = {state: summary.get(state.value, 0) for state in PipelineState}
    sub_bundles = bundle.sub_bundles
    # The nesting shown in the panel: a document is indented under the
    # ancestors it shares with its own group.
    depth_by_doc = group_depths([sb.docs for sb in sub_bundles])
    lead = sub_bundles[0].lead_doc if sub_bundles and sub_bundles[0].lead_doc else None
    return TriageBundle(
        key=bundle.key,
        batch_id=bundle.batch_id,
        is_synthetic=bundle.is_synthetic,
        source_type=bundle.source_type,
        subject=bundle.subject,
        title=_bundle_title(bundle),
        sender_email=bundle.sender_email,
        received_source=bundle.received_source,
        source_review_reasons=bundle.source_review_reasons,
        email_source_count=bundle.email_source_count,
        received_at=bundle.received_at,
        status=bundle.mock_status,  # type: ignore[arg-type]
        pipeline_filter=_bundle_pipeline_label(bundle),  # type: ignore[arg-type]
        pipeline=BundlePipeline(
            total=summary["total"],
            counts=counts,
            active_label=bundle.pipeline_active_label,
            failed_error=_failed_error(bundle),
        ),
        confirmed_case_id=bundle.confirmed_case_id,
        confirmed_case_title=bundle.confirmed_case_title,
        suggestion=TriageCaseSuggestion(
            case_id=bundle.suggested_case_id,
            title=bundle.suggested_case_title,
            is_draft=bundle.suggested_case_is_draft,
            exists=bundle.suggested_case_exists,
        )
        if bundle.suggested_case_id
        else None,
        proceeding=TriageProceeding(
            id=bundle.proceeding.id,
            az_court=bundle.proceeding.az_court,
            court_name=bundle.proceeding.court_name,
            court_level=bundle.proceeding.court_level,
        )
        if bundle.proceeding
        else None,
        doc_count=bundle.doc_count,
        total_pages=bundle.total_pages,
        originator_types=list(
            dict.fromkeys(d.originator_type for d in bundle.documents)
        ),
        action_dates=[
            TriageActionDate(title=a.title, due_date=a.due_date)
            for a in bundle.action_items[:3]
        ],
        has_manual_groups=bool(bundle.sub_groups),
        has_unconfirmed_metadata=bundle.has_unconfirmed_metadata,
        open_review_reasons=bundle.open_review_reasons,
        summaries_pending=bundle.summaries_pending,
        to_confirm_count=bundle.to_confirm_count,
        lead_doc_id=lead.id
        if lead
        else (bundle.documents[0].id if bundle.documents else None),
        documents=[
            TriageDocument(
                id=d.id,
                title=d.title,
                role=d.role,
                depth=depth_by_doc.get(d.id, 0),
                originator_type=d.originator_type,
                significance_tier=d.significance_tier,
                pipeline_state=d.pipeline_state,
                needs_review=bool(d.needs_review),
                review_reasons=list(d.review_reasons or []),
                summary_pending=summary_awaits_approval(d),
                page_count=d.page_count or 0,
                is_proof=d.id in bundle.proof_doc_ids,
                sub_group_id=d.sub_group_id,
                reference_inherited=family_context.case_source(d) == "inherited",
                exhibit_label=((d.meta or {}).get("exhibit") or {}).get("label"),
                held_for_split=d.held_for_split_at is not None,
                proceeding_id=d.proceeding_id,
                parent_id=d.parent_id,
                is_email_body=family_context.is_email_body(d),
            )
            for d in bundle.documents
        ],
        sub_groups=[
            TriageSubGroup(
                id=sb.id,
                sub_group_id=sb.sub_group_id,
                label=sb.label,
                lead_doc_id=sb.lead_doc.id if sb.lead_doc else None,
                suggested_case_id=sb.suggested_case_id,
                suggested_case_title=sb.suggested_case_title,
                case_confidence=sb.field_confidence_case,
                doc_ids=[d.id for _, d in sb.docs],
            )
            for sb in sub_bundles
        ],
    )


def _bundle_by_key(db: Session, user: User, key: str) -> TriageBundle | None:
    """The bundle as the feed would show it now, or None once it left triage."""
    batch_id, _ = _parse_key(key)
    if batch_id is not None:
        batch = db.get(IngestBatch, batch_id)
        if batch is None or batch.status in (
            IngestBatchStatus.CONFIRMED,
            IngestBatchStatus.DISMISSED,
        ):
            return None
        found = get_bundle_by_batch_id(db, batch_id)
        return bundle_dto(found) if found and found.documents else None
    bundles = get_triage_bundles(db, limit=500, owner_id=user.id)
    found = next((b for b in bundles if b.key == key), None)
    return bundle_dto(found) if found else None


def _stats(db: Session, user: User, bundles: list[BundleView]) -> TriageStats:
    editable = access_service.editable_case_ids(db, user)
    drafts_q = db.query(Case).filter(Case.is_draft.is_(True))
    if editable is not None:
        drafts_q = drafts_q.filter(Case.id.in_(editable))
    drafts_pending = drafts_q.count()
    first_draft_doc_id = None
    if drafts_pending:
        q = (
            db.query(Document.id)
            .join(Case, Case.id == Document.case_id)
            .filter(Case.is_draft.is_(True))
        )
        if editable is not None:
            q = q.filter(Case.id.in_(editable))
        row = q.order_by(Document.id.asc()).first()
        first_draft_doc_id = row[0] if row else None
    failed_count, first_failed = failed_doc_summary(bundles)
    chips = stats_for_chips(bundles)
    return TriageStats(
        pending=chips["pending"],
        needs_classification=chips["needs_classification"],
        needs_review=chips["needs_review"],
        stuck=chips["stuck"],
        processing=chips["processing"],
        failed_docs=failed_count,
        first_failed_doc_id=first_failed,
        drafts_pending=drafts_pending,
        first_draft_doc_id=first_draft_doc_id,
    )


# --- Feed --------------------------------------------------------------------


@router.get("", response_model=TriageView)
def triage(
    sort: str = Query("received", pattern="^(received|docs|status)$"),
    dir: str = Query("desc", pattern="^(asc|desc)$"),
    case_id: list[str] = Query(default=[]),
    proceeding_id: list[str] = Query(default=[]),
    pipeline_filter: list[str] = Query(default=[]),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    bundles = get_triage_bundles(
        db,
        limit=500,
        sort=sort,
        direction=dir,
        case_ids=case_id,
        proceeding_ids=proceeding_id,
        pipeline_filters=pipeline_filter,
        owner_id=user.id,
    )
    options = get_triage_filter_options(db, owner_id=user.id)
    editable = access_service.editable_case_ids(db, user)
    proceedings_q = db.query(Proceeding).order_by(Proceeding.court_name.asc())
    if editable is not None:
        proceedings_q = proceedings_q.filter(Proceeding.case_id.in_(editable))
    return TriageView(
        bundles=[bundle_dto(b) for b in bundles],
        stats=_stats(db, user, bundles),
        filter_options={
            "cases": [
                PickerOption(value=v, label=text, detail=detail)
                for v, text, detail in options["case_options"]
            ],
            "proceedings": [
                PickerOption(value=v, label=text, detail=detail)
                for v, text, detail in options["proceeding_options"]
            ],
            "pipeline": [
                PickerOption(value=v, label=text)
                for v, text in options["pipeline_options"]
            ],
        },
        cases=[
            PickerCase(id=c.id, title=c.title, is_draft=c.is_draft)
            for c in CaseRepository(db).list_for_picker(
                owner_id=user.id, include_drafts=True
            )
        ],
        proceedings=[
            PickerProceeding(
                id=p.id,
                case_id=p.case_id,
                label=" · ".join(x for x in (p.court_name, p.az_court) if x),
            )
            for p in proceedings_q.all()
        ],
        slicing_queue=[
            _slicing_queue_item(b) for b in get_slicing_queue(db, owner_id=user.id)
        ],
    )


def _slicing_queue_item(b) -> SlicingQueueItem:
    meta = (b.meta or {}).get("slicing", {})
    progress = meta.get("progress") or {}
    ready = meta.get("status") == "ready"
    return SlicingQueueItem(
        batch_id=b.id,
        subject=b.subject,
        page_count=meta.get("page_count"),
        status=meta.get("status", "preparing"),
        received_at=b.received_at,
        progress_done=progress.get("done"),
        progress_total=progress.get("total"),
        progress_phase=progress.get("phase"),
        proposed_cut_count=len(meta.get("proposed_cuts", [])) if ready else None,
    )


@router.get("/bundles/{batch_id}", response_model=TriageBundle)
def bundle(
    batch: IngestBatch = Depends(owned_batch),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    found = _bundle_by_key(db, user, f"batch-{batch.id}")
    if found is None:
        raise ApiError(404, "not_found", "Bundle is no longer in triage.")
    return found


# --- Dismiss / delete / retry ------------------------------------------------


@router.post("/bundles/{batch_id}/dismiss", status_code=204, response_class=Response)
def dismiss(batch: IngestBatch = Depends(owned_batch), db: Session = Depends(get_db)):
    dismiss_bundle(db, batch_id=batch.id)


@router.post("/documents/{doc_id}/dismiss", status_code=204, response_class=Response)
def dismiss_loose(
    doc: Document = Depends(owned_document), db: Session = Depends(get_db)
):
    dismiss_bundle(db, doc_id=doc.id)


def _delete(db: Session, **target: int) -> None:
    try:
        ok = delete_bundle(db, **target)
    except ValueError as exc:
        raise ApiError(409, "in_flight", str(exc)) from exc
    if not ok:
        raise ApiError(404, "not_found", "Bundle not found.")
    cleanup_orphaned_drafts(db)


@router.delete("/bundles/{batch_id}", status_code=204, response_class=Response)
def delete(batch: IngestBatch = Depends(owned_batch), db: Session = Depends(get_db)):
    _delete(db, batch_id=batch.id)


@router.delete("/documents/{doc_id}", status_code=204, response_class=Response)
def delete_loose(
    doc: Document = Depends(owned_document), db: Session = Depends(get_db)
):
    _delete(db, doc_id=doc.id)


@router.post("/bundles/{batch_id}/retry", response_model=TriageBundle)
@limiter.limit("20/minute")
def retry_bundle(
    request: Request,
    batch: IngestBatch = Depends(owned_batch),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Re-extract and re-run every AI stage for every document in the bundle."""

    try:
        retry_batch(db, batch)
    except RetryRefused as exc:
        raise ApiError(409, exc.code, exc.detail) from exc
    found = _bundle_by_key(db, user, f"batch-{batch.id}")
    if found is None:
        raise ApiError(404, "not_found", "Bundle is no longer in triage.")
    return found


# --- Routing to a case ---------------------------------------------------------


def _routing(call, *args, **kwargs):
    """Run a routing-service call, mapping its errors to the uniform API error."""
    try:
        return call(*args, **kwargs)
    except RoutingError as exc:
        raise ApiError(exc.status, exc.code, exc.detail) from exc


def _resolve_case(
    db: Session, user: User, body: TriageConfirm | BatchAssign
) -> tuple[str, Literal["created", "assigned"]]:
    return _routing(
        resolve_case,
        db,
        user,
        case_id=body.case_id,
        new_case_id=body.new_case_id,
        new_case_title=body.new_case_title,
    )


@router.post("/confirm", response_model=TriageConfirmResult)
@limiter.limit("30/minute")
def confirm_bundle_route(
    request: Request,
    body: TriageConfirm,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if (body.batch_id is None) == (body.doc_id is None):
        raise ApiError(
            422, "validation_error", "Pass exactly one of batch_id or doc_id."
        )
    if not _key_owned(db, user, body.batch_id, body.doc_id):
        raise ApiError(404, "not_found", "Bundle not found.")
    case_id, action = _resolve_case(db, user, body)
    case = _routing(require_editable_target, db, user, case_id)
    _routing(check_proceeding, db, body.proceeding_id, case_id)
    finalize = body.action == "confirm_bundle"
    if finalize and case_id == "_TRIAGE":
        raise ApiError(422, "validation_error", "Choose a case to confirm into.")
    if body.document_id is not None and (body.batch_id is None or finalize):
        raise ApiError(
            422,
            "validation_error",
            "document_id needs batch_id and the assign_case action.",
        )
    if body.document_id is not None:
        assert body.batch_id is not None
        key = f"batch-{body.batch_id}"
        _routing(
            route_bundle_document,
            db,
            body.batch_id,
            body.document_id,
            case_id,
            body.proceeding_id,
        )
    elif body.batch_id is not None:
        key = f"batch-{body.batch_id}"
        _routing(route_batch, db, body.batch_id, case_id, body.proceeding_id, finalize)
    else:
        key = f"loose-{body.doc_id}"
        _routing(
            route_document, db, body.doc_id or 0, case_id, body.proceeding_id, finalize
        )

    outcome = None
    if body.proceeding_id is not None and body.batch_id is not None:
        proc = db.get(Proceeding, body.proceeding_id)
        filed, total, kept = proceeding_outcome(db, body.batch_id, body.proceeding_id)
        outcome = ConfirmedProceeding(
            id=body.proceeding_id,
            az_court=proc.az_court if proc else None,
            scope="document" if body.document_id is not None else "bundle",
            filed=filed,
            kept_own=kept,
            total=total,
        )
    return TriageConfirmResult(
        bundle=_bundle_by_key(db, user, key),
        case=ConfirmedCase(
            id=case_id, title=case.title if case else case_id, action=action
        ),  # type: ignore[arg-type]
        proceeding=outcome,
    )


@router.post("/batch/confirm", response_model=BatchResult)
@limiter.limit("30/minute")
def batch_confirm(
    request: Request,
    body: BatchKeys,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Confirm each selected bundle to its own AI-suggested case; skip the rest."""
    confirmed_keys: list[str] = []
    skipped = 0
    for key in body.keys:
        batch_id, doc_id = _parse_key(key)
        if not _key_owned(db, user, batch_id, doc_id):
            skipped += 1
            continue
        case_id, proceeding_id = get_bundle_suggestion(
            db, batch_id=batch_id, doc_id=doc_id
        )
        target = db.get(Case, case_id) if case_id else None
        if (
            case_id is None
            or target is None
            or not access_service.can_edit_case(db, user, target)
        ):
            skipped += 1
            continue
        proc = db.get(Proceeding, proceeding_id) if proceeding_id else None
        if proc is None or proc.case_id != case_id:
            proceeding_id = None
        if batch_id is not None:
            _routing(route_batch, db, batch_id, case_id, proceeding_id, True)
        else:
            _routing(route_document, db, doc_id or 0, case_id, proceeding_id, True)
        confirmed_keys.append(key)
    return _batch_result(db, user, confirmed_keys, skipped)


@router.post("/batch/dismiss", response_model=BatchRemoveResult)
@limiter.limit("30/minute")
def batch_dismiss(
    request: Request,
    body: BatchKeys,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Archive every selected bundle; bundles that aren't the user's are skipped."""
    removed: list[str] = []
    skipped: list[str] = []
    for key in body.keys:
        batch_id, doc_id = _parse_key(key)
        if not _key_owned(db, user, batch_id, doc_id):
            skipped.append(key)
            continue
        dismiss_bundle(db, batch_id=batch_id, doc_id=doc_id)
        removed.append(key)
    return BatchRemoveResult(removed_keys=removed, skipped=skipped)


@router.post("/batch/delete", response_model=BatchRemoveResult)
@limiter.limit("30/minute")
def batch_delete(
    request: Request,
    body: BatchKeys,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Permanently delete every selected bundle; in-flight ones are skipped."""
    removed: list[str] = []
    skipped: list[str] = []
    for key in body.keys:
        batch_id, doc_id = _parse_key(key)
        if not _key_owned(db, user, batch_id, doc_id):
            skipped.append(key)
            continue
        try:
            ok = delete_bundle(db, batch_id=batch_id, doc_id=doc_id)
        except ValueError:
            skipped.append(key)
            continue
        (removed if ok else skipped).append(key)
    cleanup_orphaned_drafts(db)
    return BatchRemoveResult(removed_keys=removed, skipped=skipped)


@router.post("/batch/retry", response_model=BatchRetryResult)
@limiter.limit("30/minute")
def batch_retry(
    request: Request,
    body: BatchKeys,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Re-extract and re-run every AI stage of each selected bundle.

    Loose documents, bundles with a stage actively running and bundles whose
    row is still locked are skipped and reported.
    """
    retried: list[str] = []
    skipped: list[str] = []
    for key in body.keys:
        batch_id, doc_id = _parse_key(key)
        if batch_id is None or not _key_owned(db, user, batch_id, doc_id):
            skipped.append(key)
            continue
        batch = db.get(IngestBatch, batch_id)
        if batch is None:
            skipped.append(key)
            continue

        def _do_reset(b=batch):
            res = reset_batch_for_retry(b, db)
            if res != -1:
                db.commit()
            return res

        try:
            result = retry_on_db_locked(_do_reset, db)
        except OperationalError:
            logger.warning("batch retry: batch %s still locked; skipping", batch_id)
            skipped.append(key)
            continue
        if result == -1:
            skipped.append(key)
            continue
        dispatch_batch_retry(result, db)
        retried.append(key)
    return BatchRetryResult(retried_keys=retried, skipped=skipped)


@router.post("/batch/assign", response_model=BatchResult)
@limiter.limit("30/minute")
def batch_assign(
    request: Request,
    body: BatchAssign,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Assign every selected bundle to one case (stays in triage for review)."""
    case_id, _ = _resolve_case(db, user, body)
    _routing(require_editable_target, db, user, case_id)
    _routing(check_proceeding, db, body.proceeding_id, case_id)
    done: list[str] = []
    skipped = 0
    for key in body.keys:
        batch_id, doc_id = _parse_key(key)
        if not _key_owned(db, user, batch_id, doc_id):
            skipped += 1
            continue
        if batch_id is not None:
            _routing(route_batch, db, batch_id, case_id, body.proceeding_id, False)
        else:
            _routing(
                route_document, db, doc_id or 0, case_id, body.proceeding_id, False
            )
        done.append(key)
    return _batch_result(db, user, done, skipped)


def _batch_result(
    db: Session, user: User, keys: list[str], skipped: int
) -> BatchResult:
    current = {k: _bundle_by_key(db, user, k) for k in keys}
    return BatchResult(
        confirmed=len(keys),
        skipped=skipped,
        bundles=[b for b in current.values() if b is not None],
        removed_keys=[k for k, b in current.items() if b is None],
    )


# --- Document title and sub-groups ------------------------------------------


@router.put("/documents/{doc_id}/title", status_code=204, response_class=Response)
def set_title(
    body: TitleUpdate,
    doc: Document = Depends(owned_document),
    db: Session = Depends(get_db),
):
    title = body.title.strip()
    if title == doc.title:
        # Not an edit: a mark would keep the AI from ever naming the document.
        return
    doc.title = title
    doc.extraction_confidence = {
        **(doc.extraction_confidence or {}),
        "title": "user_set",
    }
    db.commit()


def _after_groups(db: Session, user: User, batch: IngestBatch) -> TriageBundle:
    found = _bundle_by_key(db, user, f"batch-{batch.id}")
    if found is None:
        raise ApiError(404, "not_found", "Bundle is no longer in triage.")
    return found


def _groups_call(db: Session, fn, *args, **kwargs):
    """Run a sub-group service call (they only flush) and commit it."""
    try:
        result = fn(*args, **kwargs)
    except ValueError as exc:
        db.rollback()
        raise ApiError(422, "validation_error", str(exc)) from exc
    db.commit()
    return result


@router.put("/bundles/{batch_id}/cover", response_model=TriageBundle)
def set_cover(
    body: CoverUpdate,
    batch: IngestBatch = Depends(owned_batch),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from app.services.triage_subgroups import set_cover_letter

    _groups_call(db, set_cover_letter, db, body.doc_id, batch.id)
    return _after_groups(db, user, batch)


@router.put(
    "/bundles/{batch_id}/documents/{doc_id}/parent", response_model=TriageBundle
)
def set_parent(
    doc_id: int,
    body: ParentUpdate,
    batch: IngestBatch = Depends(owned_batch),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from app.services.triage_subgroups import ParentRefused, set_document_parent

    try:
        set_document_parent(db, batch.id, doc_id, body.parent_id)
    except LookupError as exc:
        db.rollback()
        raise ApiError(404, "not_found", "Document not found in this bundle.") from exc
    except ParentRefused as exc:
        db.rollback()
        raise ApiError(409, "parent_refused", str(exc)) from exc
    db.commit()
    return _after_groups(db, user, batch)


@router.post("/bundles/{batch_id}/groups", response_model=TriageBundle)
def new_group(
    batch: IngestBatch = Depends(owned_batch),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from app.services.triage_subgroups import create_sub_group

    _groups_call(db, create_sub_group, db, batch.id)
    return _after_groups(db, user, batch)


@router.put("/bundles/{batch_id}/groups/{sub_group_id}", response_model=TriageBundle)
def rename_group(
    sub_group_id: int,
    body: GroupRename,
    batch: IngestBatch = Depends(owned_batch),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from app.services.triage_subgroups import rename_sub_group

    _groups_call(
        db,
        rename_sub_group,
        db,
        sub_group_id or None,
        batch.id,
        body.label,
        body.lead_doc_id,
    )
    return _after_groups(db, user, batch)


@router.delete("/bundles/{batch_id}/groups/{sub_group_id}", response_model=TriageBundle)
def delete_group(
    sub_group_id: int,
    body: GroupTarget | None = None,
    batch: IngestBatch = Depends(owned_batch),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from app.services.triage_subgroups import delete_sub_group

    _groups_call(
        db,
        delete_sub_group,
        db,
        sub_group_id or None,
        batch.id,
        body.lead_doc_id if body else None,
    )
    return _after_groups(db, user, batch)


@router.put(
    "/bundles/{batch_id}/groups/{sub_group_id}/order", response_model=TriageBundle
)
def reorder_group(
    sub_group_id: int,
    body: GroupOrder,
    batch: IngestBatch = Depends(owned_batch),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from app.services.triage_subgroups import reorder_documents

    _groups_call(
        db,
        reorder_documents,
        db,
        batch.id,
        body.doc_ids,
        sub_group_id or None,
        body.lead_doc_id,
    )
    return _after_groups(db, user, batch)


@router.post("/bundles/{batch_id}/groups/reset", response_model=TriageBundle)
def reset_groups(
    batch: IngestBatch = Depends(owned_batch),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from app.services.triage_subgroups import reset_sub_groups

    _groups_call(db, reset_sub_groups, db, batch.id)
    return _after_groups(db, user, batch)


@router.get("/bundles/{batch_id}/sources", response_model=EmailProvenance)
def email_sources(batch: IngestBatch = Depends(owned_batch)):
    from app.services.ingestion.email_sources import provenance

    value = provenance(batch)
    if value is None:
        raise ApiError(404, "not_found", "This bundle has no email sources.")
    return value


@router.post("/bundles/{batch_id}/sources/acknowledge", response_model=EmailProvenance)
def acknowledge_sources(
    batch: IngestBatch = Depends(owned_batch), db: Session = Depends(get_db)
):
    from app.repositories.ingest_batch import NO_NEW_DOCUMENTS
    from app.services.ingestion.email_sources import provenance

    if not batch.email_sources:
        raise ApiError(404, "not_found", "This bundle has no email sources.")
    batch.source_review_acknowledged = True
    if not any(d.status != DocumentStatus.DISMISSED for d in batch.documents):
        batch.status = IngestBatchStatus.CONFIRMED
        batch.meta = {**(batch.meta or {}), "reason": NO_NEW_DOCUMENTS}
    db.commit()
    return provenance(batch)


@router.get(
    "/bundles/{batch_id}/sources/{source_id}/parts/{part_id}", response_class=Response
)
def download_email_part(
    source_id: str, part_id: str, batch: IngestBatch = Depends(owned_batch)
):
    from pathlib import Path
    from urllib.parse import quote

    from app.services.ingestion.email_parser import parse_rfc822
    from app.services.ingestion.email_sources import raw_source

    source = next((s for s in batch.email_sources or [] if s["id"] == source_id), None)
    if source is None or not any(p["id"] == part_id for p in source.get("parts", [])):
        raise ApiError(404, "not_found", "Email part not found.")
    raw = raw_source(batch)
    if raw is None:
        raise ApiError(
            404, "source_unavailable", "The original email is no longer available."
        )
    parsed = parse_rfc822(raw)
    source = next((s for s in parsed["sources"] if s["id"] == source_id), None)
    part = next(
        (p for p in (source or {}).get("parts", []) if p["id"] == part_id), None
    )
    if part is None or "content" not in part:
        raise ApiError(404, "not_found", "Email part not found.")
    name = quote(Path(part["filename"]).name, safe="")
    return Response(
        part["content"],
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + name,
            "X-Content-Type-Options": "nosniff",
        },
    )
