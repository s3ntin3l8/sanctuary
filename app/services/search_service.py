import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sqlalchemy import ColumnElement, or_
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

from app.models.database import ActionItem, Case, Document, Entity, LegalCost
from app.models.enums import ActionItemType
from app.repositories.action_item import ActionItemRepository
from app.repositories.case import CaseRepository
from app.repositories.document import DocumentRepository
from app.repositories.entity import EntityRepository
from app.repositories.legal_cost import LegalCostRepository

# Largest id the integer primary keys of documents and batches can hold.
_MAX_ID = 2**31 - 1
# Chunk neighbours read per wanted document before the first widening step.
_SEMANTIC_CHUNKS_PER_DOC = 20
_SEMANTIC_MAX_CHUNKS = 1000
_NUMBER_RE = re.compile(r"(#?d-|#|ib-)?([0-9]+)")


@dataclass(frozen=True)
class NumberQuery:
    """A query that names a document or a bundle by its number.

    ``kind`` is ``any`` for a bare number (document and bundle, then the
    text matches), ``document`` for ``d-126``, ``#126``, ``#d-126`` and
    ``bundle`` for ``ib-126`` / ``ib-0126``.
    """

    kind: str
    number: int


def parse_number_query(query: str) -> NumberQuery | None:
    match = _NUMBER_RE.fullmatch(query.strip().lower())
    if not match:
        return None
    prefix = match.group(1)
    kind = "any" if prefix is None else "bundle" if prefix == "ib-" else "document"
    return NumberQuery(kind, int(match.group(2)))


class SearchResult:
    def __init__(
        self,
        cases: Sequence[Case] = [],
        documents: Sequence[Document] = [],
        deadlines: Sequence[ActionItem] = [],
        hearings: Sequence[ActionItem] = [],
        costs: Sequence[LegalCost] = [],
        entities: Sequence[Entity] = [],
        bundle_id: int | None = None,
    ):
        self.bundle_id = bundle_id
        self.cases = cases
        self.documents = documents
        self.deadlines = deadlines
        self.hearings = hearings
        self.costs = costs
        self.entities = entities
        self.total = (
            len(cases)
            + len(documents)
            + len(deadlines)
            + len(hearings)
            + len(costs)
            + len(entities)
        )


class SearchService:
    """Service layer for unified search operations."""

    def __init__(self, db: Session):
        self.db = db
        self.case_repo = CaseRepository(db)
        self.doc_repo = DocumentRepository(db)
        self.action_repo = ActionItemRepository(db)
        self.cost_repo = LegalCostRepository(db)
        self.entity_repo = EntityRepository(db)

    def search_all(
        self,
        query: str,
        limit: int = 50,
        document_visible: Callable[[Document], bool] | None = None,
        document_filter: ColumnElement[bool] | None = None,
    ) -> SearchResult:
        """Search across all entities.

        ``document_visible`` decides whether the caller may see the document
        found by its number; it runs before that document takes a slot of the
        documents' share, so a hidden one neither displaces a visible text
        match nor shows up as a gap. ``document_filter`` is the same rule as
        an SQL condition on ``Document``; the meaning search applies it inside
        the vector query.

        Documents merge keyword (substring) and semantic (vector) matches:
        exact substring hits first (higher precision), then semantic-only
        hits filling the remaining budget.
        """
        query_like = f"%{query}%"
        doc_limit = limit // 6

        number = parse_number_query(query)
        if number is not None and number.kind != "any":
            # A number written as d-126, #126 or ib-126 names one object.
            found = (
                self._document_by_number(number, document_visible)
                if number.kind == "document"
                else None
            )
            return SearchResult(
                documents=[found] if found else [],
                bundle_id=number.number
                if number.kind == "bundle" and number.number <= _MAX_ID
                else None,
            )

        cases = self._search_cases(query_like, doc_limit)
        documents = self._search_documents_merged(
            query, query_like, doc_limit, document_visible, document_filter
        )
        bundle_id = None
        if number is not None:
            # The document with that number leads and counts towards the limit.
            exact = self._document_by_number(number, document_visible)
            if exact is not None:
                documents = [exact] + [d for d in documents if d.id != exact.id]
                documents = documents[:doc_limit]
            if number.number <= _MAX_ID:
                bundle_id = number.number
        deadlines = self._search_action_items(
            query_like, doc_limit, ActionItemType.DEADLINE
        )
        hearings = self._search_action_items(
            query_like, doc_limit, ActionItemType.COURT_DATE
        )
        costs = self._search_costs(query_like, doc_limit)

        return SearchResult(
            cases=cases,
            documents=documents,
            deadlines=deadlines,
            hearings=hearings,
            costs=costs,
            bundle_id=bundle_id,
        )

    def _document_by_number(
        self,
        number: NumberQuery,
        visible: Callable[[Document], bool] | None = None,
    ) -> Document | None:
        if number.number > _MAX_ID:
            return None
        doc = self.db.get(Document, number.number)
        if doc is not None and visible is not None and not visible(doc):
            return None
        return doc

    def _search_cases(self, query: str, limit: int) -> Sequence[Case]:
        return (
            self.db.query(Case)
            .filter(or_(Case.id.ilike(query), Case.title.ilike(query)))
            .limit(limit)
            .all()
        )

    def _search_documents(
        self,
        query: str,
        limit: int,
        visible: Callable[[Document], bool] | None = None,
    ) -> Sequence[Document]:
        base = self.db.query(Document).filter(
            or_(
                Document.title.ilike(query),
                Document.content.ilike(query),
                Document.sender.ilike(query),
            )
        )
        if visible is None:
            return base.limit(limit).all()
        # Hidden matches must not take a slot: page until enough visible ones.
        found: list[Document] = []
        batch = max(limit * 4, 50)
        offset = 0
        while len(found) < limit:
            rows = base.order_by(Document.id).offset(offset).limit(batch).all()
            found.extend(d for d in rows if visible(d))
            if len(rows) < batch:
                break
            offset += batch
        return found[:limit]

    def _search_documents_merged(
        self,
        query: str,
        query_like: str,
        limit: int,
        visible: Callable[[Document], bool] | None = None,
        document_filter: ColumnElement[bool] | None = None,
    ) -> Sequence[Document]:
        """Keyword substring matches first (higher precision), then
        semantic-only matches filling any remaining budget.

        Falls back to keyword-only results when the embedding provider is
        unavailable — `semantic_document_search` already degrades to []
        on any failure.
        """
        keyword_docs = list(self._search_documents(query_like, limit, visible))
        if len(keyword_docs) >= limit:
            return keyword_docs

        seen_ids = {d.id for d in keyword_docs}
        semantic_docs = self._visible_semantic_documents(
            query,
            (limit - len(keyword_docs)) + len(seen_ids),
            visible,
            document_filter,
        )
        for doc in semantic_docs:
            if len(keyword_docs) >= limit:
                break
            if doc.id not in seen_ids:
                keyword_docs.append(doc)
                seen_ids.add(doc.id)

        return keyword_docs

    def _visible_semantic_documents(
        self,
        query: str,
        wanted: int,
        visible: Callable[[Document], bool] | None,
        document_filter: ColumnElement[bool] | None = None,
    ) -> Sequence[Document]:
        """Semantic matches the caller may see.

        The visibility rule is part of the vector query (``document_filter``),
        so hidden documents never take a slot and the number of hidden chunks
        cannot be observed. Several chunks of one document can still crowd the
        list, so the neighbour list widens a bounded number of times
        (``_SEMANTIC_MAX_CHUNKS``). The query is embedded once.
        """
        if visible is None and document_filter is None:
            return self.semantic_document_search(query, limit=wanted)
        from app.services.embeddings import embed_query, knn_chunks

        embedding = embed_query(query, self.db)
        if embedding is None:
            return []
        chunk_k = max(wanted, 1) * _SEMANTIC_CHUNKS_PER_DOC
        while True:
            chunk_k = min(chunk_k, _SEMANTIC_MAX_CHUNKS)
            hits = knn_chunks(
                self.db, embedding, k=chunk_k, document_filter=document_filter
            )
            ordered = list(dict.fromkeys(hit["document_id"] for hit in hits))
            by_id = {
                d.id: d
                for d in self.db.query(Document).filter(Document.id.in_(ordered))
            }
            found = [
                by_id[i]
                for i in ordered
                if i in by_id and (visible is None or visible(by_id[i]))
            ]
            if (
                len(found) >= wanted
                or len(hits) < chunk_k
                or chunk_k >= _SEMANTIC_MAX_CHUNKS
            ):
                return found[:wanted]
            chunk_k *= 4

    def _semantic_document_ids(self, query_text: str, k: int = 10) -> list[int]:
        """Return up to k document IDs ranked by vector similarity.

        Falls back to an empty list if the embedding model is unavailable or the
        query embedding fails for any reason.
        """
        from app.services.embeddings import nearest_document_ids

        return nearest_document_ids(query_text, self.db, k=k)

    def semantic_document_search(
        self, query_text: str, limit: int = 10
    ) -> Sequence[Document]:
        """Return documents ranked by semantic similarity to query_text."""
        doc_ids = self._semantic_document_ids(query_text, k=limit)
        if not doc_ids:
            return []
        id_order = {doc_id: idx for idx, doc_id in enumerate(doc_ids)}
        docs = self.db.query(Document).filter(Document.id.in_(doc_ids)).all()
        docs.sort(key=lambda d: id_order.get(d.id, len(doc_ids)))
        return docs

    def _search_action_items(
        self, query: str, limit: int, action_type: ActionItemType
    ) -> Sequence[ActionItem]:
        return (
            self.db.query(ActionItem)
            .filter(ActionItem.action_type == action_type)
            .filter(
                or_(
                    ActionItem.title.ilike(query),
                    ActionItem.description.ilike(query),
                )
            )
            .limit(limit)
            .all()
        )

    def _search_costs(self, query: str, limit: int) -> Sequence[LegalCost]:
        return (
            self.db.query(LegalCost)
            .filter(
                LegalCost.dismissed_at.is_(None),
                or_(
                    LegalCost.title.ilike(query),
                    LegalCost.rvg_position.ilike(query),
                    LegalCost.notes.ilike(query),
                ),
            )
            .limit(limit)
            .all()
        )

    def get_activity_summary(self) -> dict:
        """Get activity summary for activity log."""
        recent_docs = self.doc_repo.get_recent(limit=20)
        pending_docs = self.doc_repo.get_pending_review()

        all_cases = self.case_repo.get_all()

        return {
            "recent_documents": recent_docs,
            "pending_documents": pending_docs,
            "all_cases": all_cases,
        }

    def get_dashboard_data(self) -> dict:
        """Get data for dashboard."""
        stats = self._get_case_stats()

        recent_docs = self.doc_repo.get_recent(limit=4)
        pending_docs = self.doc_repo.get_pending_review()

        upcoming_deadlines = self.action_repo.get_upcoming(
            days=7, action_type=ActionItemType.DEADLINE
        )
        upcoming_hearings = self.action_repo.get_upcoming(
            days=30, action_type=ActionItemType.COURT_DATE
        )

        return {
            "stats": stats,
            "recent_documents": recent_docs,
            "pending_documents": pending_docs[:4],
            "upcoming_deadlines": upcoming_deadlines[:4],
            "upcoming_hearings": upcoming_hearings[:3],
        }

    def _get_case_stats(self) -> dict:
        """Get case statistics."""
        from app.models.enums import CaseStatus

        all_cases = self.case_repo.get_all()
        active_cases = [c for c in all_cases if c.status != CaseStatus.CLOSED]

        return {
            "active_case_count": len(active_cases),
            "pending_review_count": self.doc_repo.count_pending_review(),
        }
