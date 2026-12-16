"""Was a case ingested correctly: the comparisons over what is already stored,
in one pass. Deterministic, no AI call, no write.

Access to the case stays with the caller, who also says which source documents
are readable (a ledger row's source can lie in another case). The number of
queries does not grow with the number of documents.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable

from pydantic import BaseModel
from sqlalchemy import exists
from sqlalchemy.orm import Session, defer

from app.models.database import (
    CostSignal,
    Document,
    DocumentPipelineStage,
    IngestBatch,
    LegalCost,
)
from app.models.enums import DocumentType, PipelineStage, StageStatus
from app.services.document_status_service import FILTERS, case_documents
from app.services.ingestion.plausibility import az_conflicts_with, issued_date_suspect

MAX_ITEMS = 25

NOTE = "These are hints to verify against the documents, not confirmed errors."

# The checks in the order they are reported, each with what a hit means.
CHECKS: dict[str, str] = {
    "failed_stages": "A processing stage failed; list_document_status names it.",
    "unprocessed": "Processing is pending, running or stopped part way.",
    "held_for_split": "A PDF that looks like several letters waits for the user "
    "to split it or keep it as one.",
    "no_proceeding": "Review reason missing_proceeding: unconfirmed and outside "
    "every proceeding, so missing from the graph and cost views.",
    "az_conflict": "Another document of the same bundle has this Aktenzeichen "
    "under a different department number.",
    "issued_date_suspect": "The issue date does not fit the arrival day or the "
    "cover letter.",
    "ocr_problems": "Some pages failed OCR or their text could not be verified.",
    "possible_duplicate_costs": "Ledger rows with the same category and gross "
    "amount from different source documents.",
    "invoice_without_cost": "An enriched invoice with no ledger row of its own, "
    "live or removed; a relative may have booked it.",
    "cost_outside_proceeding": "An automatic cost or a cost signal filed under "
    "another proceeding than its source document.",
}


class HealthItem(BaseModel):
    title: str
    document_id: int | None = None
    cost_id: int | None = None
    cost_signal_id: int | None = None


class HealthCheck(BaseModel):
    check: str
    count: int
    items: list[HealthItem]
    truncated: bool
    explanation: str


class CaseHealth(BaseModel):
    case_id: str
    note: str
    checks: list[HealthCheck]


def check_case(
    db: Session, case_id: str, *, readable: Callable[[Document], bool]
) -> CaseHealth:
    hits: dict[str, list[HealthItem]] = {name: [] for name in CHECKS}
    _document_checks(db, case_id, hits)
    _cost_checks(db, case_id, readable, hits)
    return CaseHealth(
        case_id=case_id,
        note=NOTE,
        checks=[
            HealthCheck(
                check=name,
                count=len(items),
                items=items[:MAX_ITEMS],
                truncated=len(items) > MAX_ITEMS,
                explanation=CHECKS[name],
            )
            for name, items in hits.items()
        ],
    )


def _item(doc: Document) -> HealthItem:
    return HealthItem(title=doc.title, document_id=doc.id)


# Not read by any check; ``meta`` holds the page text.
_HEAVY = (
    defer(Document.content),
    defer(Document.ai_summary),
    defer(Document.key_passages),
    defer(Document.cost_candidates),
    defer(Document.meta),
)


def _document_checks(
    db: Session, case_id: str, hits: dict[str, list[HealthItem]]
) -> None:
    rows = (
        case_documents(db, case_id)
        .options(*_HEAVY)
        .add_columns(
            FILTERS["failed"].label("failed"),
            FILTERS["unprocessed"].label("unprocessed"),
            FILTERS["held"].label("held"),
            Document.meta["page_failures"].label("page_failures"),
            Document.meta["ocr_unverified_pages"].label("unverified"),
        )
        .order_by(Document.id)
        .all()
    )
    docs = [row[0] for row in rows]
    batch_ids = {d.ingest_batch_id for d in docs if d.ingest_batch_id}
    # ``issued_date_suspect`` looks up each document's batch and parent: held
    # here, ``db.get`` finds them in the session without a query each.
    batches = db.query(IngestBatch).filter(IngestBatch.id.in_(batch_ids)).all()
    parents = (
        db.query(Document)
        .options(*_HEAVY)
        .filter(
            Document.id.in_(
                {d.parent_id for d in docs if d.parent_id} - {d.id for d in docs}
            )
        )
        .all()
    )
    bundles: dict[int, list] = defaultdict(list)
    for sibling in db.query(
        Document.id,
        Document.ingest_batch_id,
        Document.az_court,
        Document.extraction_confidence,
    ).filter(Document.ingest_batch_id.in_(batch_ids), Document.az_court.isnot(None)):
        bundles[sibling.ingest_batch_id].append(sibling)

    for doc, failed, unprocessed, held, page_failures, unverified in rows:
        siblings = (
            (s.az_court, s.extraction_confidence)
            for s in bundles.get(doc.ingest_batch_id, ())
            if s.id != doc.id
        )
        for name, hit in (
            ("failed_stages", failed),
            ("unprocessed", unprocessed),
            ("held_for_split", held),
            ("no_proceeding", "missing_proceeding" in (doc.review_reasons or [])),
            ("az_conflict", az_conflicts_with(doc, siblings)),
            ("issued_date_suspect", issued_date_suspect(doc, db)),
            ("ocr_problems", page_failures or unverified),
        ):
            if hit:
                hits[name].append(_item(doc))
    del batches, parents  # referenced until here, see above


def _cost_checks(
    db: Session,
    case_id: str,
    readable: Callable[[Document], bool],
    hits: dict[str, list[HealthItem]],
) -> None:
    live = (
        db.query(LegalCost)
        .filter(LegalCost.case_id == case_id, LegalCost.dismissed_at.is_(None))
        .order_by(LegalCost.id)
        .all()
    )
    signals = (
        db.query(CostSignal)
        .filter(CostSignal.case_id == case_id)
        .order_by(CostSignal.id)
        .all()
    )
    wanted = {c.source_document_id for c in live if c.source_document_id}
    wanted |= {s.source_document_id for s in signals}
    sources = {
        d.id: d
        for d in db.query(Document).options(*_HEAVY).filter(Document.id.in_(wanted))
        if readable(d)
    }

    groups: dict[tuple[str, int], list[LegalCost]] = defaultdict(list)
    for cost in live:
        groups[(cost.category.value, round(cost.amount_gross * 100))].append(cost)
    for _, group in sorted(groups.items()):
        # A row without a source document (entered by hand) names no second one.
        if len({c.source_document_id for c in group} - {None}) < 2:
            continue
        hits["possible_duplicate_costs"] += [
            HealthItem(
                title=c.title,
                cost_id=c.id,
                document_id=c.source_document_id
                if c.source_document_id in sources
                else None,
            )
            for c in group
        ]

    unbooked = (
        case_documents(db, case_id)
        .options(*_HEAVY)
        .filter(
            Document.document_type == DocumentType.INVOICE,
            exists().where(
                DocumentPipelineStage.document_id == Document.id,
                DocumentPipelineStage.stage == PipelineStage.ENRICH.value,
                DocumentPipelineStage.status == StageStatus.COMPLETED.value,
            ),
            ~exists().where(LegalCost.source_document_id == Document.id),
        )
        .order_by(Document.id)
    )
    hits["invoice_without_cost"] = [_item(d) for d in unbooked]

    for cost in live:
        source = sources.get(cost.source_document_id or 0)
        if cost.auto_created and source and cost.proceeding_id != source.proceeding_id:
            hits["cost_outside_proceeding"].append(
                HealthItem(title=cost.title, cost_id=cost.id, document_id=source.id)
            )
    for signal in signals:
        source = sources.get(signal.source_document_id)
        if source and signal.proceeding_id != source.proceeding_id:
            hits["cost_outside_proceeding"].append(
                HealthItem(
                    title=source.title,
                    cost_signal_id=signal.id,
                    document_id=source.id,
                )
            )
