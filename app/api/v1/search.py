"""Command-palette search."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.dependencies import get_current_user, get_db
from app.models.database import Document, User
from app.schemas.search import (
    SearchBundle,
    SearchCase,
    SearchContact,
    SearchDocument,
    SearchResults,
)
from app.services import access_service
from app.services.search_service import SearchService
from app.services.triage_bundles import triage_bundle_for_batch, triage_keys

router = APIRouter(tags=["search"])


@router.get("/search", response_model=SearchResults)
async def search(
    q: str = Query(min_length=2, max_length=200),
    limit: int = Query(30, ge=6, le=120, description="Across all result kinds"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Palette and results page; ``limit`` is split across documents, cases and contacts."""
    visible = access_service.visible_case_ids(db, user)

    def may_see(d: Document) -> bool:
        return access_service.can_see_object(
            user, visible, owner_id=d.owner_id, case_id=d.case_id
        )

    result = await run_in_threadpool(
        lambda: SearchService(db).search_all(
            q,
            limit=limit,
            document_visible=may_see,
            document_filter=access_service.visible_document_filter(user, visible),
        )
    )
    documents, cases = result.documents, result.cases
    if visible is not None:
        cases = [c for c in cases if c.id in visible]
    # Untriaged documents (no case, or the shared triage case) are visible to
    # their owner only; this covers a document found by its number too.
    documents = [d for d in documents if may_see(d)]
    keys = triage_keys(db, [d.id for d in documents], user.id)
    bundles: list[SearchBundle] = []
    if result.bundle_id is not None:
        found = triage_bundle_for_batch(db, result.bundle_id, user.id)
        if found:
            key, title, doc_count = found
            bundles.append(
                SearchBundle(
                    batch_id=result.bundle_id, key=key, title=title, doc_count=doc_count
                )
            )
    senders = list(dict.fromkeys(d.sender for d in documents if d.sender))[
        : max(5, limit // 6)
    ]
    return SearchResults(
        documents=[
            SearchDocument(
                id=d.id,
                title=d.title,
                case_id=d.case_id,
                batch_id=d.ingest_batch_id,
                triage_key=keys.get(d.id),
            )
            for d in documents
        ],
        bundles=bundles,
        cases=[SearchCase(id=c.id, title=c.title, status=c.status) for c in cases],
        contacts=[SearchContact(name=s) for s in senders],
        total=len(documents) + len(cases) + len(bundles),
    )
