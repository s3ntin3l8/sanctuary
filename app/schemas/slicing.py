"""Slicing review: splitting a scanned multi-page PDF into documents."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class SlicingPage(BaseModel):
    page: int
    text_head: str
    text_tail: str
    has_thumbnail: bool
    blank: bool = False


CutKind = Literal["letter", "forwarded", "attachment"]


class ProposedCut(BaseModel):
    page: int
    confidence: Literal["high", "medium", "low"] | None
    kind: CutKind
    notes: str | None


class SlicingView(BaseModel):
    """The cut review of one source: a scanned batch, or an existing PDF document."""

    batch_id: int | None = None
    document_id: int | None = None
    subject: str | None
    # not_started: a held PDF with no split proposal yet.
    status: Literal["not_started", "preparing", "ready", "failed", "done"]
    page_count: int
    pages: list[SlicingPage]
    proposed_cuts: list[ProposedCut]
    error: str | None
    progress_done: int | None = None
    progress_total: int | None = None
    progress_phase: Literal["ocr", "ai"] | None = None
    # The document (and its email) waits for the decision to split or keep it whole.
    held_for_split: bool = False
    # Page breaks the AI could not judge (timeout, busy model, error).
    ai_failed: int = 0
    # ``proposed_cuts`` are an agent's suggestion, not the local model's proposal.
    suggested_by_agent: bool = False


class SuggestedCut(BaseModel):
    """One cut an agent suggests: ``page`` is the first page of a new part."""

    page: int = Field(description="First page of a new part, from 2 to the page count.")
    kind: CutKind
    note: str | None = Field(default=None, max_length=200)


class SliceCut(BaseModel):
    """Split after ``page`` (1 ≤ page < page_count); ``kind`` says what the next
    part is: a new letter, a letter the covering letter above passes on, or an
    attachment of the letter (new or forwarded) before it."""

    page: int
    kind: CutKind


class SlicingConfirm(BaseModel):
    cuts: list[SliceCut] = Field(default_factory=list)
    # 1-based pages to drop; they end up in no document. Out-of-range pages are ignored.
    discard: list[int] = Field(default_factory=list)
    # Split a document although fields edited by hand are lost with it.
    # A scanned batch has no document yet and ignores this.
    discard_edits: bool = False


class SlicingConfirmed(BaseModel):
    document_ids: list[int]


class SlicingKept(BaseModel):
    document_id: int
