"""How each document of a case is filed and processed: one compact row per
document, without summary or text.

Dismissed documents are left out: nothing in a row would tell them from live ones.

Access checks stay with the caller, who says which documents are readable.
The number of queries does not grow with the number of rows.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

from pydantic import BaseModel
from sqlalchemy import ColumnElement
from sqlalchemy.orm import Query, Session, defer, selectinload

from app.models.database import Document, Proceeding
from app.models.enums import DocumentStatus, PipelineState
from app.services import family_context
from app.services.timezone_service import local_date_str, local_day
from app.services.worker_queue import failed_stages

# Every filter is a SQL condition, so that paging and totals stay correct.
FILTERS: dict[str, ColumnElement[bool]] = {
    "no_proceeding": Document.proceeding_id.is_(None),
    "failed": Document.pipeline_state == PipelineState.FAILED,
    "unprocessed": Document.pipeline_state.in_(
        [PipelineState.PENDING, PipelineState.RUNNING, PipelineState.PARTIAL]
    ),
    "held": Document.held_for_split_at.is_not(None),
    "unconfirmed": Document.confirmed_at.is_(None),
}


class ProceedingBrief(BaseModel):
    id: int
    az_court: str | None


class DocumentStatusRow(BaseModel):
    document_id: int
    title: str
    date: str | None
    batch_id: int | None
    role: str
    document_type: str | None
    originator_type: str
    court_relay: bool
    reference: str | None
    az_court: str | None
    proceeding: ProceedingBrief | None
    proceeding_source: family_context.ProceedingSource | None
    parent_id: int | None
    processing_state: str
    failed_stages: list[str]
    held_for_split: bool
    confirmed: bool
    review_reasons: list[str]


def case_documents(db: Session, case_id: str) -> Query[Document]:
    """The case's documents, dismissed ones left out."""
    return db.query(Document).filter(
        Document.case_id == case_id, Document.status != DocumentStatus.DISMISSED
    )


def list_status(
    db: Session,
    case_id: str,
    *,
    readable: Callable[[Document], bool],
    status_filter: str | None = None,
    proceeding_id: int | None = None,
    offset: int = 0,
    limit: int = 100,
) -> tuple[list[DocumentStatusRow], int]:
    """A page of the case's documents, ordered by the printed date (undated
    last), then id, and the number of documents matching ``status_filter`` (a
    key of :data:`FILTERS`) and ``proceeding_id``."""
    q = case_documents(db, case_id)
    if status_filter is not None:
        q = q.filter(FILTERS[status_filter])
    if proceeding_id is not None:
        q = q.filter(Document.proceeding_id == proceeding_id)
    # Sorted here, not in SQL: the order is that of the date a row prints, which
    # depends on the reader's timezone (see ``local_date_str``).
    keys = q.with_entities(
        Document.id, Document.issued_date, Document.received_date
    ).all()
    ordered = sorted(
        keys,
        key=lambda k: (
            local_day(when) if (when := k.issued_date or k.received_date) else date.max,
            k.id,
        ),
    )
    page = [k.id for k in ordered[offset : offset + limit]]
    found = {
        d.id: d
        for d in db.query(Document)
        .options(
            selectinload(Document.stage_rows),
            defer(Document.content),
            defer(Document.ai_summary),
            defer(Document.key_passages),
            defer(Document.cost_candidates),
            defer(Document.meta),
        )
        .filter(Document.id.in_(page))
    }
    # A document deleted between the two reads is left out of the page.
    docs = [found[i] for i in page if i in found]
    total = len(keys)
    return _rows(db, docs, readable), total


def _rows(
    db: Session, docs: list[Document], readable: Callable[[Document], bool]
) -> list[DocumentStatusRow]:
    families = family_context.families_of(db, docs)
    # Held for the whole loop: ``doc.proceeding`` and ``resolve`` then find them
    # in the session without a query each.
    wanted = {d.proceeding_id for d in docs if d.proceeding_id}
    proceedings = (
        {p.id: p for p in db.query(Proceeding).filter(Proceeding.id.in_(wanted))}
        if wanted
        else {}
    )
    rows = []
    for doc in docs:
        members = families[doc.id]
        source = family_context.readable_proceeding_source(
            doc,
            family_context.resolve(db, doc, members).proceeding_source,
            members,
            readable,
        )
        proc = proceedings.get(doc.proceeding_id) if doc.proceeding_id else None
        parent = doc.parent
        when = doc.issued_date or doc.received_date
        rows.append(
            DocumentStatusRow(
                document_id=doc.id,
                title=doc.title,
                date=local_date_str(when) if when else None,
                batch_id=doc.ingest_batch_id,
                role=doc.role.value,
                document_type=doc.document_type.value if doc.document_type else None,
                originator_type=doc.originator_type.value,
                court_relay=bool(doc.court_relay),
                reference=doc.internal_id,
                az_court=doc.az_court,
                proceeding=ProceedingBrief(id=proc.id, az_court=proc.az_court)
                if proc
                else None,
                proceeding_source=source,
                parent_id=parent.id if parent and readable(parent) else None,
                processing_state=doc.pipeline_state.value,
                failed_stages=[s["stage"] for s in failed_stages(doc)],
                held_for_split=doc.held_for_split_at is not None,
                confirmed=doc.confirmed_at is not None,
                review_reasons=[str(r) for r in doc.review_reasons or []],
            )
        )
    return rows
