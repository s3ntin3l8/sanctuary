"""Triage confirmation flow + post-confirm coordination.

Free-function module (no class). Owns the per-doc and per-bundle confirmation
transactions, the orphaned-draft sweep, the bundle suggestion lookup, the
navigation helper for the post-confirm review loop, and the cross-cutting
reset_and_reenrich helper used whenever docs transition between cases (so
the AI enrichment stage re-runs with the new case context).

reset_and_reenrich is public despite being primarily a triage concern because
case_service and the case-confirm/reject endpoints also need it on
case-transition events.
"""

import logging
from datetime import datetime

from sqlalchemy import func
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.core.timezone import now_utc
from app.models.database import (
    Case,
    Document,
    IngestBatch,
)
from app.models.enums import DocumentStatus, IngestBatchStatus
from app.repositories.document import DocumentRepository
from app.repositories.ingest_batch import IngestBatchRepository
from app.services import family_context
from app.services.document_proceeding import (
    mark_proceeding,
    proceeding_user_set,
    set_proceeding,
    sync_derived_case,
)
from app.services.pipeline_status import stages_dict

logger = logging.getLogger(__name__)


def _sanitize_case_title(
    title: str | None, case_id: str, bundle_subject: str | None
) -> str | None:
    """Return a display-worthy case title, or None when the raw title is useless.

    Discards titles that are identical to the case_id (AI echo-back) and
    re-derives from the bundle subject via the existing helper, falling back to
    None so the modal field is left blank for the user to fill in.
    """
    from app.services.case_service import _derive_case_title_from_subject

    if title and title.strip() != case_id:
        return title
    derived = _derive_case_title_from_subject(bundle_subject, case_id)
    return derived or None


def reset_and_reenrich(db: Session, docs: list) -> None:
    """Reset ENRICH (and its downstream) to pending, then dispatch enrichment.

    Called whenever docs transition from _TRIAGE to a real case so that
    relationship/claims/entities stages run with the correct case context.
    Only processes docs whose METADATA completed successfully (failed metadata
    means no enrichment output would be meaningful).

    Skips docs whose ENRICH is already RUNNING or RETRYING — the check is part
    of the reset's UPDATE (see ``reset_stage``), so resetting it out from under
    an in-flight run, and the double dispatch that would follow, cannot happen.
    One known gap remains: if the in-flight run reads doc.case_id before this
    case transition commits, it produces output against the stale
    (pre-transition) case context and nothing here re-triggers a fresh enrich
    afterward.
    """
    from app.models.enums import PipelineStage, StageStatus
    from app.services.pipeline_status import claim_stage_for_dispatch, reset_stage
    from app.tasks.dispatch import dispatch_task
    from app.tasks.enrich_document import enrich_document_task

    for doc in docs:
        stages = stages_dict(doc)
        metadata_status = stages.get("metadata", {}).get("status")
        if metadata_status != "completed":
            continue
        enrich_status = stages.get("enrich", {}).get("status")
        if enrich_status in (StageStatus.RUNNING.value, StageStatus.RETRYING.value):
            logger.info(
                "reset_and_reenrich: doc %d ENRICH already %s — skipping",
                doc.id,
                enrich_status,
            )
            continue
        # The guarded reset is atomic with the in-flight check, so a dispatcher
        # that claimed ENRICH after the status read above is never clobbered.
        if not reset_stage(doc.id, PipelineStage.ENRICH, db):
            continue
        # ENRICH is a caller-claimed stage (mark_starts unconditionally) —
        # claim it before dispatch for the same double-dispatch protection
        # every other cascade dispatcher uses.
        if claim_stage_for_dispatch(doc.id, PipelineStage.ENRICH, db):
            dispatch_task(enrich_document_task, doc.id)


def confirm_document(
    db: Session,
    doc_id: int,
    *,
    title: str | None = None,
    case_id: str | None = None,
    originator_type=None,
    sender: str | None = None,
    internal_id: str | None = None,
    az_court: str | None = None,
    issued_date: datetime | None = None,
    received_date: datetime | None = None,
    significance_tier=None,
    document_type=None,
    finalize: bool = False,
) -> Document | None:
    """Apply metadata patch; optionally remove from triage.

    A changed ``az_court`` re-matches the document's proceeding and, once
    committed, re-runs its relationship detection (the thread pool matches on
    the Aktenzeichen).
    """
    doc_repo = DocumentRepository(db)
    doc = doc_repo.get(doc_id)
    if not doc:
        return None

    from app.services.ingestion.extractors import canonical_az_court
    from app.services.ingestion.service import (
        apply_review_reasons,
        refresh_bundle_review_reasons,
    )
    from app.services.pipeline_status import retry_on_db_locked
    from app.services.proceeding_rematch import rematch_proceeding

    new_az = canonical_az_court(az_court) if az_court is not None else None
    az_changed = False

    # The mutations live *inside* the retried closure, not just db.commit():
    # retry_on_db_locked's db.rollback() (on a lock-contention retry) expires
    # every attribute this session touched, discarding these not-yet-flushed
    # assignments. Retrying a bare db.commit() after that rollback is a
    # silent no-op — it "succeeds" (200) without ever writing case_id, which
    # is worse than the original Issue #97 500 (data loss instead of a
    # visible error). Redoing the assignments on each attempt keeps every
    # retry idempotent and correct. A still-failing OperationalError after
    # all retries is left to propagate (existing 500 handling) — this
    # cascade isn't optional, unlike the best-effort skip-on-busy pattern
    # used for the idempotent reload latch in bundle_ops.py.
    def _apply_and_commit() -> None:
        nonlocal az_changed
        if title is not None:
            doc.title = title
        if case_id is not None:
            doc.case_id = case_id
            family_context.mark_case(doc, "user_set")
            sync_derived_case(db, doc)
        if originator_type is not None:
            doc.originator_type = originator_type
        if sender is not None:
            doc.sender = sender
        if internal_id is not None:
            doc.internal_id = internal_id or None
        az_changed = az_court is not None and new_az != doc.az_court
        if az_court is not None:
            doc.az_court = new_az
        if issued_date is not None:
            doc.issued_date = issued_date
        if received_date is not None:
            doc.received_date = received_date
        if significance_tier is not None:
            doc.significance_tier = significance_tier
        if document_type is not None:
            doc.document_type = document_type

        # Whatever the user supplied is now verified, whether or not this call
        # also files the document: it clears "low confidence" and tells later
        # AI runs not to overwrite it.
        field_map = {
            "title": title,
            "originator_type": originator_type,
            "sender": sender,
            "internal_id": internal_id,
            "az_court": new_az,
            "issued_date": issued_date,
            "significance_tier": significance_tier,
            "document_type": document_type,
        }
        conf = dict(doc.extraction_confidence or {})
        for key, val in field_map.items():
            if val not in (None, ""):
                conf[key] = "user_set"
        doc.extraction_confidence = conf

        if finalize and doc.confirmed_at is None:
            doc.confirmed_at = now_utc()
        if az_changed:
            # Correcting the Aktenzeichen replaces a proceeding picked by hand.
            mark_proceeding(doc, False)
            rematch_proceeding(doc, db)
        if case_id is not None or az_changed:
            # The family follows: exhibits take the case, and members without
            # an Aktenzeichen of their own follow the corrected proceeding.
            family_context.propagate(db, doc)
        apply_review_reasons(doc)
        if az_court is not None:
            # "az_conflict" is a relation between bundle siblings.
            refresh_bundle_review_reasons(doc, db, commit=False)

        db.commit()

    retry_on_db_locked(_apply_and_commit, db)
    cleanup_orphaned_drafts(db)
    db.refresh(doc)
    if az_changed:
        _rerun_relationships(doc, db)
    return doc


def _rerun_relationships(doc: Document, db: Session) -> None:
    """Re-judge a document's relationships after its Aktenzeichen changed.

    Only a stage that already finished needs it; a pending or running one
    reads the new Aktenzeichen itself. The default backfill re-queues the newer
    documents that were detected before this one's corrected prior set existed.
    """
    from app.models.enums import PipelineStage
    from app.services.pipeline_status import reset_stage
    from app.services.triage_retry import dispatch_pipeline_retry

    status = (stages_dict(doc).get(PipelineStage.RELATIONSHIPS.value) or {}).get(
        "status"
    )
    if status not in ("completed", "failed", "skipped"):
        return
    if reset_stage(doc.id, PipelineStage.RELATIONSHIPS, db):
        db.commit()
        dispatch_pipeline_retry(
            doc.id, doc.ingest_batch_id, PipelineStage.RELATIONSHIPS, db
        )


def confirm_bundle(
    db: Session,
    batch_id: int,
    case_id: str,
    proceeding_id: int | None = None,
    finalize: bool = False,
    keep_case_source: bool = False,
) -> IngestBatch | None:
    """Cascade case/proceeding assignment to every doc in the bundle.

    finalize=True marks the batch CONFIRMED unconditionally (used by the
    explicit "Confirm bundle" action). finalize=False (the default, used by
    "Assign case") never touches batch status — the bundle stays in triage
    for further per-doc review.

    keep_case_source=True leaves the case provenance of a document that is
    already in ``case_id`` as it is (a filing under a proceeding chooses no
    case).
    """
    from app.models.database import ActionItem, Proceeding
    from app.services.ingestion.service import apply_review_reasons
    from app.services.pipeline_status import retry_on_db_locked
    from app.services.proceeding_rematch import (
        fill_proceeding_from_az,
        sync_batch_proceeding,
    )
    from app.services.triage_subgroups import settle_source_group

    batch_repo = IngestBatchRepository(db)
    batch = batch_repo.get(batch_id)
    if not batch:
        return None

    docs = (
        db.query(Document)
        .filter(
            Document.ingest_batch_id == batch_id,
            Document.status != DocumentStatus.DISMISSED,
        )
        .all()
    )
    case = db.query(Case).filter(Case.id == case_id).first()
    proc = (
        db.query(Proceeding).filter(Proceeding.id == proceeding_id).first()
        if proceeding_id is not None
        else None
    )
    if proc is not None and proc.case_id != case_id:
        # Defense-in-depth: route-level callers already validate this, but a
        # proceeding_id from a different case must never get cascaded onto
        # every doc in this bundle even if a caller forgets to check.
        proc = None
        proceeding_id = None
    doc_ids = [doc.id for doc in docs]
    orphaned = (
        db.query(ActionItem)
        .filter(
            ActionItem.source_document_id.in_(doc_ids),
            ActionItem.case_id == "_TRIAGE",
        )
        .all()
        if doc_ids
        else []
    )

    # See confirm_document's matching comment: the mutations below live
    # inside the retried closure, not just db.commit() — retry_on_db_locked's
    # db.rollback() (on a lock-contention retry) expires every attribute
    # these objects carry, so a bare-commit retry would silently no-op
    # instead of re-applying the cascade. Redoing the assignments on each
    # attempt keeps every retry idempotent and correct.
    def _apply_and_commit() -> None:
        if finalize:
            # The user has seen the grouping and accepted it. The batch row
            # first, before any document is written (the order the
            # sub-group writers use).
            settle_source_group(db, batch_id)
        if case and case.is_draft:
            case.is_draft = False
        if proc and proc.is_draft:
            proc.is_draft = False

        # A relay heading a family decides where what it forwards is filed:
        # its members follow its resulting proceeding, which need not be the
        # chosen one (the relay may print another Aktenzeichen). Relays go
        # first so their members can read the outcome. A document a person
        # filed by hand follows the pick: they chose the whole bundle.
        bundle_ids = {d.id for d in docs}
        relay_roots: dict[int, Document | None] = {}
        for d in docs:
            head = family_context.relay_head(db, d)
            relay_roots[d.id] = (
                head
                if head is not None and head.id != d.id and head.id in bundle_ids
                else None
            )

        ordered = sorted(docs, key=lambda d: relay_roots[d.id] is not None)
        for doc in ordered:
            if not (keep_case_source and doc.case_id == case_id):
                family_context.mark_case(doc, "user_set")
            doc.case_id = case_id
            sync_derived_case(db, doc)
            relay_root = relay_roots[doc.id]
            if proceeding_id is not None:
                az = family_context.own_az(doc)
                if proceeding_user_set(doc):
                    # The whole-bundle pick replaces a hand-filed choice.
                    set_proceeding(db, doc, proceeding_id, by_user=True)
                elif relay_root is not None:
                    if relay_root.proceeding_id is not None:
                        set_proceeding(db, doc, relay_root.proceeding_id, by_user=True)
                    else:
                        mark_proceeding(doc, False)
                elif az and proc is not None and proc.az_court and az != proc.az_court:
                    # A document that prints another Aktenzeichen is not in
                    # this proceeding just because the bundle was filed there.
                    own = (
                        db.get(Proceeding, doc.proceeding_id)
                        if doc.proceeding_id
                        else None
                    )
                    if own is None or own.az_court != az:
                        set_proceeding(db, doc, None, by_user=True)
                    mark_proceeding(doc, False)
                    fill_proceeding_from_az(db, doc)
                else:
                    set_proceeding(db, doc, proceeding_id, by_user=True)
            if finalize and doc.confirmed_at is None:
                doc.confirmed_at = now_utc()
            apply_review_reasons(doc)

        # Cascade case/proceeding to ActionItems still parked under _TRIAGE.
        for item in orphaned:
            # sync_derived_case moved them (or dropped a duplicate the case
            # already had); one it left behind stays where it is.
            if sa_inspect(item).was_deleted or item.case_id != case_id:
                continue
            if proceeding_id is not None and item.proceeding_id is None:
                item.proceeding_id = proceeding_id

        batch.case_id = case_id
        if proceeding_id is not None:
            batch.proceeding_id = proceeding_id
        else:
            for doc in docs:
                fill_proceeding_from_az(db, doc)
            sync_batch_proceeding(db, batch)
        if finalize:
            batch.status = IngestBatchStatus.CONFIRMED

        db.commit()

    retry_on_db_locked(_apply_and_commit, db)
    cleanup_orphaned_drafts(db)
    db.refresh(batch)
    return batch


def file_document_under_proceeding(
    db: Session, doc_id: int, proceeding_id: int | None
) -> Document | None:
    """File one document under a proceeding of its case, whatever Aktenzeichen it
    prints (``az_court`` stays as printed) and keep the choice.

    The document is marked ``extraction_confidence["proceeding_id"] = "user_set"``:
    every automatic writer leaves it alone until a person picks again or
    corrects the Aktenzeichen. When it heads a family, the members without an
    Aktenzeichen and without a choice of their own follow it. The bundle's other
    documents do not move. The caller has checked that the proceeding belongs to
    the document's case. Commits.
    """
    from app.models.database import Proceeding
    from app.services.ingestion.service import apply_review_reasons
    from app.services.pipeline_status import retry_on_db_locked
    from app.services.proceeding_rematch import sync_batch_proceeding

    doc = db.get(Document, doc_id)
    if doc is None:
        return None
    proc = db.get(Proceeding, proceeding_id) if proceeding_id is not None else None

    def _apply_and_commit() -> None:
        family_context.lock_family(db, doc)
        if proc is not None and proc.is_draft:
            proc.is_draft = False
        set_proceeding(db, doc, proceeding_id, by_user=True)
        mark_proceeding(doc, True)
        family_context.propagate(db, doc)
        apply_review_reasons(doc)
        sync_batch_proceeding(db, doc.ingest_batch)
        db.commit()

    retry_on_db_locked(_apply_and_commit, db)
    cleanup_orphaned_drafts(db)
    db.refresh(doc)
    return doc


def proceeding_outcome(
    db: Session, batch_id: int, proceeding_id: int
) -> tuple[int, int, int]:
    """How a proceeding pick came out for a bundle: (filed, total, kept_own).

    ``filed`` documents sit in the proceeding, ``kept_own`` sit in another one,
    ``total`` counts the bundle's live documents.
    """
    rows = (
        db.query(Document.proceeding_id)
        .filter(
            Document.ingest_batch_id == batch_id,
            Document.status != DocumentStatus.DISMISSED,
        )
        .all()
    )
    filed = sum(1 for (pid,) in rows if pid == proceeding_id)
    kept = sum(1 for (pid,) in rows if pid is not None and pid != proceeding_id)
    return filed, len(rows), kept


def cleanup_orphaned_drafts(db: Session) -> int:
    """Delete draft Case rows whose last document has moved away.

    Drafts are created at the METADATA pipeline stage when an AI-extracted
    internal_id can't be matched to an existing case. If the user later
    assigns the bundle elsewhere, the draft is left orphaned. Cascades
    through to any proceedings the AI created alongside the draft.

    Returns the number of drafts deleted. Commits its own deletes.
    """
    orphaned = (
        db.query(Case)
        .outerjoin(Document, Document.case_id == Case.id)
        .filter(Case.is_draft.is_(True))
        .group_by(Case.id)
        .having(func.count(Document.id) == 0)
        .all()
    )
    if orphaned:
        from app.services.ai_review_service import follow_documents

        follow_documents(db, [case.id for case in orphaned])
    for case in orphaned:
        db.delete(case)
    if orphaned:
        db.commit()
    return len(orphaned)


def get_bundle_suggestion(
    db: Session, batch_id: int | None = None, doc_id: int | None = None
) -> tuple[str | None, int | None]:
    """Return (suggested_case_id, suggested_proceeding_id) for a bundle.

    Used by batch confirm to obtain per-bundle suggestions without rebuilding
    the full triage feed. Returns (None, None) when no suggestion exists.
    """
    if batch_id:
        batch = db.get(IngestBatch, batch_id)
        if not batch:
            return None, None
        case_id = (
            batch.case_id if batch.case_id and batch.case_id != "_TRIAGE" else None
        )
        if not case_id:
            doc = (
                db.query(Document)
                .filter(
                    Document.ingest_batch_id == batch_id,
                    Document.case_id.isnot(None),
                    Document.case_id != "_TRIAGE",
                )
                .first()
            )
            case_id = doc.case_id if doc else None
        proceeding_id = batch.proceeding_id if batch.proceeding_id else None
        return case_id, proceeding_id
    elif doc_id:
        doc = db.get(Document, doc_id)
        if not doc:
            return None, None
        case_id = doc.case_id if doc.case_id and doc.case_id != "_TRIAGE" else None
        proceeding_id = doc.proceeding_id if doc.proceeding_id else None
        return case_id, proceeding_id
    return None, None
