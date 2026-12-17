"""The document-processing queue (what the Celery workers are doing)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.models.enums import PipelineStage
from app.schemas.gmail_import import GmailImportStatus


class QueueItem(BaseModel):
    kind: Literal["doc", "batch", "slicing"]
    # None for a scan awaiting slicing: it isn't in the document pipeline yet.
    stage: PipelineStage | None
    label: str
    doc_id: int | None
    batch_id: int | None
    doc_count: int
    # Why a queued item isn't running yet, when that is deliberate.
    note: str | None = None
    # From the stage row: when it started (executing) or its retry schedule.
    started_at: datetime | None = None
    attempt: int | None = None
    max_attempts: int | None = None
    next_at: datetime | None = None


class BlockedItem(BaseModel):
    """One email or scan that waits for a decision of the user."""

    kind: Literal["email", "scan"]
    batch_id: int
    label: str
    # What the user has to do there.
    note: str
    # Documents of the email that wait for it; 0 for a scan, which has none yet.
    doc_count: int
    # The held PDF an email's link opens. None for a scan, and when the user may
    # see the email but not decide on it.
    doc_id: int | None = None


class FailedStage(BaseModel):
    stage: str
    error: str
    attempt: int | None = None


class FailedDoc(BaseModel):
    doc_id: int
    batch_id: int | None
    title: str
    # Every failed stage, root cause first (downstream ones often just say
    # "upstream X failed").
    stages: list[FailedStage]


class RecentStage(BaseModel):
    doc_id: int
    batch_id: int | None
    title: str
    stage: str
    completed_at: datetime
    duration_ms: int | None


class WorkerStatus(BaseModel):
    name: str
    up: bool
    concurrency: int


class QueueDepth(BaseModel):
    interactive: int
    remote: int
    ingest: int
    ai: int
    maintenance: int


class HostGateStatus(BaseModel):
    holders: list[str]
    waiting: int
    # Chat calls waiting for the gate or deferring for pending OCR.
    chat_waiting: int = 0


class GateStatus(BaseModel):
    # Model families currently holding the gate (chandra / qwen / verifier /
    # embed), over all hosts; `hosts` has the same per host key.
    holders: list[str]
    waiting: int
    hosts: dict[str, HostGateStatus] = {}


class HostStatus(BaseModel):
    """One model host in use and how busy it is."""

    # Only for admins: a host name can reveal the internal network.
    host: str | None
    # chat / ocr / embed / verifier: the roles that run on this host and share
    # its limit.
    roles: list[str]
    # Requests running on the host right now (more than `limit` is possible:
    # a chat request a person waits for does not wait) and the same per role.
    # None when Redis cannot be read: unknown, not 0.
    running: int | None
    by_role: dict[str, int] | None
    limit: int
    # Why the chat host is not full although chat work waits, when known.
    note: str | None = None


class SystemStatus(BaseModel):
    """Each part is None when it can't be read (Redis or the workers are down)."""

    workers: list[WorkerStatus] | None
    queue_depth: QueueDepth | None
    gpu_gate: GateStatus | None
    hosts: list[HostStatus] | None


class QueueCounts(BaseModel):
    executing: int
    queued: int
    # Rows of the Blocked list (one per email or scan), not documents.
    blocked: int
    failed: int


class QueueView(BaseModel):
    counts: QueueCounts
    executing: list[QueueItem]
    queued: list[QueueItem]
    blocked: list[BlockedItem]
    failed: list[FailedDoc]
    recent: list[RecentStage]
    # Labels of the AI calls in flight right now, e.g. "enrich:doc:42".
    ai_calls: list[str]
    system: SystemStatus
    # The user's Gmail import while it runs (and briefly after), else None.
    gmail_import: GmailImportStatus | None = None
