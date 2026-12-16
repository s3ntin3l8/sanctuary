"""Per-object access guards for API routes.

Each guard is a FastAPI dependency factory: it resolves an ID path parameter
to its owning case (or, for _TRIAGE/no-case objects, its direct owner) and
checks the current user's access via app.services.access_service. Raises 404
(never 403) on denial — the convention of every per-object guard
(the v1 triage/slicing owner resolvers) — so a 404 never reveals whether the object
exists to a user who can't see it.

Every guard sets `_is_access_guard = True` on the dependency callable it
returns, so the route-coverage meta-test
(tests/unit/test_route_authorization_coverage.py) can find it in a route's
flattened dependency tree without needing to know each guard by name.

Untriaged documents (case_id is None or "_TRIAGE", the shared singleton
triage case) are not case-scoped — every user's untriaged docs share the
same case_id, so access_service.can_view_case would either let everyone see
everyone's triage queue or, if _TRIAGE's owner_id happens to be some other
user, block the real owner from their own docs. Ownership on the Document/
IngestBatch row itself is the only correct signal there, same as
the v1 triage/slicing owner resolvers do for their routers.
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, Path
from sqlalchemy.orm import Session

from app.dependencies import get_current_user, get_db
from app.models.database import (
    ActionItem,
    AiReviewFinding,
    Case,
    Claim,
    ClaimEvidenceProposal,
    ClaimMergeProposal,
    Conversation,
    CostSignal,
    Document,
    DocumentPin,
    DocumentRelationship,
    IngestBatch,
    LegalCost,
    Proceeding,
    User,
)
from app.services import access_service

_NO_CASE = (None, "_TRIAGE")


def _check_case_id(db: Session, user: User, case_id: str | None, *, edit: bool) -> bool:
    if not case_id or case_id in _NO_CASE:
        return False
    case = db.query(Case).filter(Case.id == case_id).first()
    if edit:
        return access_service.can_edit_case(db, user, case)
    return access_service.can_view_case(db, user, case)


def check_owned_or_case_access(
    db: Session, user: User, *, owner_id: int | None, case_id: str | None, edit: bool
) -> bool:
    if not case_id or case_id in _NO_CASE:
        return access_service.is_admin(user) or (
            owner_id is not None and owner_id == user.id
        )
    return _check_case_id(db, user, case_id, edit=edit)


def require_case_access(*, edit: bool = False):
    """Resolve `case_id` from the path; 404 unless the user can view/edit it."""

    async def _dep(
        case_id: str = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> Case:
        case = db.query(Case).filter(Case.id == case_id).first()
        allowed = (
            access_service.can_edit_case(db, user, case)
            if edit
            else access_service.can_view_case(db, user, case)
        )
        if not case or not allowed:
            raise HTTPException(status_code=404, detail="Not found")
        return case

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def require_document_access(*, edit: bool = False):
    """Resolve `doc_id` from the path; 404 unless the user can view/edit its case
    (or, for an untriaged doc, unless they own it)."""

    async def _dep(
        doc_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> Document:
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if doc is None or not check_owned_or_case_access(
            db, user, owner_id=doc.owner_id, case_id=doc.case_id, edit=edit
        ):
            raise HTTPException(status_code=404, detail="Not found")
        return doc

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def require_batch_access(*, edit: bool = False):
    """Resolve `batch_id` from the path; same rules as require_document_access,
    applied to the batch's own case_id/owner_id."""

    async def _dep(
        batch_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> IngestBatch:
        batch = db.query(IngestBatch).filter(IngestBatch.id == batch_id).first()
        if batch is None or not check_owned_or_case_access(
            db, user, owner_id=batch.owner_id, case_id=batch.case_id, edit=edit
        ):
            raise HTTPException(status_code=404, detail="Not found")
        return batch

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def require_proceeding_access(*, edit: bool = False):
    """Resolve `proceeding_id` from the path; 404 unless the user can view/edit
    the proceeding's case."""

    async def _dep(
        proceeding_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> Proceeding:
        proceeding = db.query(Proceeding).filter(Proceeding.id == proceeding_id).first()
        if proceeding is None or not _check_case_id(
            db, user, proceeding.case_id, edit=edit
        ):
            raise HTTPException(status_code=404, detail="Not found")
        return proceeding

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def require_action_item_access(*, edit: bool = False):
    """Resolve `item_id` from the path; 404 unless the user can view/edit the
    action item's case."""

    async def _dep(
        item_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> ActionItem:
        item = db.query(ActionItem).filter(ActionItem.id == item_id).first()
        if item is None:
            raise HTTPException(status_code=404, detail="Not found")
        # Items extracted from an untriaged document belong to whoever owns
        # that document (the case is still the _TRIAGE placeholder).
        owner_id = item.source_document.owner_id if item.source_document else None
        if not check_owned_or_case_access(
            db, user, owner_id=owner_id, case_id=item.case_id, edit=edit
        ):
            raise HTTPException(status_code=404, detail="Not found")
        return item

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def require_pin_access(*, edit: bool = False):
    """Resolve `pin_id` from the path; 404 unless the user can view/edit the
    pinned document's case (or owns the untriaged document)."""

    async def _dep(
        pin_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> DocumentPin:
        pin = db.query(DocumentPin).filter(DocumentPin.id == pin_id).first()
        if pin is None:
            raise HTTPException(status_code=404, detail="Not found")
        doc = db.query(Document).filter(Document.id == pin.document_id).first()
        if doc is None or not check_owned_or_case_access(
            db, user, owner_id=doc.owner_id, case_id=doc.case_id, edit=edit
        ):
            raise HTTPException(status_code=404, detail="Not found")
        return pin

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def require_cost_access(*, edit: bool = False):
    """Resolve `cost_id` from the path; 404 unless the user can view/edit the
    cost's case."""

    async def _dep(
        cost_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> LegalCost:
        cost = db.query(LegalCost).filter(LegalCost.id == cost_id).first()
        if cost is None or not _check_case_id(db, user, cost.case_id, edit=edit):
            raise HTTPException(status_code=404, detail="Not found")
        return cost

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def require_cost_signal_access(*, edit: bool = False):
    """Resolve `signal_id` (CostSignal) from the path; 404 unless the user
    can view/edit the signal's case."""

    async def _dep(
        signal_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> CostSignal:
        signal = db.query(CostSignal).filter(CostSignal.id == signal_id).first()
        if signal is None or not _check_case_id(db, user, signal.case_id, edit=edit):
            raise HTTPException(status_code=404, detail="Not found")
        return signal

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def require_claim_access(*, edit: bool = False):
    """Resolve `claim_id` from the path.

    Claims can span multiple cases (see access_service.claim_linked_case_ids). Viewing
    requires access to at least one linked case; editing requires edit access
    to every linked case the user can see (see `access_service.can_access_case_ids`). A claim
    with no real-case evidence yet (only _TRIAGE) falls back to ownership of
    its evidencing documents.
    """

    async def _dep(
        claim_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> Claim:
        claim = db.query(Claim).filter(Claim.id == claim_id).first()
        if claim is None or not access_service.claim_access_allowed(
            db, user, claim_id, edit=edit
        ):
            raise HTTPException(status_code=404, detail="Not found")
        return claim

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def merge_proposal_access_allowed(
    db: Session, user: User, proposal: ClaimMergeProposal, *, edit: bool
) -> bool:
    """Confirming a merge mutates both sides (new_claim's evidence moves onto
    existing_claim, new_claim is deleted), so edit requires edit access to
    every case linked to *either* claim. Shared by require_merge_proposal_access
    and the batch merge route (claims.py), which must apply the same rule
    per-proposal rather than trusting the URL's case_id alone."""
    new_allowed = access_service.claim_access_allowed(
        db, user, proposal.new_claim_id, edit=edit
    )
    existing_allowed = access_service.claim_access_allowed(
        db, user, proposal.existing_claim_id, edit=edit
    )
    return (
        (new_allowed and existing_allowed)
        if edit
        else (new_allowed or existing_allowed)
    )


def require_merge_proposal_access(*, edit: bool = False):
    """Resolve `proposal_id` (ClaimMergeProposal) from the path."""

    async def _dep(
        proposal_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> ClaimMergeProposal:
        proposal = (
            db.query(ClaimMergeProposal)
            .filter(ClaimMergeProposal.id == proposal_id)
            .first()
        )
        if proposal is None or not merge_proposal_access_allowed(
            db, user, proposal, edit=edit
        ):
            raise HTTPException(status_code=404, detail="Not found")
        return proposal

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def require_evidence_proposal_access(*, edit: bool = False):
    """Resolve `proposal_id` (ClaimEvidenceProposal) from the path.

    Confirming writes a new ClaimEvidence row linking the source document to
    the target claim, so edit requires edit access to the document's case
    *and* every case linked to the target claim."""

    async def _dep(
        proposal_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> ClaimEvidenceProposal:
        proposal = (
            db.query(ClaimEvidenceProposal)
            .filter(ClaimEvidenceProposal.id == proposal_id)
            .first()
        )
        if proposal is None:
            raise HTTPException(status_code=404, detail="Not found")
        doc = (
            db.query(Document)
            .filter(Document.id == proposal.source_document_id)
            .first()
        )
        doc_allowed = doc is not None and check_owned_or_case_access(
            db, user, owner_id=doc.owner_id, case_id=doc.case_id, edit=edit
        )
        claim_allowed = access_service.claim_access_allowed(
            db, user, proposal.target_claim_id, edit=edit
        )
        allowed = (
            (doc_allowed and claim_allowed) if edit else (doc_allowed or claim_allowed)
        )
        if not allowed:
            raise HTTPException(status_code=404, detail="Not found")
        return proposal

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def require_conversation_access():
    """Resolve `conversation_id` from the path; 404 unless the requester owns
    it AND still has view access to its scope (case/document) right now.
    Conversations are per-user (Conversation.user_id), not shared within a
    case — two users both viewing the same case each get their own chat
    history for it. The scope re-check matters because a CaseShare can be
    revoked after a conversation exists — ownership alone would let a user
    keep chatting (and retrieving passages) from a case they no longer have
    any access to."""

    async def _dep(
        conversation_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> Conversation:
        conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
        if conv is None:
            raise HTTPException(status_code=404, detail="Not found")
        owns = access_service.is_admin(user) or conv.user_id == user.id
        if not owns or not check_scope_access(db, user, conv.scope_type, conv.scope_id):
            raise HTTPException(status_code=404, detail="Not found")
        return conv

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep


def check_scope_access(db: Session, user: User, scope_type: str, scope_id: str) -> bool:
    """Used when creating/listing conversations by scope (no conversation_id
    yet to gate on): does the user have view access to the referenced
    document's case, or the case itself?"""
    if scope_type == "document":
        try:
            doc_id = int(scope_id)
        except TypeError, ValueError:
            return False
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if doc is None:
            return False
        return check_owned_or_case_access(
            db, user, owner_id=doc.owner_id, case_id=doc.case_id, edit=False
        )
    if scope_type == "case":
        return _check_case_id(db, user, scope_id, edit=False)
    return False


def review_finding_access_allowed(
    db: Session, user: User, finding: AiReviewFinding, *, edit: bool
) -> bool:
    """A finding is read where its document (or, for the brief, its case) is
    read. Resolving it may change the target, so edit also needs what the
    target's own route needs: both documents of a relationship, every case of
    a claim or of both claims of a merge proposal."""
    from app.models.enums import ReviewTargetKind as K

    if finding.document_id is not None:
        doc = db.get(Document, finding.document_id)
        if doc is None or not check_owned_or_case_access(
            db, user, owner_id=doc.owner_id, case_id=doc.case_id, edit=edit
        ):
            return False
    elif not _check_case_id(db, user, finding.case_id, edit=edit):
        return False
    if finding.target_kind == K.LEGAL_COST:
        # The row belongs to its own case, wherever its source document sits.
        cost = db.get(LegalCost, finding.target_id)
        return cost is None or _check_case_id(db, user, cost.case_id, edit=edit)
    if not edit or finding.target_id is None:
        return True
    kind, tid = finding.target_kind, finding.target_id
    if kind == K.RELATIONSHIP:
        rel = db.get(DocumentRelationship, tid)
        if rel is None:
            return True  # nothing left to change; confirm reports it stale
        for doc_id in (rel.from_document_id, rel.to_document_id):
            doc = db.get(Document, doc_id)
            if doc is None or not check_owned_or_case_access(
                db, user, owner_id=doc.owner_id, case_id=doc.case_id, edit=True
            ):
                return False
    elif kind == K.CLAIM:
        return db.get(Claim, tid) is None or access_service.claim_access_allowed(
            db, user, tid, edit=True
        )
    elif kind == K.CLAIM_EVIDENCE_PROPOSAL:
        ev = db.get(ClaimEvidenceProposal, tid)
        return ev is None or access_service.claim_access_allowed(
            db, user, ev.target_claim_id, edit=True
        )
    elif kind == K.CLAIM_MERGE_PROPOSAL:
        merge = db.get(ClaimMergeProposal, tid)
        return merge is None or merge_proposal_access_allowed(
            db, user, merge, edit=True
        )
    return True


def require_review_finding_access(*, edit: bool = False):
    """Resolve `finding_id` (AiReviewFinding) from the path; see
    review_finding_access_allowed."""

    async def _dep(
        finding_id: int = Path(...),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
    ) -> AiReviewFinding:
        finding = db.get(AiReviewFinding, finding_id)
        if finding is None or not review_finding_access_allowed(
            db, user, finding, edit=edit
        ):
            raise HTTPException(status_code=404, detail="Not found")
        return finding

    _dep._is_access_guard = True  # type: ignore[attr-defined]
    return _dep
