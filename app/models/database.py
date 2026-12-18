import logging
import shutil
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import event, inspect

logger = logging.getLogger(__name__)


def _utcnow():
    return datetime.now(UTC)


from sqlalchemy import (
    Boolean,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import (
    Enum as _SAEnumBase,
)
from sqlalchemy import (
    text as _sa_text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    object_session,
    relationship,
    validates,
)
from sqlalchemy.types import DateTime as _DateTimeBase

# Postgres-native replacements applied via name shadowing so every existing
# `mapped_column(JSON, ...)` / `mapped_column(DateTime, ...)` / `SAEnum(SomeEnum)`
# call site below is unchanged, but resolves to the Postgres-correct type:
#   - JSON -> JSONB (native Postgres storage/indexing; the app never relies on
#     json_extract-style SQL, so JSONB's key-reordering is harmless)
#   - DateTime -> DateTime(timezone=True) (the app always passes tz-aware
#     datetimes — e.g. _utcnow below — and a naive `timestamp` column would
#     silently drop/reject the tzinfo)
#   - SAEnum -> Enum(..., native_enum=False) (keeps the SQLite-era VARCHAR+CHECK
#     semantics; Postgres native ENUM can't ALTER TYPE ADD VALUE inside a
#     transaction, which breaks batch-style enum-extension migrations)
JSON = JSONB
DateTime = _DateTimeBase(timezone=True)


def SAEnum(*args, **kwargs):
    kwargs.setdefault("native_enum", False)
    return _SAEnumBase(*args, **kwargs)


from app.core.validators import normalize_case_id
from app.models.enums import (
    ActionItemStatus,
    ActionItemType,
    ApiTokenAccess,
    ApiTokenKind,
    AuditEventType,
    BriefState,
    CaseAccessLevel,
    CaseStatus,
    CaseType,
    ClaimEvidenceRole,
    ClaimStatus,
    ClaimType,
    CostCategory,
    CostSignalType,
    CostStatus,
    DocumentRole,
    DocumentStatus,
    DocumentType,
    EntityType,
    IngestBatchSourceType,
    IngestBatchStatus,
    Jurisdiction,
    OriginatorType,
    PipelineState,
    ProceedingCourtLevel,
    ProceedingStatus,
    ProposalConfidence,
    ProposalStatus,
    RelationshipConfidence,
    RelationshipType,
    ReviewerKind,
    ReviewFindingStatus,
    ReviewTargetKind,
    ReviewVerdict,
    SignificanceTier,
    UserReactionType,
    UserRole,
)


class Base(DeclarativeBase):
    pass


def _agent_token_column():
    """Set when an external agent (MCP API token) created the row; NULL for the user's own."""
    return mapped_column(
        Integer, ForeignKey("api_tokens.id", ondelete="SET NULL"), nullable=True
    )


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        Index("ix_documents_case_needs_review", "case_id", "needs_review"),
        Index("ix_documents_case_created", "case_id", "ingest_date"),
        Index("ix_documents_needs_review_created", "needs_review", "ingest_date"),
        Index("ix_documents_pipeline_state", "pipeline_state"),
        # Only the few packets awaiting a split decision: the barrier and the
        # sweeps look batches up by it.
        Index(
            "ix_documents_held_for_split_at",
            "held_for_split_at",
            postgresql_where=_sa_text("held_for_split_at IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String, nullable=False, index=True)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The user who ingested this document. INVARIANT: owner_id governs visibility
    # ONLY in the no-case triage view. Once a document has a real case, visibility
    # is case-driven (access_service.can_view_case = owner OR share). NEVER filter
    # a case-context document query by owner_id — it would break shared-case access
    # (a shared editor must see documents the case owner ingested).
    owner_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    case_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
        index=True,
    )
    file_path: Mapped[str | None] = mapped_column(String, nullable=True)
    original_filename: Mapped[str | None] = mapped_column(String, nullable=True)
    email_source_id: Mapped[str | None] = mapped_column(String, nullable=True)
    email_part_id: Mapped[str | None] = mapped_column(String, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )  # SHA-256 hex digest
    originator_type: Mapped[OriginatorType] = mapped_column(
        SAEnum(OriginatorType), default=OriginatorType.UNKNOWN, nullable=False
    )
    internal_id: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )  # lawyer's file ref, e.g. "8124-25"
    az_court: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )  # AI-extracted court Aktenzeichen, e.g. "003 F 426/25" — kept on the
    # doc as a fallback hint for the metadata review HUD when no Proceeding
    # has been linked yet. The Proceeding row is the authoritative source
    # once one exists.
    sender: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )  # "Via: Email from [Sender] on [Date]"
    received_date: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )  # When the physical document was received
    issued_date: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )  # Date on the document itself (Datum:, Date: header, Bescheiddatum)
    ingest_date: Mapped[datetime | None] = mapped_column(
        DateTime, default=_utcnow, nullable=True
    )
    needs_review: Mapped[bool | None] = mapped_column(
        Boolean, default=True, index=True, nullable=True
    )
    status: Mapped[DocumentStatus] = mapped_column(
        SAEnum(DocumentStatus),
        default=DocumentStatus.ACTIVE,
        nullable=False,
        index=True,
    )
    review_reasons: Mapped[list[Any] | None] = mapped_column(
        JSON, default=list, nullable=True
    )  # e.g. ["missing_case_id", "missing_sender"]
    # Set by the explicit "Confirm bundle" action; clears `pending_confirmation`
    # for good (a later relationship decision or re-enrich must not undo it).
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # An email attachment that looks like several letters waits for the user's
    # split-or-keep decision, and its whole batch waits with it (see
    # app/services/ingestion/packet_hold.py). A column rather than `meta` because
    # EXTRACT replaces `meta` wholesale; cleared with the extraction stamp.
    held_for_split_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Pipeline tracking
    pipeline_state: Mapped[PipelineState] = mapped_column(
        SAEnum(PipelineState, values_callable=lambda obj: [e.value for e in obj]),
        default=PipelineState.PENDING,
        nullable=False,
    )
    # AI Management Summary fields
    ai_summary: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )  # {"legal_significance": "...", "required_action": "...", "financial_impact": "..."}
    ai_summary_created_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    ai_summary_approved_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )  # timestamp when human approved

    # Extracted cost candidates (RVG, GKG, EUR amounts, Streitwert)
    cost_candidates: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True
    )  # [{"type": "rvg_position", "value": "...", ...}]

    # Extraction confidence scores (high/medium/low per field)
    extraction_confidence: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )  # {"sender": "high", "date": "medium", "case_id": "high", "originator": "low"}

    # Structural metadata (page counts, headings, chunking info)
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Self-referential relationship for 'Russian Doll' nesting
    parent_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    sub_group_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("batch_sub_groups.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    sub_group_sort_order: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=0
    )

    # Phase 1: bundle / proceeding grouping
    ingest_batch_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("ingest_batches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    proceeding_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("proceedings.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Phase 1: structural and intelligence fields
    role: Mapped[DocumentRole] = mapped_column(
        SAEnum(DocumentRole), default=DocumentRole.STANDALONE, nullable=False
    )
    court_relay: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    attributed_originator: Mapped[str | None] = mapped_column(
        String, nullable=True
    )  # true author, if routed
    document_type: Mapped[DocumentType | None] = mapped_column(
        SAEnum(DocumentType), nullable=True
    )
    significance_tier: Mapped[SignificanceTier | None] = mapped_column(
        SAEnum(SignificanceTier), nullable=True, index=True
    )
    thread_open: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Phase 1-B: AI-annotated reading
    key_passages: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True
    )  # list of {text, rationale, span}

    children: Mapped[list[Document]] = relationship(
        "Document", back_populates="parent", cascade="all, delete-orphan"
    )
    parent: Mapped[Document | None] = relationship(
        "Document", back_populates="children", remote_side=[id]
    )
    sub_group: Mapped[BatchSubGroup | None] = relationship(
        "BatchSubGroup", back_populates="documents"
    )
    ingest_batch: Mapped[IngestBatch | None] = relationship(
        "IngestBatch", back_populates="documents"
    )
    proceeding: Mapped[Proceeding | None] = relationship(
        "Proceeding", back_populates="documents"
    )
    pins: Mapped[list[DocumentPin]] = relationship(
        "DocumentPin", back_populates="document", cascade="all, delete-orphan"
    )
    chunks: Mapped[list[DocumentChunk]] = relationship(
        "DocumentChunk", back_populates="document", cascade="all, delete-orphan"
    )
    reactions: Mapped[list[UserReaction]] = relationship(
        "UserReaction", back_populates="document", cascade="all, delete-orphan"
    )
    claim_evidence: Mapped[list[ClaimEvidence]] = relationship(
        "ClaimEvidence", back_populates="document", cascade="all, delete-orphan"
    )
    stage_rows: Mapped[list[DocumentPipelineStage]] = relationship(
        "DocumentPipelineStage",
        back_populates="document",
        cascade="all, delete-orphan",
    )
    cost_signals: Mapped[list[CostSignal]] = relationship(
        "CostSignal",
        back_populates="source_document",
        cascade="all, delete-orphan",
    )
    legal_costs: Mapped[list[LegalCost]] = relationship(
        "LegalCost",
        back_populates="source_document",
        foreign_keys="[LegalCost.source_document_id]",
    )

    @property
    def pipeline_stages(self) -> dict:
        """Dict view of stage_rows — keyed by stage name, values match stages_dict() shape.

        Templates use doc.pipeline_stages; the underlying data lives in
        document_pipeline_stages rows (doc.stage_rows). This property bridges
        the two so every template gets live data without touching SQL directly.
        Lazy import avoids a circular dependency with pipeline_status.
        """
        from app.services.pipeline_status import stages_dict

        return stages_dict(self)

    @validates("case_id")
    def validate_case_id(self, key, case_id):
        return normalize_case_id(case_id)


class DocumentPipelineStage(Base):
    __tablename__ = "document_pipeline_stages"

    document_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    stage: Mapped[str] = mapped_column(String, primary_key=True, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str | None] = mapped_column(String, nullable=True)
    attempt: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_attempts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    next_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Last time a task put this claimed (RUNNING, not started) stage back for a
    # full model host. Never ``started_at``: that means a worker runs the stage.
    put_back_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # How many times the orphan sweeper reset this stage after it provably blew
    # the Celery time limit. Past a small cap the stage is failed instead of
    # reset, so a poison document can't cycle reset->redispatch forever (#150).
    # Cleared when the stage completes or a user retries it.
    orphan_resets: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # What produced the stage's output (set by pipeline_status.mark_completed
    # from ai_provenance): the chat model and provider for an AI stage, the OCR
    # model and engine for EXTRACT (no prompt version). Null = no AI call.
    model: Mapped[str | None] = mapped_column(String, nullable=True)
    provider: Mapped[str | None] = mapped_column(String, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String, nullable=True)
    # `<version>+<short git sha>` of the build that completed the stage (also for
    # stages without an AI call). Null = before this was recorded, or unknown.
    app_version: Mapped[str | None] = mapped_column(String, nullable=True)

    document: Mapped[Document] = relationship("Document", back_populates="stage_rows")

    __table_args__ = (
        Index("ix_dps_status", "status"),
        Index("ix_dps_stage_status", "stage", "status"),
    )


def generate_normalized_filename(target) -> str:
    """Generate a normalized filename: YYYYMMDD_sanitized-title.ext"""
    import re

    # 1. Date (YYYYMMDD)
    date_val = target.issued_date or target.ingest_date or datetime.now(UTC)
    date_str = date_val.strftime("%Y%m%d")

    # 2. Sanitized Title
    title = target.title or "unnamed"
    # Replace non-alphanumeric (allowing umlauts) with underscores
    safe_title = re.sub(r"[^a-zA-Z0-9\u00C0-\u017F]+", "_", title).strip("_")

    # 3. Extension
    ext = ""
    if target.file_path:
        ext = Path(target.file_path).suffix
    if not ext and target.original_filename:
        ext = Path(target.original_filename).suffix

    if not ext:
        ext = ".pdf"

    return f"{date_str}_{safe_title}{ext}"


_PENDING_MOVES_KEY = "pending_file_moves"


@event.listens_for(Document, "before_update")
def move_document_file_on_assignment(mapper, connection, target):
    """Plan the physical move of a document file when it is assigned to a case/proceeding.

    Only triggers when needs_review is False (finalized). This runs *during
    flush*, which is not durable: a later statement in the same request can
    still fail and roll the row back. So it only sets ``file_path`` and queues
    the move in ``session.info``; the file is moved by ``_run_pending_file_moves``
    once the transaction has actually committed (#167). A rollback just drops
    the queue, leaving file and row where they were.
    """
    from app.config import DATA_DIR

    if target.needs_review or not target.file_path:
        return

    state = inspect(target)
    h_case = state.attrs.case_id.history
    h_proc = state.attrs.proceeding_id.history
    h_review = state.attrs.needs_review.history

    # Move if it just left triage, or if it was already out and case/proc changed.
    moved_to_final = h_review.has_changes() and not target.needs_review
    assignment_changed = h_case.has_changes() or h_proc.has_changes()

    if not (moved_to_final or assignment_changed):
        return

    if not target.case_id or target.case_id == "_TRIAGE":
        return

    session = object_session(target)
    if session is None:
        return
    pending: dict[int, tuple[str, Path, Path]] = session.info.setdefault(
        _PENDING_MOVES_KEY, {}
    )

    # A second flush in the same transaction starts from where the *file*
    # still is (the first flush only queued the move), not from file_path.
    queued = pending.get(target.id)
    if queued is not None:
        old_rel, old_path, _ = queued
    else:
        old_rel = target.file_path
        old_path = Path(target.file_path)
        if not old_path.is_absolute():
            old_path = DATA_DIR / old_path

    if not old_path.exists():
        return

    # Calculate new directory: data/CASE_ID/AZ_COURT/
    new_dir = DATA_DIR / target.case_id
    if target.proceeding_id:
        # Fetch az_court for folder name. We use connection to avoid session issues.
        res = connection.execute(
            _sa_text("SELECT az_court FROM proceedings WHERE id = :id"),
            {"id": target.proceeding_id},
        ).fetchone()
        az_court = res[0] if res else None

        if az_court:
            # Sanitize: spaces -> _, / -> -
            safe_az = az_court.replace(" ", "_").replace("/", "-")
            new_dir = new_dir / safe_az
        else:
            new_dir = new_dir / f"proc_{target.proceeding_id}"

    normalized_name = generate_normalized_filename(target)
    new_path = new_dir / normalized_name

    # Collision handling: against files on disk *and* destinations other
    # documents in this transaction have already claimed (nothing is moved yet).
    claimed = {dest for doc_id, (_, _, dest) in pending.items() if doc_id != target.id}

    def _taken(path: Path) -> bool:
        return path in claimed or (
            path.exists() and path.resolve() != old_path.resolve()
        )

    if _taken(new_path):
        stem = new_path.stem
        suffix = new_path.suffix
        counter = 1
        while _taken(new_path):
            new_path = new_dir / f"{stem}_{counter}{suffix}"
            counter += 1

    if new_path.resolve() != old_path.resolve():
        pending[target.id] = (old_rel, old_path, new_path)
        target.file_path = str(new_path.relative_to(DATA_DIR))
    else:
        pending.pop(target.id, None)


# The two Session-level hooks below are deliberately global: every commit and
# every soft rollback in the app passes through them. That is bounded — both
# return immediately when ``session.info`` has no queued moves, which is the
# case for everything except confirming/reassigning a document's case.
@event.listens_for(Session, "after_commit")
def _run_pending_file_moves(session):
    """Perform the file moves queued by ``move_document_file_on_assignment``.

    Runs after the transaction is durable. Each queued move is checked against
    the committed row first (a savepoint can have rolled the change back while
    the queue entry survived), and a move that fails is undone in the database
    so ``file_path`` never points at a file that is not there.
    """
    pending = session.info.pop(_PENDING_MOVES_KEY, None)
    if not pending:
        return
    from app.config import DATA_DIR, SessionLocal

    revert: list[tuple[int, str]] = []
    with SessionLocal() as check:
        for doc_id, (old_rel, old_path, new_path) in pending.items():
            current = check.execute(
                _sa_text("SELECT file_path FROM documents WHERE id = :id"),
                {"id": doc_id},
            ).scalar()
            if current != str(new_path.relative_to(DATA_DIR)):
                continue  # that change never committed
            try:
                new_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(old_path), str(new_path))
            except OSError:
                logger.exception(
                    "Could not move document %s from %s to %s; keeping the old path",
                    doc_id,
                    old_path,
                    new_path,
                )
                revert.append((doc_id, old_rel))
    if revert:
        # Best-effort, like the rest of this hook: the caller's transaction is
        # already committed, so a failure here must not surface as an error in
        # code that has finished its work. Log it; the move failure above was
        # already logged with the paths needed to repair the row by hand.
        try:
            with SessionLocal() as fix:
                for doc_id, old_rel in revert:
                    fix.execute(
                        _sa_text("UPDATE documents SET file_path = :p WHERE id = :id"),
                        {"p": old_rel, "id": doc_id},
                    )
                fix.commit()
        except Exception:
            logger.exception(
                "Could not revert file_path for documents %s after a failed file move",
                [doc_id for doc_id, _ in revert],
            )


@event.listens_for(Session, "after_soft_rollback")
def _drop_pending_file_moves(session, previous_transaction):
    """A rolled-back transaction leaves the files untouched: forget the plan.

    Savepoint rollbacks (``previous_transaction.nested``) are ignored here;
    ``_run_pending_file_moves`` re-checks every entry against the committed row.
    """
    if getattr(previous_transaction, "nested", False):
        return
    session.info.pop(_PENDING_MOVES_KEY, None)


class Case(Base):
    __tablename__ = "cases"

    id: Mapped[str] = mapped_column(
        String, primary_key=True
    )  # Internal lead ID, e.g. ADV-992-K
    title: Mapped[str] = mapped_column(String, nullable=False)
    # Owning user. NULL only transiently during the ownership migration backfill;
    # enforced not-null afterwards. Filtering is applied at the route/repository
    # layer (see app.services.access_service.visible_case_ids) — never as a model
    # default, so background workers see all cases.
    owner_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[CaseStatus] = mapped_column(
        SAEnum(CaseStatus), default=CaseStatus.INTAKE, nullable=False
    )
    jurisdiction: Mapped[Jurisdiction] = mapped_column(
        SAEnum(Jurisdiction), default=Jurisdiction.DE, nullable=False
    )
    ingest_date: Mapped[datetime | None] = mapped_column(
        DateTime, default=_utcnow, nullable=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_draft: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    pending_close: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    case_type: Mapped[CaseType] = mapped_column(
        SAEnum(CaseType), default=CaseType.CIVIL, nullable=False
    )
    # Pre-ruling: assume we lose and must pay opposing counsel (worst case).
    # Family cases default to False (§81 FamFG Kostenteilung is the norm).
    assume_worst_case: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )

    # Phase 1: cumulative AI intelligence + parties + exposure
    ai_brief: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )  # last successfully generated brief; job state lives in brief_state
    brief_state: Mapped[BriefState] = mapped_column(
        SAEnum(BriefState), default=BriefState.IDLE, nullable=False
    )
    brief_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_brief_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    # Model and prompt version of the stored brief, and the fingerprint of the
    # inputs it was written from (case_brief_generator.brief_inputs_hash); a
    # different hash now means the brief is stale.
    ai_brief_model: Mapped[str | None] = mapped_column(String, nullable=True)
    ai_brief_prompt_version: Mapped[str | None] = mapped_column(String, nullable=True)
    ai_brief_inputs_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    # Atomic CAS slot for "brief dispatch in flight". NULL = idle. Set to now()
    # by claim_case_brief_for_dispatch() when readiness is satisfied; cleared
    # to NULL by the brief task on terminal exit (success or final failure).
    # Mirrors IngestBatch.analysis_queued_at — see app/services/intelligence/
    # orchestrator.py for the claim mechanism.
    brief_queued_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )
    parties: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True
    )  # known actors and their roles
    opposing_parties: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True
    )  # per-case opposing party names
    total_cost_exposure: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False
    )  # running total in cents

    proceedings: Mapped[list[Proceeding]] = relationship(
        "Proceeding", back_populates="case", cascade="all, delete-orphan"
    )

    @validates("id")
    def validate_id(self, key, case_id):
        return normalize_case_id(case_id)


class Proceeding(Base):
    """A court-level stage inside a case (AG, LG, OLG, BGH)."""

    __tablename__ = "proceedings"
    __table_args__ = (Index("ix_proceedings_case_status", "case_id", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
        index=True,
    )
    court_name: Mapped[str] = mapped_column(
        String, nullable=False
    )  # "Amtsgericht Hamburg"
    court_level: Mapped[ProceedingCourtLevel] = mapped_column(
        SAEnum(ProceedingCourtLevel), nullable=False
    )
    subject_matter: Mapped[str | None] = mapped_column(
        String, nullable=True
    )  # "§ 1671 BGB, custody"
    az_court: Mapped[str | None] = mapped_column(
        String, nullable=True
    )  # court file number e.g. "003 F 426/25"
    status: Mapped[ProceedingStatus] = mapped_column(
        SAEnum(ProceedingStatus), default=ProceedingStatus.ACTIVE, nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    # AI-suggested proceedings start as drafts; flipped to False on user
    # confirmation in /triage/confirm. Mirrors Case.is_draft.
    is_draft: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    case: Mapped[Case] = relationship("Case", back_populates="proceedings")
    documents: Mapped[list[Document]] = relationship(
        "Document", back_populates="proceeding"
    )
    cost_signals: Mapped[list[CostSignal]] = relationship(
        "CostSignal", back_populates="proceeding", cascade="all, delete-orphan"
    )

    @validates("case_id")
    def validate_case_id(self, key, case_id):
        return normalize_case_id(case_id)


class IngestBatch(Base):
    """A group of documents that arrived together (one email = one batch)."""

    __tablename__ = "ingest_batches"
    __table_args__ = (
        Index("ix_ingest_batches_received", "received_at"),
        # Reverse lookup for out-of-order imports: which batches name this
        # Message-ID as an ancestor (``thread_refs @> '["<id>"]'``).
        Index("ix_ingest_batches_thread_refs", "thread_refs", postgresql_using="gin"),
        # Dedup keys are per-owner, never global: two users independently
        # ingesting the same email (e.g. both CC'd) or the same scanned file
        # must each get their own batch. NULLs (the common case — most
        # batches carry neither) are never equal to each other in Postgres,
        # so this only actually constrains the rows that do set one.
        UniqueConstraint(
            "owner_id", "gmail_id", name="uq_ingest_batches_owner_gmail_id"
        ),
        UniqueConstraint(
            "owner_id", "message_id", name="uq_ingest_batches_owner_message_id"
        ),
        UniqueConstraint(
            "owner_id", "source_hash", name="uq_ingest_batches_owner_source_hash"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_token_id: Mapped[int | None] = _agent_token_column()
    # The user who ingested this batch (upload / gmail / scan-folder). Drives the
    # per-user triage inbox. NULL only for legacy/unowned rows.
    owner_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    source_type: Mapped[IngestBatchSourceType] = mapped_column(
        SAEnum(IngestBatchSourceType), nullable=False
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    sender_email: Mapped[str | None] = mapped_column(String, nullable=True)
    subject: Mapped[str | None] = mapped_column(String, nullable=True)
    raw_source_path: Mapped[str | None] = mapped_column(
        String, nullable=True
    )  # path to original .eml/scan
    message_id: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    # RFC 5322 threading headers, parsed to ``<msg-id>`` tokens. in_reply_to is
    # the direct parent; thread_refs the whole ancestry (References + parent,
    # oldest first). Consumed by thread_header_linker for deterministic edges.
    in_reply_to: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    thread_refs: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    case_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="SET NULL", onupdate="CASCADE"),
        nullable=True,
        index=True,
    )
    proceeding_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("proceedings.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    status: Mapped[IngestBatchStatus] = mapped_column(
        SAEnum(IngestBatchStatus),
        default=IngestBatchStatus.OPEN,
        nullable=False,
    )
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    analysis_queued_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Atomic CAS slot for the OCR->chat barrier: NULL until every doc in the
    # batch has a terminal EXTRACT, then set by claim_batch_for_metadata_phase()
    # so metadata_task dispatches for the whole batch at once instead of each
    # doc triggering its own chat call the moment its own EXTRACT finishes.
    # Mirrors analysis_queued_at — see app/services/intelligence/orchestrator.py.
    metadata_phase_queued_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    source_hash: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    gmail_id: Mapped[str | None] = mapped_column(String, nullable=True)
    gmail_thread_id: Mapped[str | None] = mapped_column(String, nullable=True)
    email_sources: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True
    )
    received_source: Mapped[str | None] = mapped_column(String, nullable=True)
    source_review_reasons: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    source_review_acknowledged: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default=_sa_text("false")
    )

    case: Mapped[Case | None] = relationship("Case")
    proceeding: Mapped[Proceeding | None] = relationship("Proceeding")
    documents: Mapped[list[Document]] = relationship(
        "Document", back_populates="ingest_batch"
    )
    sub_groups: Mapped[list[BatchSubGroup]] = relationship(
        "BatchSubGroup",
        back_populates="batch",
        order_by="BatchSubGroup.sort_order",
        cascade="all, delete-orphan",
    )

    @validates("case_id")
    def validate_case_id(self, key, case_id):
        return normalize_case_id(case_id)

    @property
    def key(self) -> str:
        return f"batch-{self.id}"

    @property
    def batch_id(self) -> int:
        return self.id

    @property
    def pipeline_summary(self) -> dict:
        from collections import Counter

        counts = Counter(
            (d.pipeline_state.value if d.pipeline_state else "pending")
            for d in self.documents
        )
        return {"total": len(self.documents), **counts}


class BatchSubGroup(Base):
    """A manually-created grouping of documents within an IngestBatch.

    When BatchSubGroup rows exist for a batch, the triage tree picker uses them
    for grouping instead of the automatic parent_id hierarchy.
    """

    __tablename__ = "batch_sub_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("ingest_batches.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    label: Mapped[str | None] = mapped_column(
        String, nullable=True
    )  # None = auto-derived from lead doc title
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )

    batch: Mapped[IngestBatch] = relationship(
        "IngestBatch", back_populates="sub_groups"
    )
    documents: Mapped[list[Document]] = relationship(
        "Document", back_populates="sub_group"
    )


class DocumentRelationship(Base):
    """Typed N:N edge between two documents (replaces the single in_reply_to FK idea)."""

    __tablename__ = "document_relationships"
    __table_args__ = (
        Index(
            "ix_document_relationships_type",
            "relationship_type",
        ),
        UniqueConstraint(
            "from_document_id",
            "to_document_id",
            "relationship_type",
            name="uq_document_relationships_edge",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_token_id: Mapped[int | None] = _agent_token_column()
    from_document_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    to_document_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    relationship_type: Mapped[RelationshipType] = mapped_column(
        SAEnum(RelationshipType), nullable=False
    )
    confidence: Mapped[RelationshipConfidence] = mapped_column(
        SAEnum(RelationshipConfidence),
        default=RelationshipConfidence.AI_DETECTED,
        nullable=False,
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )

    from_document: Mapped[Document] = relationship(
        "Document", foreign_keys=[from_document_id]
    )
    to_document: Mapped[Document] = relationship(
        "Document", foreign_keys=[to_document_id]
    )


class RejectedRelationship(Base):
    """An edge the user rejected, so no later detection run writes it again.

    Keyed on the same (from, to, type) triple as ``DocumentRelationship``;
    ``insert_edge_if_absent`` consults it. Dies with either document.
    """

    __tablename__ = "rejected_relationships"
    __table_args__ = (
        UniqueConstraint(
            "from_document_id",
            "to_document_id",
            "relationship_type",
            name="uq_rejected_relationships_edge",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    from_document_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    to_document_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    relationship_type: Mapped[RelationshipType] = mapped_column(
        SAEnum(RelationshipType), nullable=False
    )
    rejected_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )


class ActionItem(Base):
    """Deadlines, court dates, and other case-level actions.

    Consolidates what used to be split across Deadline and Hearing tables.
    action_type distinguishes the kind of action.
    """

    __tablename__ = "action_items"
    __table_args__ = (
        Index("ix_action_items_case_due", "case_id", "due_date"),
        Index("ix_action_items_due_status", "due_date", "status"),
        UniqueConstraint(
            "case_id", "due_date", "action_type", name="uq_action_items_case_due_type"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_token_id: Mapped[int | None] = _agent_token_column()
    case_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
        index=True,
    )
    proceeding_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("proceedings.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    source_document_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    title: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    due_date: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    action_type: Mapped[ActionItemType] = mapped_column(
        SAEnum(ActionItemType),
        default=ActionItemType.DEADLINE,
        nullable=False,
    )
    status: Mapped[ActionItemStatus] = mapped_column(
        SAEnum(ActionItemStatus), default=ActionItemStatus.OPEN, nullable=False
    )
    location: Mapped[str | None] = mapped_column(
        String, nullable=True
    )  # for court_date entries
    # Whom the action is directed at: "user" (or own-side lawyer) | "opposing"
    # | "third_party" (expert, agency, etc.) | "court" | NULL when AI can't tell.
    # The UI defaults to addressee IN ('user', NULL); the toggle shows all.
    addressee: Mapped[str | None] = mapped_column(String, nullable=True)
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    # Tombstone flag — True when this item was replaced by a later reschedule
    # (Terminsverlegung / Umladung). DISMISSED status removes it from default
    # UI view; superseded=True guards against re-insertion by older docs that
    # enrich after the rescheduling notice.
    superseded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    case: Mapped[Case] = relationship("Case")
    proceeding: Mapped[Proceeding | None] = relationship("Proceeding")
    source_document: Mapped[Document | None] = relationship("Document")

    @validates("case_id")
    def validate_case_id(self, key, case_id):
        return normalize_case_id(case_id)


class Claim(Base):
    """An atomic factual, legal, or procedural proposition (the Truth Map node).

    Wave 2A: claims are global. Case context lives entirely on `ClaimEvidence`
    — every claim has at least one `ClaimEvidence(role=ASSERTS)` row whose
    document carries the case_id, and queries that need case scope join
    through ClaimEvidence → Document → Document.case_id. A finding established
    in case A's documents can be evidence-linked from case B's documents
    without duplicating the claim record.

    Visibility (#159): evidence, proposals and merge candidates are only ever
    rendered for documents/cases the viewer can see — nothing hints that the
    claim is also referenced from a case they cannot access. Editing is
    checked against the linked cases the editor can see and ignores the rest
    (a denial must not reveal them), so an edit to a claim shared across
    cases changes it for every linked case. That is the accepted trade-off.
    """

    __tablename__ = "claims"
    __table_args__ = (Index("ix_claims_status", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_token_id: Mapped[int | None] = _agent_token_column()

    claim_text: Mapped[str] = mapped_column(Text, nullable=False)
    claim_type: Mapped[ClaimType] = mapped_column(
        SAEnum(ClaimType), default=ClaimType.FACTUAL, nullable=False
    )
    status: Mapped[ClaimStatus] = mapped_column(
        SAEnum(ClaimStatus), default=ClaimStatus.ASSERTED, nullable=False
    )
    is_precedent: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    first_made_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    last_updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )
    dismissed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )
    # Last time embed_claim_text failed for this claim. NULL = embedding is
    # current. Set by upsert_claim_embedding when the embedding endpoint
    # returns a failure (LM Studio model not loaded, dim mismatch, etc.).
    # Cleared on successful re-embed. Provides persistent signal that
    # dedup is degraded for this claim — a future maintenance task can
    # query WHERE embedding_failed_at IS NOT NULL to retry.
    embedding_failed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )
    # Semantic-dedup vector (pgvector, HNSW-indexed). Plain nullable column —
    # no separate vector table — so it's written/cleared alongside the claim
    # row itself; see app/services/claim_embedding.py.
    embedding: Mapped[list[float] | None] = mapped_column(Vector(), nullable=True)

    evidence: Mapped[list[ClaimEvidence]] = relationship(
        "ClaimEvidence", back_populates="claim", cascade="all, delete-orphan"
    )


class ClaimEvidence(Base):
    """Link between a claim and a document that supports, contests, or refutes it."""

    __tablename__ = "claim_evidence"
    __table_args__ = (
        UniqueConstraint(
            "claim_id", "document_id", name="uq_claim_evidence_claim_document"
        ),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_token_id: Mapped[int | None] = _agent_token_column()
    claim_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("claims.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    document_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role: Mapped[ClaimEvidenceRole] = mapped_column(
        SAEnum(ClaimEvidenceRole), nullable=False
    )
    excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[RelationshipConfidence] = mapped_column(
        SAEnum(RelationshipConfidence),
        default=RelationshipConfidence.AI_DETECTED,
        nullable=False,
    )
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )

    claim: Mapped[Claim] = relationship("Claim", back_populates="evidence")
    document: Mapped[Document] = relationship(
        "Document", back_populates="claim_evidence"
    )


class ClaimMergeProposal(Base):
    """AI-proposed merge between a freshly-extracted claim and an existing one.

    Wave 2B. The dedup judge sees a new claim coming out of the extractor
    against the top-K embedding-nearest existing claims and emits a "merge"
    verdict for high-confidence matches. We don't auto-apply: a row lands
    here as PENDING. User confirms → new_claim's evidence rows get folded
    onto existing_claim_id and new_claim is deleted. User dismisses → both
    claims stand independently.
    """

    __tablename__ = "claim_merge_proposals"
    __table_args__ = (
        Index(
            "ix_claim_merge_proposals_status_pending",
            "status",
            postgresql_where=_sa_text("status = 'PENDING'"),
        ),
        Index("ix_claim_merge_proposals_new_claim", "new_claim_id"),
        Index("ix_claim_merge_proposals_existing_claim", "existing_claim_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    new_claim_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("claims.id", ondelete="CASCADE"),
        nullable=False,
    )
    existing_claim_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("claims.id", ondelete="CASCADE"),
        nullable=False,
    )
    confidence: Mapped[ProposalConfidence] = mapped_column(
        SAEnum(ProposalConfidence), nullable=False
    )
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[ProposalStatus] = mapped_column(
        SAEnum(ProposalStatus), default=ProposalStatus.PENDING, nullable=False
    )
    proposed_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    new_claim: Mapped[Claim] = relationship("Claim", foreign_keys=[new_claim_id])
    existing_claim: Mapped[Claim] = relationship(
        "Claim", foreign_keys=[existing_claim_id]
    )


class ClaimEvidenceProposal(Base):
    """AI-proposed evidence link from a document onto an existing claim.

    Wave 2B. Replaces the old auto-apply path in the claim extractor where
    the AI's `evidence_links` immediately wrote ClaimEvidence rows and
    sometimes auto-flipped status to REFUTED — frequently wrongly. Now the
    AI proposes; the user confirms before any evidence row lands.
    """

    __tablename__ = "claim_evidence_proposals"
    __table_args__ = (
        Index(
            "ix_claim_evidence_proposals_status_pending",
            "status",
            postgresql_where=_sa_text("status = 'PENDING'"),
        ),
        Index("ix_claim_evidence_proposals_target_claim", "target_claim_id"),
        Index(
            "uq_claim_evidence_proposals_pending_pair",
            "target_claim_id",
            "source_document_id",
            unique=True,
            postgresql_where=_sa_text("status = 'PENDING'"),
        ),
        Index(
            "ix_claim_evidence_proposals_source_document",
            "source_document_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    target_claim_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("claims.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_document_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    proposed_role: Mapped[ClaimEvidenceRole] = mapped_column(
        SAEnum(ClaimEvidenceRole), nullable=False
    )
    excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[ProposalConfidence] = mapped_column(
        SAEnum(ProposalConfidence), nullable=False
    )
    status: Mapped[ProposalStatus] = mapped_column(
        SAEnum(ProposalStatus), default=ProposalStatus.PENDING, nullable=False
    )
    proposed_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    target_claim: Mapped[Claim] = relationship("Claim", foreign_keys=[target_claim_id])
    source_document: Mapped[Document] = relationship(
        "Document", foreign_keys=[source_document_id]
    )


class UserReaction(Base):
    """Strategic reaction the user tags on a document during triage.

    These become high-weight context for the AI when answering later
    questions about the document or case.
    """

    __tablename__ = "user_reactions"
    __table_args__ = (Index("ix_user_reactions_reaction", "reaction"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_token_id: Mapped[int | None] = _agent_token_column()
    document_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("documents.id"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    reaction: Mapped[UserReactionType] = mapped_column(
        SAEnum(UserReactionType), nullable=False
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )

    document: Mapped[Document] = relationship("Document", back_populates="reactions")


class DocumentPin(Base):
    """Passage-anchored margin pin — close-reading annotation dropped during HUD review.

    Distinct from UserReaction (case-wide strategic tag). Pins are positional
    and may carry long-form notes.
    """

    __tablename__ = "document_pins"
    __table_args__ = (Index("ix_document_pins_passage", "passage_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_token_id: Mapped[int | None] = _agent_token_column()
    document_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("documents.id"), nullable=False, index=True
    )
    passage_id: Mapped[str] = mapped_column(String(12), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )

    document: Mapped[Document] = relationship("Document", back_populates="pins")


class DocumentChunk(Base):
    """A section-level slice of a document's extracted text.

    `embedding` holds the passage-level vector for semantic retrieval
    (pgvector, HNSW-indexed). It's a plain nullable column on this row — no
    separate vector table, no id-convention linkage — so deleting the chunk
    (which cascades from the document) drops the embedding with it.
    """

    __tablename__ = "document_chunks"
    __table_args__ = (Index("ix_document_chunks_document", "document_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    embedding: Mapped[list[float] | None] = mapped_column(Vector(), nullable=True)

    document: Mapped[Document] = relationship("Document", back_populates="chunks")


class User(Base):
    """An account. Authenticates via local password and/or OIDC.

    Email is the human identifier (stored lowercased). ``password_hash`` is
    nullable so OIDC-only accounts can exist without a local password.
    ``token_version`` is bumped on disable / password-reset to invalidate every
    outstanding signed-cookie session for this user.
    """

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("oidc_issuer", "oidc_subject", name="uq_users_oidc_identity"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String, unique=True, nullable=False, index=True)
    # URL/filesystem-safe unique slug — names this user's scan-ingest subfolder
    # (data/scans/incoming/<username>/). Generated from display_name/email.
    username: Mapped[str | None] = mapped_column(
        String, unique=True, nullable=True, index=True
    )
    password_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    display_name: Mapped[str | None] = mapped_column(String, nullable=True)
    role: Mapped[UserRole] = mapped_column(
        SAEnum(UserRole), default=UserRole.USER, nullable=False
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, index=True
    )
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # OIDC linkage (Phase 2) — `sub` + issuer of the external identity.
    oidc_subject: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    oidc_issuer: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @validates("email")
    def _normalize_email(self, key, value):
        return value.strip().lower() if value else value


class AppSettings(Base):
    """Single-row global application/worker configuration.

    Holds settings that are NOT per-user and are read by background workers
    that have no request context: AI instance config, extraction/ingestion
    engine, reindex/dedup job state, global party identity.
    """

    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    settings_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, default=lambda: {}, nullable=True
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=True
    )


class HomeBriefing(Base):
    """One generated-locally morning briefing per user and day (issue #175).

    ``queued_at`` is the dispatch claim: set atomically when a worker is
    sent to generate, cleared on terminal exit, so a Home polled every few
    seconds cannot fan out duplicate AI calls."""

    __tablename__ = "home_briefings"
    __table_args__ = (
        UniqueConstraint("user_id", "day", name="uq_home_briefings_user_day"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    day: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="processing")
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    priorities: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    model_label: Mapped[str | None] = mapped_column(String, nullable=True)
    # True when the generating endpoint was on the public internet
    # (ai_provider.is_external_endpoint); the card must not claim "local" then.
    external: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=_sa_text("false")
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class GmailMessageIndex(Base):
    """Metadata-only mirror of a user's allowlisted Gmail messages.

    Built by ``index_gmail_mailbox`` so the import page can show, group by case
    reference and order the whole history *before* anything is ingested. It is a
    cache of the mailbox, not case data: it survives "Clear all data" so a wipe
    doesn't force a full re-index. Whether a message is ingested is never stored
    here — it is derived at read time from ``ingest_batches`` so it stays correct
    after a bundle is deleted.
    """

    __tablename__ = "gmail_message_index"
    __table_args__ = (
        UniqueConstraint("owner_id", "gmail_id", name="uq_gmail_index_owner_gmail"),
        Index("ix_gmail_index_owner_sent", "owner_id", "sent_at"),
        Index("ix_gmail_index_owner_group", "owner_id", "group_key"),
        # Message-ID <-> batch join (ingested-ness, thread_header_linker) and
        # the thread lookup behind the Gmail-thread fallback.
        Index("ix_gmail_index_owner_message", "owner_id", "message_id"),
        Index("ix_gmail_index_owner_thread", "owner_id", "thread_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    gmail_id: Mapped[str] = mapped_column(String, nullable=False)
    thread_id: Mapped[str] = mapped_column(String, nullable=False)
    # RFC 5322 Message-ID header — what ingest_raw_email dedups on.
    message_id: Mapped[str | None] = mapped_column(String, nullable=True)
    sender: Mapped[str | None] = mapped_column(String, nullable=True)
    subject: Mapped[str | None] = mapped_column(String, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # When Gmail received it (internalDate) — what "new since the sync point" means;
    # sent_at is the sender-controlled Date header. NULL on rows indexed before this existed.
    received_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Case references parsed from this message's own subject.
    internal_id: Mapped[str | None] = mapped_column(String, nullable=True)
    az_court: Mapped[str | None] = mapped_column(String, nullable=True)
    # Effective group: own reference, else inherited from the thread. NULL =
    # unreferenced. group_kind is "internal_id" or "az_court".
    group_key: Mapped[str | None] = mapped_column(String, nullable=True)
    group_kind: Mapped[str | None] = mapped_column(String, nullable=True)
    # Best-effort: Gmail's metadata format doesn't always list attachment parts.
    has_attachments: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=_sa_text("false")
    )
    size_estimate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    indexed_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow
    )


class UserSettings(Base):
    __tablename__ = "user_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
        index=True,
    )
    settings_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON,
        default=lambda: {
            "theme": "system",
            "dashboard_cards": {
                "action_items": True,
                "costs": True,
                "documents": True,
            },
        },
        nullable=True,
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=True
    )


class CaseShare(Base):
    """Grants a non-owner user access to a case (Phase 3 hybrid sharing).

    The owner (Case.owner_id) always has full access; CaseShare rows add other
    users at viewer (read) or editor (mutate) level.
    """

    __tablename__ = "case_shares"
    __table_args__ = (
        UniqueConstraint("case_id", "user_id", name="uq_case_shares_case_user"),
        Index("ix_case_shares_case", "case_id"),
        Index("ix_case_shares_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    permission: Mapped[CaseAccessLevel] = mapped_column(
        SAEnum(CaseAccessLevel), nullable=False
    )
    granted_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )


class ApiToken(Base):
    """A bearer credential an external agent uses against the MCP endpoint.

    Acts as its ``user``: the token can never see or edit more than that user
    can. ``all_cases`` is a true wildcard (cases created later are covered);
    otherwise the reachable cases are the ``ApiTokenCase`` rows. Only the
    sha256 of the secret is stored. Revocation is soft so rows written by the
    token keep resolving to a name.

    ``prefix`` keeps the first characters of the secret purely so the user can
    tell tokens apart in the list. Threat model: a database dump reveals those
    few characters, which is a negligible head start against a 256-bit random
    secret; do not lengthen it.
    """

    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    # unique=True with index=True emits ONE unique index (ix_api_tokens_token_hash),
    # the one verify() looks up by; there is no second non-unique twin.
    token_hash: Mapped[str] = mapped_column(
        String, unique=True, nullable=False, index=True
    )
    # First characters of the secret, so the user can tell tokens apart.
    prefix: Mapped[str] = mapped_column(String, nullable=False)
    access: Mapped[ApiTokenAccess] = mapped_column(
        SAEnum(ApiTokenAccess), nullable=False
    )
    all_cases: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # OAUTH tokens are grants made by an MCP client through the consent page: the
    # bearer secret is a short-lived access token that rotates (see OAuthGrant).
    kind: Mapped[ApiTokenKind] = mapped_column(
        SAEnum(ApiTokenKind), default=ApiTokenKind.STATIC, nullable=False
    )
    oauth_client_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey("oauth_clients.client_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped[User] = relationship("User")
    cases: Mapped[list[ApiTokenCase]] = relationship(
        "ApiTokenCase", cascade="all, delete-orphan", passive_deletes=True
    )
    oauth_client: Mapped[OAuthClient | None] = relationship("OAuthClient")
    grant: Mapped[OAuthGrant | None] = relationship(
        "OAuthGrant", uselist=False, cascade="all, delete-orphan", passive_deletes=True
    )


class ApiTokenCase(Base):
    """One case in a non-wildcard token's scope."""

    __tablename__ = "api_token_cases"

    token_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("api_tokens.id", ondelete="CASCADE"), primary_key=True
    )
    # Also indexed on its own: merge_cases and case cascades look rows up by
    # case_id alone, which the (token_id, case_id) primary key cannot serve.
    case_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="CASCADE", onupdate="CASCADE"),
        primary_key=True,
        index=True,
    )


class OAuthClient(Base):
    """A dynamically registered MCP client (public, PKCE-only).

    ``info`` is the RFC 7591 client record the SDK's registration handler built
    (redirect URIs, client name, grant types), kept verbatim so the SDK's own
    request validation runs against exactly what was registered.
    """

    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String, primary_key=True)
    info: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )


class OAuthCode(Base):
    """A one-time authorization code awaiting exchange at the token endpoint.

    Holds the consent decision (who, which cases, read or read-write); the
    ``ApiToken`` is only created when the code is redeemed, so an unused code
    leaves no credential behind. Stored hashed; deleted on use.
    """

    __tablename__ = "oauth_codes"

    code_hash: Mapped[str] = mapped_column(String, primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("oauth_clients.client_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    redirect_uri: Mapped[str] = mapped_column(String, nullable=False)
    redirect_uri_provided_explicitly: Mapped[bool] = mapped_column(
        Boolean, nullable=False
    )
    code_challenge: Mapped[str] = mapped_column(String, nullable=False)
    resource: Mapped[str | None] = mapped_column(String, nullable=True)
    access: Mapped[ApiTokenAccess] = mapped_column(
        SAEnum(ApiTokenAccess), nullable=False
    )
    all_cases: Mapped[bool] = mapped_column(Boolean, nullable=False)
    case_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class OAuthGrant(Base):
    """Rotating credentials behind an OAuth ``ApiToken``.

    The token's ``token_hash`` is the hash of the current access token (valid
    until ``access_expires_at``); the refresh token is stored hashed and rotated
    on every use. The previous refresh hash is kept so presenting an already
    rotated token — a sign it leaked — revokes the whole grant.
    """

    __tablename__ = "oauth_grants"

    api_token_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("api_tokens.id", ondelete="CASCADE"), primary_key=True
    )
    refresh_hash: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    previous_refresh_hash: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )
    refresh_expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    access_expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    resource: Mapped[str | None] = mapped_column(String, nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False, index=True
    )
    # The acting user, when a request drove the event. NULL for system/worker
    # events; `actor_label` then names the non-user actor ("system", "celery").
    actor_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    actor_label: Mapped[str | None] = mapped_column(String, nullable=True)
    event_type: Mapped[AuditEventType] = mapped_column(
        SAEnum(AuditEventType), nullable=False, index=True
    )
    target_type: Mapped[str | None] = mapped_column(String, nullable=True)
    target_id: Mapped[str | None] = mapped_column(String, nullable=True)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class LegalCost(Base):
    """
    A single cost position in the German legal cost system.

    German legal costs are governed by:
    - RVG (Rechtsanwaltsvergütungsgesetz) — lawyer fees
    - GKG (Gerichtskostengesetz) — court fees
    - JVEG (Justizvergütungs- und -entschädigungsgesetz) — expert/witness fees
    - §§ 91–107 ZPO — cost allocation ("loser pays")

    The Streitwert (value in dispute) drives all RVG and GKG calculations.
    """

    __tablename__ = "legal_costs"
    __table_args__ = (
        Index("ix_legal_costs_case_status", "case_id", "status"),
        Index("ix_legal_costs_status_due", "status", "due_at"),
        Index("ix_legal_costs_case_proceeding", "case_id", "proceeding_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
        index=True,
    )
    proceeding_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("proceedings.id"), nullable=True, index=True
    )

    category: Mapped[CostCategory] = mapped_column(SAEnum(CostCategory), nullable=False)
    status: Mapped[CostStatus] = mapped_column(
        SAEnum(CostStatus), default=CostStatus.OFFEN, nullable=False, index=True
    )

    # Human-readable label, e.g. "Verfahrensgebühr 1. Instanz"
    title: Mapped[str] = mapped_column(String, nullable=False)
    # Statutory position reference, e.g. "Nr. 3100 VV RVG" or "KV GKG Nr. 1210"
    rvg_position: Mapped[str | None] = mapped_column(String, nullable=True)

    # Amounts in EUR
    amount_net: Mapped[float] = mapped_column(Float, nullable=False)  # Nettobetrag
    vat_rate: Mapped[float | None] = mapped_column(
        Float, default=0.0, nullable=True
    )  # 0.19 for lawyer, 0.0 for court
    amount_gross: Mapped[float] = mapped_column(
        Float, nullable=False
    )  # Bruttobetrag (net + VAT)
    amount_paid: Mapped[float | None] = mapped_column(
        Float, default=0.0, nullable=True
    )  # Bereits bezahlt von uns
    amount_reimbursed: Mapped[float | None] = mapped_column(
        Float, default=0.0, nullable=True
    )  # Vom Gegner erstattet

    # VORSCHUSS rows only: the fee it is a part payment of (``AdvanceFor``).
    # NULL = unknown (manual rows), counted on top of the fees.
    advance_for: Mapped[str | None] = mapped_column(String, nullable=True)

    # German-specific metadata
    streitwert: Mapped[float | None] = mapped_column(
        Float, nullable=True
    )  # Streitwert basis for this position
    gebuehren_faktor: Mapped[float | None] = mapped_column(
        Float, nullable=True
    )  # RVG factor, e.g. 1.3 for Verfahrensgebühr
    is_reimbursable: Mapped[bool | None] = mapped_column(
        Boolean, default=True, nullable=True
    )  # Erstattungsfähig nach §91 ZPO

    # Dates
    issued_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )  # Rechnung / Kostenfestsetzung
    due_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )  # Fälligkeitsdatum
    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )  # Bezahlt am

    source_document_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Vorschuss row points to the final-invoice row it offsets (null until reconciled)
    offsets_cost_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("legal_costs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # True when this row was auto-materialized by cost_service.materialize_cost_signal
    auto_created: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # True once a user paid, reimbursed or edited the row: automatic dedup never
    # removes it (``auto_created`` stays, so it still counts as the invoice's row)
    user_edited: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Set when the user removed an automatic row: it stays as a tombstone so the
    # next enrichment of its document does not book the invoice again, and every
    # total, list and reminder leaves it out.
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )

    case: Mapped[Case] = relationship("Case")
    proceeding: Mapped[Proceeding | None] = relationship("Proceeding")
    source_document: Mapped[Document | None] = relationship(
        "Document", back_populates="legal_costs", foreign_keys=[source_document_id]
    )
    offsets_cost: Mapped[LegalCost | None] = relationship(
        "LegalCost",
        primaryjoin="LegalCost.offsets_cost_id == LegalCost.id",
        foreign_keys="[LegalCost.offsets_cost_id]",
        uselist=False,
    )

    @validates("case_id")
    def validate_case_id(self, key, case_id):
        return normalize_case_id(case_id)


class CostSignal(Base):
    """Cost-regime metadata event derived from a source document.

    Sibling to LegalCost. LegalCost holds money items (invoices, Vorschuss) with
    OFFEN→BEZAHLT workflow. CostSignal holds informational facts (Streitwert,
    Kostenentscheidung, PKH-Beschluss) extracted from rulings — they describe
    HOW costs are calculated but are not costs themselves.
    """

    __tablename__ = "cost_signals"
    __table_args__ = (
        UniqueConstraint(
            "source_document_id", "signal_type", name="uq_cost_signal_doc_type"
        ),
        Index("ix_cost_signals_proc_type", "proceeding_id", "signal_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
        index=True,
    )
    proceeding_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("proceedings.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    source_document_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    signal_type: Mapped[CostSignalType] = mapped_column(
        SAEnum(CostSignalType, values_callable=lambda obj: [e.value for e in obj]),
        nullable=False,
        index=True,
    )

    amount: Mapped[float | None] = mapped_column(
        Float, nullable=True
    )  # Streitwert value or PKH monthly rate
    allocation: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )  # cost_ruling: {"loser": 1.0} etc.
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    issued_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )

    case: Mapped[Case] = relationship("Case")
    proceeding: Mapped[Proceeding | None] = relationship(
        "Proceeding", back_populates="cost_signals"
    )
    source_document: Mapped[Document] = relationship(
        "Document", back_populates="cost_signals"
    )

    @validates("case_id")
    def validate_case_id(self, key, case_id):
        return normalize_case_id(case_id)


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (Index("ix_conversations_scope", "scope_type", "scope_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope_type: Mapped[str] = mapped_column(
        String, nullable=False
    )  # "document" | "case"
    scope_id: Mapped[str] = mapped_column(
        String, nullable=False
    )  # doc id (str) or case id (ADV-024-A)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )

    messages: Mapped[list[ConversationMessage]] = relationship(
        "ConversationMessage",
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="ConversationMessage.ingest_date",
    )

    @validates("scope_id")
    def validate_scope_id(self, key, scope_id):
        if self.scope_type == "case":
            return normalize_case_id(scope_id)
        return scope_id


class ConversationMessage(Base):
    __tablename__ = "conversation_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role: Mapped[str] = mapped_column(String, nullable=False)  # "user" | "assistant"
    content: Mapped[str] = mapped_column(Text, nullable=False)
    context_document_ids: Mapped[list[Any] | None] = mapped_column(
        JSON, nullable=True
    )  # [doc_id, ...] cited
    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )

    conversation: Mapped[Conversation] = relationship(
        "Conversation", back_populates="messages"
    )


class Entity(Base):
    """
    Extracted entities from documents, aggregated per case.

    Enables quick pivot from case to key people, organizations,
    dates, financial amounts, and legal categories.
    """

    __tablename__ = "entities"
    __table_args__ = (Index("ix_entities_case_type", "case_id", "type"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
        index=True,
    )

    type: Mapped[EntityType] = mapped_column(
        SAEnum(EntityType), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    # The address this correspondent writes from, read off the From header of a
    # mail whose sender matches the name (never invented from the text).
    email: Mapped[str | None] = mapped_column(String, nullable=True)

    # Source tracking
    source_document_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Additional metadata (confidence, positions, extracted context)
    extra_data: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    ingest_date: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )

    case: Mapped[Case] = relationship("Case")
    source_document: Mapped[Document | None] = relationship("Document")

    @validates("case_id")
    def validate_case_id(self, key, case_id):
        return normalize_case_id(case_id)


def _values(enum_cls):
    return SAEnum(enum_cls, values_callable=lambda obj: [e.value for e in obj])


class AiReviewFinding(Base):
    """A second opinion on one piece of AI output (``ai_review_service``).

    Written by an MCP agent (``agent_token_id``) or the cloud verifier. ``agree``
    is stored as ``noted``; ``disagree``/``uncertain`` stay ``pending`` until the
    user confirms (applying ``proposed_value`` through the target's own service)
    or dismisses it. ``ai_value`` is the output as it was when the finding was
    recorded; once the output changes, a pending finding becomes ``stale``.
    """

    __tablename__ = "ai_review_findings"
    __table_args__ = (
        Index(
            "ix_ai_review_findings_pending",
            "status",
            postgresql_where=_sa_text("status = 'pending'"),
        ),
        # One open finding per reviewer and target: a repeated review updates it.
        Index(
            "uq_ai_review_findings_pending_target",
            "reviewer_kind",
            _sa_text("coalesce(agent_token_id, 0)"),
            "target_kind",
            "case_id",
            _sa_text("coalesce(document_id, 0)"),
            _sa_text("coalesce(target_id, 0)"),
            _sa_text("coalesce(field, '')"),
            unique=True,
            postgresql_where=_sa_text("status = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reviewer_kind: Mapped[ReviewerKind] = mapped_column(
        _values(ReviewerKind), nullable=False
    )
    agent_token_id: Mapped[int | None] = _agent_token_column()
    target_kind: Mapped[ReviewTargetKind] = mapped_column(
        _values(ReviewTargetKind), nullable=False
    )
    document_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    case_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
        index=True,
    )
    # The relationship, claim, proposal, action item, cost signal or entity.
    target_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    field: Mapped[str | None] = mapped_column(String, nullable=True)
    verdict: Mapped[ReviewVerdict] = mapped_column(
        _values(ReviewVerdict), nullable=False
    )
    ai_value: Mapped[Any] = mapped_column(JSON, nullable=True)
    proposed_value: Mapped[Any] = mapped_column(JSON, nullable=True)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    cited_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Model and prompt version of the stage (or brief) that produced ai_value.
    reviewed_model: Mapped[str | None] = mapped_column(String, nullable=True)
    reviewed_prompt_version: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[ReviewFindingStatus] = mapped_column(
        _values(ReviewFindingStatus), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class VerifierBatch(Base):
    """A message batch that exists at Anthropic until it is deleted there.

    Written together with the batch id of its checks, and deliberately without a
    foreign key: deleting a document or a case (or Clear all data) removes the
    ``VerifierBatchCheck`` rows, but the batch and its prompts stay downloadable
    for 29 days, so the delete step works from this registry. No document text.
    """

    __tablename__ = "verifier_batches"

    batch_id: Mapped[str] = mapped_column(String, primary_key=True)
    endpoint_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )


class VerifierBatchCheck(Base):
    """One verifier check waiting for, or travelling in, an Anthropic message
    batch (``app/services/intelligence/verifier_batch.py``).

    ``document_id`` is None for a case brief. ``state``: ``waiting`` (to be sent
    by the next run), ``submitting`` (claimed; ``batch_id`` still empty until the
    request answered), ``submitted`` (``batch_id`` set), ``collected`` (results
    read, the batch not yet deleted at Anthropic: it keeps ``batch_id`` and
    ``outcome`` until the delete went through) and ``failed`` (no answer; kept so
    the reason stays visible, replaced by the next check of the same target).
    ``offered`` holds the items with the values that were sent, never document
    text or prompts, so a result is only recorded where those values still hold.
    ``request_hash`` is what ``Document.meta["verified_request"]`` is compared
    with.
    """

    __tablename__ = "verifier_batch_checks"
    __table_args__ = (
        # One open check per target: a second one changes nothing.
        Index(
            "uq_verifier_batch_checks_open_target",
            "case_id",
            _sa_text("coalesce(document_id, 0)"),
            unique=True,
            postgresql_where=_sa_text(
                "state in ('waiting', 'submitting', 'submitted')"
            ),
        ),
        Index("ix_verifier_batch_checks_batch_id", "batch_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("cases.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
        index=True,
    )
    document_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=True
    )
    state: Mapped[str] = mapped_column(String, nullable=False, default="waiting")
    # How the answer was handled once ``collected``: recorded, retry or failed.
    outcome: Mapped[str | None] = mapped_column(String, nullable=True)
    batch_id: Mapped[str | None] = mapped_column(String, nullable=True)
    endpoint_id: Mapped[str | None] = mapped_column(String, nullable=True)
    model: Mapped[str | None] = mapped_column(String, nullable=True)
    offered: Mapped[Any] = mapped_column(JSON, nullable=True)
    request_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    # Results that came back errored or expired, the check goes back once.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
    # When the row last changed state: a ``submitting`` row without a batch id
    # for 15 minutes is sent again.
    state_changed_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
