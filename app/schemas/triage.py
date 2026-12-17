"""The triage inbox: bundles awaiting review, their documents and actions."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.models.enums import (
    DocumentRole,
    IngestBatchSourceType,
    OriginatorType,
    PipelineState,
    ProceedingCourtLevel,
    SignificanceTier,
)

BundleStatus = Literal["stuck", "processing", "needs_classification", "needs_review"]
PipelineFilter = Literal["ready", "review_metadata", "processing", "failed"]


class TriageDocument(BaseModel):
    id: int
    title: str
    role: DocumentRole
    depth: int
    originator_type: OriginatorType
    significance_tier: SignificanceTier | None
    pipeline_state: PipelineState
    needs_review: bool
    review_reasons: list[str]
    summary_pending: bool
    page_count: int
    is_proof: bool
    sub_group_id: int | None
    reference_inherited: bool
    exhibit_label: str | None
    held_for_split: bool
    proceeding_id: int | None
    # The letter it belongs to, and whether it is the text of a mail (which
    # takes no part in a hierarchy): what the bundle tree offers as targets.
    parent_id: int | None
    is_email_body: bool


class TriageSubGroup(BaseModel):
    id: str
    sub_group_id: int | None
    label: str
    lead_doc_id: int | None
    suggested_case_id: str | None
    suggested_case_title: str | None
    case_confidence: str | None
    doc_ids: list[int]


class TriageProceeding(BaseModel):
    id: int
    az_court: str | None
    court_name: str
    court_level: ProceedingCourtLevel


class TriageCaseSuggestion(BaseModel):
    case_id: str
    title: str | None
    is_draft: bool
    exists: bool


class TriageActionDate(BaseModel):
    title: str
    due_date: datetime | None


class BundlePipeline(BaseModel):
    total: int
    counts: dict[PipelineState, int]
    active_label: str | None
    failed_error: str | None


class TriageBundle(BaseModel):
    key: str
    batch_id: int | None
    is_synthetic: bool
    source_type: IngestBatchSourceType
    subject: str | None
    # What the bundle row calls itself: the email subject, or for a scan/upload
    # (whose subject is only a file name) the lead document's title.
    title: str
    sender_email: str | None
    received_source: str | None = None
    source_review_reasons: list[str] = Field(default_factory=list)
    email_source_count: int = 0
    received_at: datetime
    status: BundleStatus
    pipeline_filter: PipelineFilter
    pipeline: BundlePipeline
    confirmed_case_id: str | None
    confirmed_case_title: str | None
    suggestion: TriageCaseSuggestion | None
    proceeding: TriageProceeding | None
    doc_count: int
    total_pages: int
    originator_types: list[OriginatorType]
    action_dates: list[TriageActionDate]
    has_manual_groups: bool
    has_unconfirmed_metadata: bool
    open_review_reasons: list[str]
    summaries_pending: int
    to_confirm_count: int
    lead_doc_id: int | None
    documents: list[TriageDocument]
    sub_groups: list[TriageSubGroup]


class TriageStats(BaseModel):
    pending: int
    needs_classification: int
    needs_review: int
    stuck: int
    processing: int
    failed_docs: int
    first_failed_doc_id: int | None
    drafts_pending: int
    first_draft_doc_id: int | None


class PickerOption(BaseModel):
    value: str
    label: str
    # Secondary line under the label: the case title, or the court of an Aktenzeichen.
    detail: str | None = None


class PickerCase(BaseModel):
    id: str
    title: str
    is_draft: bool = False


class PickerProceeding(BaseModel):
    id: int
    case_id: str
    label: str


class SlicingQueueItem(BaseModel):
    batch_id: int
    subject: str | None
    page_count: int | None
    status: str
    received_at: datetime | None = None
    progress_done: int | None = None
    progress_total: int | None = None
    progress_phase: Literal["ocr", "ai"] | None = None
    proposed_cut_count: int | None = None


class TriageView(BaseModel):
    bundles: list[TriageBundle]
    stats: TriageStats
    filter_options: dict[str, list[PickerOption]]
    cases: list[PickerCase]
    proceedings: list[PickerProceeding]
    slicing_queue: list[SlicingQueueItem]


class TriageConfirm(BaseModel):
    """Route a bundle (or loose document) to a case.

    ``confirm_bundle`` finalises and removes it from triage; ``assign_case``
    keeps it in the inbox for further per-document review.
    """

    batch_id: int | None = None
    doc_id: int | None = None
    action: Literal["confirm_bundle", "assign_case"] = "confirm_bundle"
    case_id: str | None = None
    new_case_id: str | None = Field(default=None, max_length=64)
    new_case_title: str | None = Field(default=None, max_length=255)
    proceeding_id: int | None = None
    # With ``batch_id`` and ``assign_case``: file only this document of the
    # bundle under ``proceeding_id`` (the pick is kept against automatic
    # re-filing). Absent: the whole bundle follows the pick.
    document_id: int | None = None


class ConfirmedCase(BaseModel):
    id: str
    title: str
    action: Literal["created", "assigned", "ratified"]


class ConfirmedProceeding(BaseModel):
    """How a proceeding pick came out, for the toast."""

    id: int
    az_court: str | None
    scope: Literal["document", "bundle"]
    # Documents of the bundle now in the proceeding / in another one / in total.
    filed: int
    kept_own: int
    total: int


class TriageConfirmResult(BaseModel):
    bundle: TriageBundle | None
    case: ConfirmedCase
    proceeding: ConfirmedProceeding | None = None


class BatchKeys(BaseModel):
    keys: list[str] = Field(min_length=1)


class BatchAssign(BatchKeys):
    case_id: str | None = None
    new_case_id: str | None = Field(default=None, max_length=64)
    new_case_title: str | None = Field(default=None, max_length=255)
    proceeding_id: int | None = None


class BatchRemoveResult(BaseModel):
    removed_keys: list[str]
    skipped: list[str]


class BatchRetryResult(BaseModel):
    retried_keys: list[str]
    skipped: list[str]


class BatchResult(BaseModel):
    confirmed: int
    skipped: int
    bundles: list[TriageBundle]
    removed_keys: list[str]


class TitleUpdate(BaseModel):
    title: str = Field(max_length=500)

    @field_validator("title")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Title must not be empty")
        return value


class GroupRename(BaseModel):
    label: str = ""
    lead_doc_id: int | None = None


class GroupTarget(BaseModel):
    lead_doc_id: int | None = None


class GroupOrder(BaseModel):
    doc_ids: list[int] = Field(min_length=1)
    lead_doc_id: int | None = None


class CoverUpdate(BaseModel):
    doc_id: int


class ParentUpdate(BaseModel):
    """The letter a document belongs to; null puts it at the top level."""

    parent_id: int | None
