"""Command-palette search results."""

from __future__ import annotations

from pydantic import BaseModel

from app.models.enums import CaseStatus


class SearchDocument(BaseModel):
    id: int
    title: str
    case_id: str | None
    batch_id: int | None = None
    # Key of the bundle in this user's triage feed, else null.
    triage_key: str | None = None


class SearchBundle(BaseModel):
    batch_id: int
    key: str
    title: str
    doc_count: int


class SearchCase(BaseModel):
    id: str
    title: str
    status: CaseStatus


class SearchContact(BaseModel):
    name: str


class SearchResults(BaseModel):
    documents: list[SearchDocument]
    bundles: list[SearchBundle]
    cases: list[SearchCase]
    contacts: list[SearchContact]
    total: int
