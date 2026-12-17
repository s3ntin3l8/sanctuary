"""Triage feed reads + BundleView dataclass.

Free-function module. Defines `BundleView` (the per-row view-model used
across the triage feed) and the read functions that build BundleView lists
from the live document queue and hydrate them with action items, proof
edges, and case-metadata resolution.

See triage_confirmation.py for the confirmation flow, triage_subgroups.py for
sub-group CRUD, triage_reactions.py for reactions, and triage_dismissal.py
for dismiss/delete.
"""

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import ColumnElement, and_, or_
from sqlalchemy.orm import Session, contains_eager, joinedload

from app.core.timezone import now_utc
from app.models.database import (
    BatchSubGroup,
    Case,
    Document,
    DocumentRelationship,
    IngestBatch,
    Proceeding,
)
from app.models.enums import (
    DocumentStatus,
    IngestBatchSourceType,
    IngestBatchStatus,
    RelationshipType,
)
from app.services.pipeline_status import stages_dict
from app.services.triage_confirmation import _sanitize_case_title
from app.services.triage_grouping import document_sort_key

IGNORABLE_REVIEW_REASONS = frozenset(
    {"pending_confirmation", "missing_parent", "missing_proceeding"}
)


def actionable_review_reasons(reasons: list | None) -> list[str]:
    """Review reasons a human must act on: not the confirm click itself
    (`pending_confirmation`) and not informational ones (`missing_parent`,
    `missing_proceeding`)."""
    return sorted(set(reasons or []) - IGNORABLE_REVIEW_REASONS)


def summary_awaits_approval(doc: Document) -> bool:
    """A real AI summary exists and the user hasn't approved it yet.

    Deliberately separate from `review_reasons`/`needs_review`: those gate the
    file move to the case folder and the case "to review" filter, which an
    unapproved summary must not hold up.
    """
    from app.services.case_dashboard_service import summary_bullets_from_ai_summary

    return (
        doc.ai_summary_approved_at is None
        and bool(summary_bullets_from_ai_summary(doc.ai_summary))
        and not (isinstance(doc.ai_summary, dict) and "error" in doc.ai_summary)
    )


@dataclass
class BundleView:
    """One row in the triage feed — either a real IngestBatch or a synthetic
    single-doc bundle for pre-batch-wiring documents."""

    key: str  # stable id for the bundle (e.g. "batch-7" or "loose-42")
    batch_id: int | None  # None for synthetic single-doc bundles
    source_type: IngestBatchSourceType
    subject: str | None
    sender_email: str | None
    received_at: datetime
    # Case chip state (§5a display rules)
    received_source: str | None = None
    source_review_reasons: list[str] = field(default_factory=list)
    email_source_count: int = 0
    confirmed_case_id: str | None = None
    confirmed_case_title: str | None = None
    suggested_case_id: str | None = None
    suggested_case_title: str | None = None
    suggested_case_is_draft: bool = False
    suggested_case_exists: bool = False
    proceeding: Proceeding | None = None
    proof_doc_ids: set = field(default_factory=set)
    documents: list[Document] = field(default_factory=list)
    action_items: list = field(default_factory=list)
    sub_groups: list = field(default_factory=list)

    @property
    def doc_count(self) -> int:
        return len(self.documents)

    @property
    def total_pages(self) -> int:
        return sum(d.page_count or 0 for d in self.documents)

    @property
    def open_review_reasons(self) -> list[str]:
        """Review reasons a human must act on, across the bundle (sorted).

        Excludes `pending_confirmation` (the confirm click itself) and
        `missing_parent` / `missing_proceeding` (informational).
        """
        return actionable_review_reasons(
            [r for d in self.documents for r in (d.review_reasons or [])]
            + self.source_review_reasons
        )

    @property
    def summaries_pending(self) -> int:
        return sum(1 for d in self.documents if summary_awaits_approval(d))

    @property
    def to_confirm_count(self) -> int:
        """Docs whose only outstanding flag is `pending_confirmation`."""
        return sum(
            1
            for d in self.documents
            if d.review_reasons
            and "pending_confirmation" in d.review_reasons
            and not (set(d.review_reasons) - IGNORABLE_REVIEW_REASONS)
        )

    @property
    def docs_without_proceeding(self) -> int:
        """Documents the pipeline found a case proceeding for but not placed in one."""
        return sum(
            1
            for d in self.documents
            if "missing_proceeding" in (d.review_reasons or [])
        )

    @property
    def is_unassigned(self) -> bool:
        """No proceeding for the bundle, or at least one document without its own."""
        return self.proceeding is None or self.docs_without_proceeding > 0

    @property
    def is_synthetic(self) -> bool:
        return self.batch_id is None

    @property
    def pipeline_summary(self) -> dict:
        """Aggregate pipeline_state counts for bundle header display."""
        from collections import Counter

        counts = Counter(
            (d.pipeline_state.value if d.pipeline_state else "pending")
            for d in self.documents
        )
        return {"total": len(self.documents), **counts}

    @property
    def pipeline_active_label(self) -> str | None:
        """Human label for current pipeline activity, or None if nothing in flight."""
        from app.services.pipeline_status import STAGE_REGISTRY

        if any(d.held_for_split_at is not None for d in self.documents):
            return "Awaiting split"
        order_map = {spec.stage.value: spec.order for spec in STAGE_REGISTRY.values()}
        running: list[str] = []
        pending: list[str] = []
        for doc in self.documents:
            for stage_name, info in stages_dict(doc).items():
                status = (info or {}).get("status")
                if status in {"running", "retrying"}:
                    running.append(stage_name)
                elif status == "pending":
                    pending.append(stage_name)

        if running:
            first = sorted(running, key=lambda n: order_map.get(n, 999))[0]
            return f"Processing: {first.replace('_', ' ')}"
        if pending:
            return "Queued"
        return None

    @property
    def has_unconfirmed_metadata(self) -> bool:
        """True if any doc has an explicitly low/medium confidence on a tracked field."""
        tracked = (
            "originator_type",
            "sender",
            "issued_date",
            "significance_tier",
            "document_type",
        )
        for doc in self.documents:
            conf = doc.extraction_confidence or {}
            for key in tracked:
                if conf.get(key) in ("low", "medium"):
                    return True
        return False

    @property
    def mock_status(self) -> str:
        """Filter-chip taxonomy for the redesigned triage page. Cached lazily."""
        if not hasattr(self, "_mock_status_cache"):
            from app.services.triage_view import mock_status

            self._mock_status_cache = mock_status(self)
        return self._mock_status_cache

    @property
    def sub_bundles(self) -> list:
        """The bundle's groups for the inline expand + drawer spine.

        See `app.services.triage_view.build_sub_bundles`. Cached lazily.
        """
        if not hasattr(self, "_sub_bundles_cache"):
            from app.services.triage_view import build_sub_bundles

            self._sub_bundles_cache = build_sub_bundles(self)
        return self._sub_bundles_cache


def _bundle_pipeline_label(bundle: BundleView) -> str:
    """Pipeline aggregate state — matches chip labels in _pipeline_aggregate.html.

    Returns: 'ready', 'review_metadata', 'processing', or 'failed'.
    """
    summary = bundle.pipeline_summary
    if summary.get("failed", 0) > 0:
        return "failed"
    if summary.get("running", 0) + summary.get("pending", 0) > 0:
        return "processing"
    if bundle.has_unconfirmed_metadata or bundle.source_review_reasons:
        return "review_metadata"
    return "ready"


def _in_triage_feed() -> ColumnElement[bool]:
    """Whether a document belongs to the triage feed. The query must outer-join
    `IngestBatch` on `Document.ingest_batch_id`."""
    return and_(
        Document.status != DocumentStatus.DISMISSED,
        or_(
            and_(
                IngestBatch.id.isnot(None),
                IngestBatch.status != IngestBatchStatus.CONFIRMED,
                IngestBatch.status != IngestBatchStatus.AWAITING_SLICING,
            ),
            Document.case_id == "_TRIAGE",
            and_(
                Document.confirmed_at.is_(None),
                or_(
                    IngestBatch.id.is_(None),
                    IngestBatch.status != IngestBatchStatus.CONFIRMED,
                ),
            ),
        ),
    )


def _bundle_key(doc_id: int, batch_id: int | None) -> str:
    return f"batch-{batch_id}" if batch_id else f"loose-{doc_id}"


def triage_keys(db: Session, doc_ids: list[int], owner_id: int) -> dict[int, str]:
    """Bundle key for each of `doc_ids` that is in this user's triage feed."""
    if not doc_ids:
        return {}
    rows = (
        db.query(Document.id, Document.ingest_batch_id)
        .outerjoin(IngestBatch, Document.ingest_batch_id == IngestBatch.id)
        .filter(
            Document.id.in_(doc_ids),
            Document.owner_id == owner_id,
            _in_triage_feed(),
        )
        .all()
    )
    return {doc_id: _bundle_key(doc_id, batch_id) for doc_id, batch_id in rows}


def triage_bundle_for_batch(
    db: Session, batch_id: int, owner_id: int
) -> tuple[str, str, int] | None:
    """(key, title, document count) of a batch that is in this user's triage
    feed, else None. The title is the batch subject, else its first document's."""
    docs = (
        db.query(Document.title, IngestBatch.subject)
        .join(IngestBatch, Document.ingest_batch_id == IngestBatch.id)
        .filter(
            IngestBatch.id == batch_id,
            Document.owner_id == owner_id,
            _in_triage_feed(),
        )
        .order_by(Document.id)
        .all()
    )
    if docs:
        return _bundle_key(0, batch_id), docs[0][1] or docs[0][0], len(docs)
    # A mail whose parts are all dismissed or unread still waits in the feed
    # as a source-only bundle (see `_build_bundles`).
    source_only = (
        db.query(IngestBatch.subject)
        .filter(
            IngestBatch.id == batch_id,
            IngestBatch.owner_id == owner_id,
            IngestBatch.status == IngestBatchStatus.OPEN,
            IngestBatch.email_sources.isnot(None),
            IngestBatch.source_review_acknowledged.is_(False),
            ~IngestBatch.documents.any(Document.status != DocumentStatus.DISMISSED),
        )
        .first()
    )
    if source_only is None:
        return None
    return f"batch-{batch_id}", source_only[0] or "", 0


def _build_bundles(
    db: Session, include_sub_groups: bool = True, owner_id: int | None = None
) -> dict[str, BundleView]:
    """Shared bundle-construction logic for feed reads.

    Reads the triage-eligible document set (open batches, _TRIAGE docs, and
    needs_review docs whose batch is still open) and groups by ingest_batch_id
    or synthesises a one-doc bundle for unbatched documents.

    Set include_sub_groups=False when the caller only needs filter options
    (lighter query, no sub-group joinedload).
    """
    options = [
        contains_eager(Document.ingest_batch).joinedload(IngestBatch.proceeding),
        joinedload(Document.proceeding),
    ]
    if include_sub_groups:
        options.append(
            contains_eager(Document.ingest_batch).joinedload(IngestBatch.sub_groups)
        )
        options.append(joinedload(Document.sub_group))

    query = db.query(Document).outerjoin(
        IngestBatch, Document.ingest_batch_id == IngestBatch.id
    )
    if owner_id is not None:
        # Per-user triage: a user sees only documents they ingested. (Triage docs
        # have no case yet, so this is the right visibility lane — see the
        # Document.owner_id invariant.)
        query = query.filter(Document.owner_id == owner_id)
    docs = (
        query.options(*options)
        .filter(_in_triage_feed())
        .order_by(Document.ingest_date.desc())
        .all()
    )

    bundles: dict[str, BundleView] = {}
    for doc in docs:
        if doc.ingest_batch_id and doc.ingest_batch:
            key = _bundle_key(doc.id, doc.ingest_batch_id)
            if key not in bundles:
                batch = doc.ingest_batch
                confirmed = (
                    batch.case_id
                    if batch.case_id and batch.case_id != "_TRIAGE"
                    else None
                )
                bundles[key] = BundleView(
                    key=key,
                    batch_id=batch.id,
                    source_type=batch.source_type,
                    subject=batch.subject,
                    sender_email=batch.sender_email,
                    received_at=batch.received_at,
                    received_source=batch.received_source,
                    source_review_reasons=[]
                    if batch.source_review_acknowledged
                    else list(batch.source_review_reasons or []),
                    email_source_count=len(batch.email_sources or []),
                    confirmed_case_id=confirmed,
                    proceeding=batch.proceeding,
                    sub_groups=list(batch.sub_groups or [])
                    if include_sub_groups
                    else [],
                )
            bundles[key].documents.append(doc)
            bundle = bundles[key]
            if (
                not bundle.confirmed_case_id
                and doc.case_id
                and doc.case_id != "_TRIAGE"
            ):
                bundle.suggested_case_id = doc.case_id
        else:
            key = _bundle_key(doc.id, None)
            confirmed = (
                doc.case_id if doc.case_id and doc.case_id != "_TRIAGE" else None
            )
            bundles[key] = BundleView(
                key=key,
                batch_id=None,
                source_type=IngestBatchSourceType.MANUAL,
                subject=doc.title,
                sender_email=None,
                received_at=doc.ingest_date or now_utc(),
                confirmed_case_id=confirmed,
                proceeding=doc.proceeding,
                documents=[doc],
            )

    source_only = db.query(IngestBatch).filter(
        IngestBatch.status == IngestBatchStatus.OPEN,
        IngestBatch.email_sources.isnot(None),
        IngestBatch.source_review_acknowledged.is_(False),
        ~IngestBatch.documents.any(Document.status != DocumentStatus.DISMISSED),
    )
    if owner_id is not None:
        source_only = source_only.filter(IngestBatch.owner_id == owner_id)
    for batch in source_only.all():
        key = f"batch-{batch.id}"
        bundles[key] = BundleView(
            key=key,
            batch_id=batch.id,
            source_type=batch.source_type,
            subject=batch.subject,
            sender_email=batch.sender_email,
            received_at=batch.received_at,
            received_source=batch.received_source,
            source_review_reasons=list(batch.source_review_reasons or []),
            email_source_count=len(batch.email_sources or []),
        )

    return bundles


def get_triage_bundles(
    db: Session,
    limit: int = 50,
    offset: int = 0,
    sort: str = "received",
    direction: str = "desc",
    case_ids: list[str] | None = None,
    proceeding_ids: list[str] | None = None,
    pipeline_filters: list[str] | None = None,
    enrich: bool = True,
    owner_id: int | None = None,
) -> list[BundleView]:
    """All triage documents grouped into bundles.

    When ``enrich`` is False, returns bundles without action items, proof
    edges, or resolved suggested-case metadata — only fields populated by
    `_build_bundles` (subject, documents, confirmed/suggested ids).
    Useful for header-stat callers that only need pipeline counts.

    ``owner_id`` restricts the feed to one user's ingested documents (the
    per-user triage inbox). None = unrestricted.
    """
    bundles = _build_bundles(db, include_sub_groups=True, owner_id=owner_id)

    _STATUS_ORDER = {
        "stuck": 0,
        "needs_classification": 1,
        "needs_review": 2,
        "processing": 3,
    }

    # Bundles that tie on the sort key (equal doc counts, or the same `received_at`) would otherwise
    # follow the unordered SELECT, which moves when rows are rewritten: the feed reshuffled between
    # two loads. Pre-sort them newest batch first; `sorted` is stable, also with `reverse=True`, so
    # ties keep that order in either direction.
    pool = sorted(bundles.values(), key=lambda b: (-(b.batch_id or 0), b.key))

    if sort == "docs":
        ordered = sorted(pool, key=lambda b: b.doc_count, reverse=(direction == "desc"))
    elif sort == "status":
        ordered = sorted(
            pool,
            key=lambda b: _STATUS_ORDER.get(b.mock_status, 99),
            reverse=(direction == "desc"),
        )
    else:
        # "received" (default) — urgency-first, recency as tiebreaker.
        ordered = sorted(
            pool,
            key=lambda b: (
                0
                if (
                    b.open_review_reasons
                    or b.to_confirm_count > 0
                    or b.summaries_pending > 0
                )
                else 1,
                -(b.received_at.timestamp() if b.received_at else 0),
            ),
            reverse=(direction == "asc"),
        )

    if case_ids:
        no_case = "none" in case_ids
        ordered = [
            b
            for b in ordered
            if b.confirmed_case_id in case_ids
            or b.suggested_case_id in case_ids
            or (no_case and _bundle_case_id(b) is None)
        ]
    if proceeding_ids:
        unassigned = "unassigned" in proceeding_ids
        # The value comes from a shareable URL: anything but a plausible id matches nothing.
        pid_ints = {int(p) for p in proceeding_ids if p.isdecimal() and len(p) <= 18}
        ordered = [
            b
            for b in ordered
            if (unassigned and b.is_unassigned)
            or (b.proceeding and b.proceeding.id in pid_ints)
        ]
    if pipeline_filters:
        ordered = [b for b in ordered if _bundle_pipeline_label(b) in pipeline_filters]

    visible = ordered[offset : offset + limit]
    if enrich:
        enrich_bundles(db, visible)
    return visible


def _bundle_case_id(b: BundleView) -> str | None:
    """The case a bundle is filed or suggested under; None while it still needs routing."""
    cid = b.confirmed_case_id or b.suggested_case_id
    return cid if cid and cid != "_TRIAGE" else None


def get_triage_filter_options(db: Session, owner_id: int | None = None) -> dict:
    """Return filter option lists derived from the live triage queue.

    Returns a dict with keys:
      case_options:       list of (case_id, label, detail) sorted by case_id; ``detail`` is
                          the case title. A leading ("none", "No case", None) is present when
                          a bundle still has no case
      proceeding_options: list of (proceeding.id, label, detail) sorted by label; the label
                          is the Aktenzeichen (court name when it has none), ``detail`` the
                          court name
      pipeline_options:   list of (value, display_label) for every pipeline state, in
                          canonical display order (a chip for a state that just left
                          the queue keeps its label)
    Case and proceeding options only exist while a bundle matches them.
    """
    bundles = _build_bundles(db, include_sub_groups=False, owner_id=owner_id)

    case_ids: dict[str, str | None] = {}  # case id -> subject of one of its bundles
    has_unrouted = False
    proceeding_opts: dict[str, tuple[str, str | None]] = {}

    for b in bundles.values():
        cid = _bundle_case_id(b)
        if cid:
            case_ids.setdefault(cid, b.subject)
        else:
            has_unrouted = True

        if b.proceeding:
            proc = b.proceeding
            proceeding_opts[str(proc.id)] = (
                (proc.az_court, proc.court_name)
                if proc.az_court
                else (proc.court_name, None)
            )
        if b.is_unassigned:
            proceeding_opts["unassigned"] = ("Unassigned", None)

    titles: dict[str, str] = {}
    if case_ids:
        # Same title the row shows: an ID echo-back is re-derived from the subject.
        titles = {
            cid: title
            for cid, raw in db.query(Case.id, Case.title)
            .filter(Case.id.in_(case_ids.keys()))
            .all()
            if (title := _sanitize_case_title(raw, cid, case_ids[cid]))
        }
    case_options: list[tuple[str, str, str | None]] = [
        (cid, cid, titles.get(cid)) for cid in sorted(case_ids)
    ]
    if has_unrouted:
        case_options.insert(0, ("none", "No case", None))
    proceeding_options = sorted(
        ((pid, label, detail) for pid, (label, detail) in proceeding_opts.items()),
        key=lambda x: "" if x[0] == "unassigned" else x[1],
    )
    canonical_pipeline = [
        ("ready", "✓ ready"),
        ("review_metadata", "review metadata"),
        ("processing", "processing"),
        ("failed", "failed"),
    ]
    pipeline_options = canonical_pipeline

    return {
        "case_options": case_options,
        "proceeding_options": proceeding_options,
        "pipeline_options": pipeline_options,
    }


def enrich_bundles(db: Session, bundles: list[BundleView]) -> None:
    """Sort documents and resolve action items, proof edges, and case metadata
    in-place across many bundles in batched queries.

    One query each for BatchSubGroup presence, ActionItem, DocumentRelationship
    proof edges, and Case rows — regardless of bundle count.
    """
    if not bundles:
        return

    from app.models.database import ActionItem

    # --- Batch 1: BatchSubGroup presence by batch_id -----------------------
    batch_ids = [b.batch_id for b in bundles if b.batch_id]
    batches_with_groups: set[int] = set()
    if batch_ids:
        rows = (
            db.query(BatchSubGroup.batch_id)
            .filter(BatchSubGroup.batch_id.in_(batch_ids))
            .distinct()
            .all()
        )
        batches_with_groups = {r[0] for r in rows}

    # --- Batch 2: Action items by source document --------------------------
    all_doc_ids = [d.id for b in bundles for d in b.documents]
    action_items_by_doc: dict[int, list] = {}
    proof_doc_ids_set: set[int] = set()
    if all_doc_ids:
        items = (
            db.query(ActionItem)
            .filter(ActionItem.source_document_id.in_(all_doc_ids))
            .order_by(ActionItem.due_date.asc().nullslast())
            .all()
        )
        for item in items:
            # source_document_id can't be None here: the query above filters it
            # to be in all_doc_ids (a set of real document ids).
            if item.source_document_id is not None:
                action_items_by_doc.setdefault(item.source_document_id, []).append(item)

        # --- Batch 3: Proof-of relationships ------------------------------
        proof_rows = (
            db.query(DocumentRelationship.to_document_id)
            .filter(
                DocumentRelationship.to_document_id.in_(all_doc_ids),
                DocumentRelationship.relationship_type
                == RelationshipType.ATTACHES_AS_PROOF,
            )
            .all()
        )
        proof_doc_ids_set = {r[0] for r in proof_rows}

    # --- Batch 4: Cases (suggested + confirmed) ----------------------------
    case_ids_to_resolve: set[str] = set()
    for b in bundles:
        if b.suggested_case_id:
            case_ids_to_resolve.add(b.suggested_case_id)
        if b.confirmed_case_id:
            case_ids_to_resolve.add(b.confirmed_case_id)
    cases_by_id: dict[str, Case] = {}
    if case_ids_to_resolve:
        for c in db.query(Case).filter(Case.id.in_(case_ids_to_resolve)).all():
            cases_by_id[c.id] = c

    # --- Apply per-bundle in Python ---------------------------------------
    for bundle in bundles:
        has_manual_groups = bool(
            bundle.batch_id and bundle.batch_id in batches_with_groups
        )
        if not has_manual_groups:
            # Significance-first within the bundle (§5b), cover-letter as in-tier
            # tiebreaker so the user's eye lands on high-impact docs first.
            bundle.documents.sort(key=document_sort_key)
        doc_ids = [d.id for d in bundle.documents]
        if doc_ids:
            bundle_items: list = []
            for did in doc_ids:
                bundle_items.extend(action_items_by_doc.get(did, []))
            # Maintain global due-date order: items came pre-sorted; merging
            # per-doc lists may interleave so resort.
            bundle_items.sort(key=lambda x: (x.due_date is None, x.due_date))
            bundle.action_items = bundle_items
            bundle.proof_doc_ids = {did for did in doc_ids if did in proof_doc_ids_set}

        # Resolve suggested case metadata for the single-button confirm UX.
        if bundle.suggested_case_id and not bundle.confirmed_case_id:
            _case = cases_by_id.get(bundle.suggested_case_id)
            if _case:
                bundle.suggested_case_exists = True
                bundle.suggested_case_title = _sanitize_case_title(
                    _case.title, bundle.suggested_case_id, bundle.subject
                )
                bundle.suggested_case_is_draft = bool(_case.is_draft)

        # When AI auto-created a draft case and cascaded it to the batch,
        # confirmed_case_id is set but is_draft=True — it hasn't been ratified.
        # Re-cast it as suggested so the footer shows "Confirm case <ID>" and
        # the modal opens pre-filled rather than as a blank create-new form.
        if bundle.confirmed_case_id:
            _confirmed = cases_by_id.get(bundle.confirmed_case_id)
            if _confirmed and not _confirmed.is_draft:
                bundle.confirmed_case_title = _sanitize_case_title(
                    _confirmed.title, bundle.confirmed_case_id, bundle.subject
                )
        if bundle.confirmed_case_id and not bundle.suggested_case_id:
            _case = cases_by_id.get(bundle.confirmed_case_id)
            if _case and _case.is_draft:
                bundle.suggested_case_id = bundle.confirmed_case_id
                bundle.suggested_case_title = _sanitize_case_title(
                    _case.title, bundle.confirmed_case_id, bundle.subject
                )
                bundle.suggested_case_is_draft = True
                bundle.suggested_case_exists = True
                bundle.confirmed_case_id = None
            elif _case and not _case.is_draft:
                bundle.suggested_case_exists = True
                bundle.suggested_case_title = _sanitize_case_title(
                    _case.title, bundle.confirmed_case_id, bundle.subject
                )


def enrich_bundle(db: Session, bundle: BundleView) -> None:
    """Single-bundle wrapper around `enrich_bundles`."""
    enrich_bundles(db, [bundle])


def get_slicing_queue(db: Session, owner_id: int | None = None) -> list:
    """Batches awaiting document slicing review (per-user when owner_id given)."""
    query = db.query(IngestBatch).filter(
        IngestBatch.status == IngestBatchStatus.AWAITING_SLICING
    )
    if owner_id is not None:
        query = query.filter(IngestBatch.owner_id == owner_id)
    return query.order_by(IngestBatch.received_at.desc()).all()


def get_bundle_by_batch_id(db: Session, batch_id: int) -> BundleView | None:
    """Return a BundleView for a single batch without rebuilding the full triage feed."""
    batch = (
        db.query(IngestBatch)
        .options(
            joinedload(IngestBatch.proceeding),
            joinedload(IngestBatch.sub_groups),
        )
        .filter(IngestBatch.id == batch_id)
        .first()
    )
    if not batch:
        return None

    docs = (
        db.query(Document)
        .options(
            joinedload(Document.proceeding),
            joinedload(Document.sub_group),
        )
        .filter(
            Document.ingest_batch_id == batch_id,
            Document.status != DocumentStatus.DISMISSED,
        )
        .order_by(Document.ingest_date.desc())
        .all()
    )

    confirmed = batch.case_id if batch.case_id and batch.case_id != "_TRIAGE" else None
    bundle = BundleView(
        key=f"batch-{batch.id}",
        batch_id=batch.id,
        source_type=batch.source_type,
        subject=batch.subject,
        sender_email=batch.sender_email,
        received_at=batch.received_at,
        received_source=batch.received_source,
        source_review_reasons=[]
        if batch.source_review_acknowledged
        else list(batch.source_review_reasons or []),
        email_source_count=len(batch.email_sources or []),
        confirmed_case_id=confirmed,
        proceeding=batch.proceeding,
        documents=docs,
        sub_groups=list(batch.sub_groups or []),
    )
    for doc in docs:
        if not bundle.confirmed_case_id and doc.case_id and doc.case_id != "_TRIAGE":
            bundle.suggested_case_id = doc.case_id

    enrich_bundle(db, bundle)
    return bundle
