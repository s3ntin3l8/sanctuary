"""Settings tabs: account, Gmail, identity, AI & models, appearance, data."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import UserRole
from app.services.ingestion.gmail import LABEL_FORBIDDEN

# --- Account -----------------------------------------------------------------


class AccountView(BaseModel):
    email: str
    display_name: str | None
    role: UserRole
    has_password: bool


class ProfileUpdate(BaseModel):
    display_name: str = ""


class EmailChange(BaseModel):
    new_email: str
    current_password: str = ""


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


# --- Gmail -------------------------------------------------------------------

# off: nothing in the background · notify: index new mail and offer it for import ·
# auto: import new mail as it arrives.
SyncMode = Literal["off", "notify", "auto"]


class GmailOAuthClientView(BaseModel):
    """The instance-wide Google OAuth client. The secret is never returned."""

    configured: bool
    # "ui" = saved in Settings, "env" = GMAIL_* environment fallback.
    source: Literal["ui", "env"] | None
    client_id: str
    has_secret: bool
    # What Google must have registered: the stored/env value, else the callback
    # on the host this request came in on.
    redirect_uri: str
    # Only admins may change it; everyone sees whether it is set up.
    can_edit: bool
    # The stored secret cannot be read (SECRETS_ENCRYPTION_KEY wrong or missing).
    error: str | None = None


class GmailOAuthClientUpdate(BaseModel):
    client_id: str = Field(min_length=1, max_length=300)
    # None keeps the stored secret.
    client_secret: str | None = Field(default=None, max_length=300)
    redirect_uri: str = Field(min_length=1, max_length=500)

    @field_validator("client_id", "client_secret", "redirect_uri")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return v.strip() if v is not None else None

    @field_validator("client_id")
    @classmethod
    def _client_id_shape(cls, v: str) -> str:
        if not v.endswith(".apps.googleusercontent.com"):
            raise ValueError("A Google client ID ends in .apps.googleusercontent.com")
        return v

    @field_validator("redirect_uri")
    @classmethod
    def _redirect_scheme(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("The redirect URI must start with http:// or https://")
        return v


class GmailView(BaseModel):
    oauth_client: GmailOAuthClientView
    connected: bool
    connected_at: str | None
    last_sync_at: str | None
    allowlist: list[str]
    label_filter: str
    include_sent: bool
    # Read-only: the connected account's address and send-as aliases.
    own_addresses: list[str]
    oauth_start_url: str
    sync_mode: SyncMode
    # When the last new-mail check (notify mode) reached Gmail.
    last_check_at: str | None
    last_sync_result: str | None
    last_sync_error: str | None
    # The stored grant is unusable; only reconnecting fixes it.
    reconnect_required: bool
    failed_count: int
    # An active AI endpoint (chat/embed/OCR) is on the public internet, so
    # imported mail would leave this machine.
    ai_external: bool


class GmailSyncMode(BaseModel):
    mode: SyncMode


class GmailResetSync(BaseModel):
    # Move the sync watermark here; omitted = now. Never cleared.
    since: date | None = None

    @field_validator("since")
    @classmethod
    def _not_in_the_future(cls, value: date | None) -> date | None:
        # A future watermark would silently skip every message until then.
        if value is not None and value > datetime.now(UTC).date():
            raise ValueError("since can't be in the future")
        return value


# A domain ("firm.de", "@firm.de") or an address ("a@firm.de"). Letters, digits and
# a few separators only — no ":" or spaces, so "from:x@y.de", "in:anywhere" or
# "a OR b" can never be smuggled in as an operator.
_DOMAIN = r"([A-Za-z0-9-]+\.)+[A-Za-z]{2,}"
_SENDER_RE = re.compile(rf"^(@?{_DOMAIN}|[A-Za-z0-9._%+-]+@{_DOMAIN})$")


class GmailFilters(BaseModel):
    allowlist: list[str]
    label_filter: str = ""
    # Also match mail the user sent to the allowlisted senders. Their own
    # addresses are read from the connected account (see GmailView.own_addresses).
    include_sent: bool = False

    @model_validator(mode="after")
    def _clean_and_require_a_filter(self) -> GmailFilters:
        # Mail is only ever pulled for a bounded slice of the mailbox, so a
        # filter is mandatory: senders, a label, or both.
        self.allowlist = [e.strip() for e in self.allowlist if e.strip()]
        self.label_filter = self.label_filter.strip()
        for entry in self.allowlist:
            if not _SENDER_RE.match(entry):
                raise ValueError(
                    f"'{entry}' isn't an email address or domain "
                    "(e.g. lawyer@firm.de or firm.de)"
                )
        if any(c in self.label_filter for c in LABEL_FORBIDDEN):
            raise ValueError("The label can't contain quotes or line breaks")
        if not self.allowlist and not self.label_filter:
            raise ValueError("Set a sender allowlist or a label — or both")
        return self


class GmailFilterPreview(BaseModel):
    estimate: int


# --- Identity & context (global) ---------------------------------------------


class IdentityView(BaseModel):
    own_self: str
    own_parties: list[str]
    user_context: str


# --- AI & models (global) -----------------------------------------------------

Role = Literal["chat", "embed", "ocr"]


class AiHealth(BaseModel):
    ok: bool
    provider: str | None = None
    detail: str


class AiInstance(BaseModel):
    id: str
    label: str
    base_url: str
    has_api_key: bool
    is_external: bool
    summary_model: str
    embed_model: str
    embed_dim: int | None
    ocr_model: str
    # "Runs on": the host key when set; empty = the host of base_url.
    host_name: str


class AiInstanceInput(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    base_url: str = Field(min_length=1, max_length=500)
    # For a proxy serving several machines under one address, or one machine
    # with several names. Empty = the host name of the address.
    host_name: str = Field(default="", max_length=200)
    # None keeps the stored key; "" clears it.
    api_key: str | None = None


class AiRole(BaseModel):
    role: Role
    label: str
    hint: str
    active_id: str | None
    model: str
    embed_dim: int | None


class EmbedIndex(BaseModel):
    dim: int
    model: str
    index_dim: int | None
    mismatch: bool


class ReindexJob(BaseModel):
    status: Literal["running", "done", "failed"]
    total: int = 0
    reindexed: int = 0
    failed: int = 0
    started_at: str | None = None
    ended_at: str | None = None
    embed_dim: int | None = None
    error: str | None = None


class AiHost(BaseModel):
    """A model host in use and the request limit its roles share."""

    host: str
    roles: list[Literal["chat", "ocr", "embed", "verifier"]]
    limit: int


class AiSettingsView(BaseModel):
    instances: list[AiInstance]
    roles: list[AiRole]
    extraction_engine: Literal["chandra", "docling"]
    hold_packets: bool
    tesseract_available: bool
    hosts: list[AiHost]
    embed_index: EmbedIndex
    reindex_job: ReindexJob | None


class RoleHealthView(BaseModel):
    """Live health per role; a separate call because it talks to the endpoints."""

    chat: AiHealth
    embed: AiHealth
    ocr: AiHealth


class ModelsView(BaseModel):
    chat: list[str]
    embed: list[str]
    ocr: list[str]


class RoleUpdate(BaseModel):
    instance_id: str
    # Empty = switch the endpoint only; set = pick this model on it.
    model: str = ""


class RoleUpdateResult(BaseModel):
    role: AiRole
    health: AiHealth
    warning: str | None
    embed_index: EmbedIndex


class HostLimitUpdate(BaseModel):
    host: str = Field(min_length=1, max_length=200)
    limit: int = Field(ge=1, le=16)


class HostLimitResult(BaseModel):
    host: str
    limit: int
    applied_live: bool


class ExtractionEngineUpdate(BaseModel):
    engine: Literal["chandra", "docling"]


class HoldPacketsUpdate(BaseModel):
    enabled: bool


class DebugCaptureUpdate(BaseModel):
    enabled: bool


VerifierGroup = Literal[
    "document_fields", "summary", "relationships", "claims", "action_items", "brief"
]


class VerifierView(BaseModel):
    """The opt-in verifier: a second model that checks the local AI's output.
    The endpoint's API key is never part of it."""

    enabled: bool
    instance_id: str | None
    endpoint_label: str | None
    model: str
    groups: list[VerifierGroup]
    all_cases: bool
    case_ids: list[str]
    # The endpoint is on the public internet: document text leaves this machine.
    is_external: bool
    # Send the automatic checks as Anthropic message batches: half the price, an
    # answer within a day, and Anthropic keeps the results for 29 days.
    batch: bool
    # The chosen endpoint's provider is Anthropic (the only one with batches).
    batch_supported: bool
    # Documents and briefs waiting for an answer from a batch.
    batch_pending: int


class VerifierUpdate(BaseModel):
    enabled: bool
    instance_id: str | None = None
    model: str = Field("", max_length=200)
    groups: list[VerifierGroup] = Field(default_factory=list, max_length=6)
    all_cases: bool = False
    case_ids: list[str] = Field(default_factory=list, max_length=500)
    # None keeps the stored value.
    batch: bool | None = None


# --- Appearance --------------------------------------------------------------


class DashboardCards(BaseModel):
    action_items: bool = True
    costs: bool = True
    documents: bool = True


class AppearanceView(BaseModel):
    theme: Literal["system", "dark", "light"]
    dashboard_cards: DashboardCards
    timezone: str
    timezone_choices: list[str]


class ThemeUpdate(BaseModel):
    theme: Literal["system", "dark", "light"]


class TimezoneUpdate(BaseModel):
    tz: str


# --- Data --------------------------------------------------------------------


class DataView(BaseModel):
    doc_count: int
    case_count: int
    claim_count: int
    cost_count: int


class StorageGroup(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    bytes: int
    files: int


class StorageView(BaseModel):
    """What the workspace takes on disk. All sizes are bytes."""

    documents: StorageGroup
    mail: StorageGroup
    scans: StorageGroup
    other: StorageGroup
    total_bytes: int  # the files only, without the database
    total_files: int
    database_bytes: int
    free_bytes: int  # on the disk that holds DATA_DIR
    complete: bool  # False when a folder or file could not be read


class MaintenanceResult(BaseModel):
    message: str


class DebugLogRow(BaseModel):
    ts: str | None
    kind: str | None
    scope_id: str | None
    stage: str | None
    model: str | None
    provider: str | None
    duration_ms: int | None
    ttfb_ms: int | None
    status: str | None
    error: str | None
    doc_id: int | None
    batch_id: int | None
    case_id: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    reasoning_tokens: int | None
    watchdog: str | None
    path: str | None


class DebugLogFacets(BaseModel):
    kind: list[str]
    stage: list[str]
    model: list[str]


class DebugLogList(BaseModel):
    rows: list[DebugLogRow]
    facets: DebugLogFacets
    log_root: str
    ai_debug_capture: bool


class DebugLogView(BaseModel):
    path: str
    body: str
