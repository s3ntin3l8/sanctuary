import enum


class UserRole(enum.StrEnum):
    """Account role. Admins manage users, signup, and password resets."""

    ADMIN = "admin"
    USER = "user"


class CaseAccessLevel(enum.StrEnum):
    """Permission a CaseShare grants a non-owner user (Phase 3 sharing)."""

    VIEWER = "viewer"  # read-only
    EDITOR = "editor"  # may mutate case data


class CaseStatus(enum.StrEnum):
    INTAKE = "intake"
    DISCOVERY = "discovery"
    PRE_TRIAL = "pre_trial"
    TRIAL = "trial"
    POST_TRIAL = "post_trial"
    CLOSED = "closed"


class Jurisdiction(enum.StrEnum):
    """Case jurisdiction for cost system."""

    DE = "de"  # German (RVG/GKG)
    UK = "uk"  # UK
    US = "us"  # US
    OTHER = "other"


class OriginatorType(enum.StrEnum):
    """Maps to the border-l-4 originator stripes from GEMINI.md §4."""

    COURT = "court"  # Blue #0369A1 — Gavel icon
    OPPOSING = "opposing"  # Red  #B91C1C — Warning icon
    OWN = "own"  # Green #047857 — Shield icon
    THIRD_PARTY = "third_party"  # Amber #C2410C — Groups icon — Child Services,
    #     Verfahrensbeistand, Sachverständige, Jugendamt, etc.
    UNKNOWN = "unknown"  # Neutral — for unclassified docs


def parse_originator_type(value: str | None) -> OriginatorType | None:
    """Parse a raw string into an OriginatorType, returning None on invalid input."""
    if not value:
        return None
    normalized = value.lower().strip()
    try:
        return OriginatorType(normalized)
    except ValueError:
        return None


def parse_case_type(value: str | None) -> CaseType | None:
    """Parse a raw string into a CaseType, returning None on invalid input."""
    if not value:
        return None
    try:
        return CaseType(value.lower().strip())
    except ValueError:
        return None


class PipelineStage(enum.StrEnum):
    EXTRACT = "extract"
    METADATA = "metadata"
    BATCH_ANALYSIS = "batch_analysis"
    ENRICH = "enrich"
    RELATIONSHIPS = "relationships"
    CLAIMS = "claims"
    ENTITIES = "entities"
    EMBEDDINGS = "embeddings"


class StageStatus(enum.StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    RETRYING = "retrying"  # last attempt failed, next attempt scheduled (in-flight)
    COMPLETED = "completed"
    FAILED = "failed"
    DISMISSED = "dismissed"
    SKIPPED = "skipped"


class PipelineState(enum.StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    DISMISSED = "dismissed"
    PARTIAL = "partial"


class CostCategory(enum.StrEnum):
    """German legal cost categories (Kostenkategorien)."""

    GERICHTSKOSTEN = "gerichtskosten"  # Court fees — GKG
    ANWALTSKOSTEN = "anwaltskosten"  # Own lawyer fees — RVG
    ANWALTSKOSTEN_GEGNER = (
        "anwaltskosten_gegner"  # Opposing counsel fees (§91 ZPO claim/liability)
    )
    SACHVERSTAENDIGER = "sachverstaendiger"  # Expert witnesses — JVEG
    VORSCHUSS = "vorschuss"  # Advance payments (Gerichtskostenvorschuss)
    VOLLSTRECKUNG = "vollstreckung"  # Enforcement costs
    AUSLAGEN = "auslagen"  # Out-of-pocket expenses (RVG Nr. 7000 ff.)
    SONSTIGES = "sonstiges"  # Other


class AdvanceFor(enum.StrEnum):
    """Which fee a ``CostCategory.VORSCHUSS`` row is a part payment of."""

    LAWYER = "lawyer"
    COURT = "court"


class CostStatus(enum.StrEnum):
    """Payment/reimbursement status of a cost position."""

    OFFEN = "offen"  # Due but unpaid (ausstehend)
    BEZAHLT = "bezahlt"  # Paid by us
    ERSTATTET = "erstattet"  # Reimbursed by opposing party (§91 ZPO)
    TEILWEISE = "teilweise"  # Partially paid / partially reimbursed
    STRITTIG = "strittig"  # Disputed


class CostSignalType(enum.StrEnum):
    """Cost-regime metadata events derived from documents (not costs themselves)."""

    STREITWERT = "streitwert"  # Value-in-dispute marker (Streitwertbeschluss)
    COST_RULING = "cost_ruling"  # §91 ZPO allocation rule (Kostenentscheidung)
    PKH_GRANT = "pkh_grant"  # Prozesskostenhilfe granted
    PKH_DENIED = "pkh_denied"  # Prozesskostenhilfe denied


class EntityType(enum.StrEnum):
    """Types of entities extracted from documents."""

    PERSON = "person"
    ORGANIZATION = "organization"
    DATE = "date"
    FINANCIAL = "financial"
    LEGAL_CATEGORY = "legal_category"
    COURT = "court"
    LAW_FIRM = "law_firm"
    CITATION = "citation"


class ProceedingCourtLevel(enum.StrEnum):
    """German court hierarchy level of a proceeding."""

    AG = "ag"  # Amtsgericht
    LG = "lg"  # Landgericht
    OLG = "olg"  # Oberlandesgericht
    BGH = "bgh"  # Bundesgerichtshof
    OTHER = "other"


class ProceedingStatus(enum.StrEnum):
    ACTIVE = "active"
    CLOSED = "closed"


class DocumentRole(enum.StrEnum):
    """Structural role of a document inside its delivery bundle."""

    COVER_LETTER = "cover_letter"
    ENCLOSURE = "enclosure"
    STANDALONE = "standalone"


class DocumentType(enum.StrEnum):
    """Legal document type, assigned at ingest."""

    RULING = "ruling"  # Beschluss, Urteil
    MOTION = "motion"  # Klage, Antrag
    STATEMENT = "statement"  # Klageerwiderung, Stellungnahme
    ANNEX = "annex"  # Anlage
    RELAY = "relay"  # Begleitschreiben (court cover letter)
    CORRESPONDENCE = "correspondence"
    REPORT = "report"  # Jugendamtsbericht, Gutachten
    INVOICE = "invoice"  # Kostenrechnung
    OTHER = "other"


class SignificanceTier(enum.StrEnum):
    """Document significance to case — drives graph visibility."""

    CRITICAL = "critical"  # Decision, ruling, deadline
    SIGNIFICANT = "significant"  # Substantive statement, motion
    INFORMATIONAL = "informational"  # Factual update, acknowledgment
    ADMINISTRATIVE = "administrative"  # Pure relay, receipt confirmation


class IngestBatchSourceType(enum.StrEnum):
    """Where a batch of documents came from."""

    EMAIL = "email"
    SCAN = "scan"
    MANUAL = "manual"


class IngestBatchStatus(enum.StrEnum):
    """Triage lifecycle of a batch. How far the pipeline got is per document
    (``Document.pipeline_state``), never stored here."""

    AWAITING_SLICING = "awaiting_slicing"
    OPEN = "open"  # in triage
    CONFIRMED = "confirmed"  # filed out of triage
    DISMISSED = "dismissed"


class RelationshipType(enum.StrEnum):
    """How one document relates to another."""

    REPLIES_TO = "replies_to"
    REFERENCES = "references"
    ATTACHES_AS_PROOF = "attaches_as_proof"  # cited as evidence, not independent
    SUPERSEDES = "supersedes"
    CITED_BY = "cited_by"  # reserved inverse of references; never AI-emitted — user-created only
    ENCLOSES = "encloses"  # cover-letter → enclosure within a single ingest batch
    COPY_OF = "copy_of"  # copy → original: same text, filed again (e.g. as an exhibit); never AI-emitted


class RelationshipConfidence(enum.StrEnum):
    """Provenance of a document relationship."""

    AI_DETECTED = "ai_detected"
    USER_CONFIRMED = "user_confirmed"
    USER_CREATED = "user_created"
    # Derived deterministically from RFC 5322 In-Reply-To/References headers —
    # a fact about the mail, not an AI suggestion, so it needs no review.
    EMAIL_HEADER = "email_header"


class ActionItemType(enum.StrEnum):
    """Type of action derived from a document."""

    DEADLINE = "deadline"  # Frist — must respond by a date
    COURT_DATE = "court_date"  # Verhandlungstermin, Anhörung
    RESPONSE_REQUIRED = "response_required"  # Stellungnahme erwartet
    FILING_REQUIRED = "filing_required"  # Schriftsatz einzureichen
    PAYMENT_DUE = (
        "payment_due"  # Zahlungsfrist — Gerichtskostenrechnung, Landesjustizkasse
    )


class ActionItemStatus(enum.StrEnum):
    OPEN = "open"
    COMPLETED = "completed"
    DISMISSED = "dismissed"


class BriefState(enum.StrEnum):
    """Job state of the case brief; the brief itself lives in Case.ai_brief."""

    IDLE = "idle"
    PROCESSING = "processing"
    FAILED = "failed"


class ClaimType(enum.StrEnum):
    FACTUAL = "factual"
    LEGAL = "legal"
    PROCEDURAL = "procedural"


class ClaimStatus(enum.StrEnum):
    ASSERTED = "asserted"
    CONTESTED = "contested"
    NEEDS_PROOF = "needs_proof"
    REFUTED = "refuted"
    ESTABLISHED = "established"


class ClaimEvidenceRole(enum.StrEnum):
    ASSERTS = "asserts"  # the document that originally made the claim
    SUPPORTS = "supports"
    CONTESTS = "contests"
    REFUTES = "refutes"
    CITES_AS_PROOF = "cites_as_proof"
    # The document retells a claim another document makes ("Sie behauptet ...":
    # the user's note to their lawyer about an attached filing) without being
    # its source.
    REPORTS = "reports"


# One document holds one link to a claim. When two roles compete for the same
# (claim, document) pair, the stronger one stands: ASSERTS (the originating
# document) over everything, then adversarial roles over agreement, so a
# contest is never lost to a supports.
EVIDENCE_ROLE_STRENGTH: dict[ClaimEvidenceRole, int] = {
    ClaimEvidenceRole.ASSERTS: 5,
    ClaimEvidenceRole.REFUTES: 4,
    ClaimEvidenceRole.CONTESTS: 3,
    ClaimEvidenceRole.SUPPORTS: 2,
    ClaimEvidenceRole.CITES_AS_PROOF: 1,
    ClaimEvidenceRole.REPORTS: 0,
}


def stronger_role(a: ClaimEvidenceRole, b: ClaimEvidenceRole) -> ClaimEvidenceRole:
    """The role that wins when ``a`` and ``b`` compete for one (claim, document)."""
    return a if EVIDENCE_ROLE_STRENGTH[a] >= EVIDENCE_ROLE_STRENGTH[b] else b


class ProposalStatus(enum.StrEnum):
    """Lifecycle of an AI-generated proposal awaiting user review."""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    DISMISSED = "dismissed"


class ProposalConfidence(enum.StrEnum):
    """How sure the AI is. Drives auto-vs-pending behavior in some flows."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class UserReactionType(enum.StrEnum):
    """Strategic reaction captured at triage time — recalled later by AI."""

    LIES = "lies"  # 🚩
    TRUE = "true"  # ✅
    NEEDS_PROOF = "needs_proof"  # 🔍
    PRECEDENT = "precedent"  # ⚖️


class DocumentStatus(enum.StrEnum):
    ACTIVE = "active"
    DISMISSED = "dismissed"


class CaseType(enum.StrEnum):
    """Legal domain of the case — drives cost-allocation defaults."""

    CIVIL = "civil"
    FAMILY = "family"
    ADMINISTRATIVE = "administrative"
    CRIMINAL = "criminal"


class ApiTokenAccess(enum.StrEnum):
    """What an agent API token may do with the cases in its scope."""

    READ = "read"
    READ_WRITE = "read_write"


class ApiTokenKind(enum.StrEnum):
    """How an API token was issued: pasted from Settings, or granted via OAuth."""

    STATIC = "static"
    OAUTH = "oauth"


class AuditEventType(enum.StrEnum):
    CASE_DELETED = "case_deleted"
    DOCUMENT_DELETED = "document_deleted"
    AI_INSTANCE_CREATED = "ai_instance_created"
    AI_INSTANCE_UPDATED = "ai_instance_updated"
    AI_INSTANCE_DELETED = "ai_instance_deleted"
    AI_ACTIVE_CHANGED = "ai_active_changed"
    AI_VERIFIER_CHANGED = "ai_verifier_changed"
    AI_USER_CONTEXT_CHANGED = "ai_user_context_changed"
    SETTINGS_THEME_CHANGED = "settings_theme_changed"
    SETTINGS_DASHBOARD_CARDS_CHANGED = "settings_dashboard_cards_changed"
    SETTINGS_TIMEZONE_CHANGED = "settings_timezone_changed"
    SETTINGS_PARTIES_CHANGED = "settings_parties_changed"
    SETTINGS_INGESTION_CHANGED = "settings_ingestion_changed"
    SETTINGS_WORKERS_CHANGED = "settings_workers_changed"
    MAINTENANCE_RESET_AI_ENRICHMENT = "maintenance_reset_ai_enrichment"
    MAINTENANCE_CLEAR_ALL_DATA = "maintenance_clear_all_data"
    MAINTENANCE_REBUILD_INDEX = "maintenance_rebuild_index"
    MAINTENANCE_REINDEX_DOCUMENTS = "maintenance_reindex_documents"
    AI_DEBUG_CAPTURE_TOGGLED = "ai_debug_capture_toggled"
    CASE_PURGED = "case_purged"
    CASE_MERGED = "case_merged"
    CASE_RENAMED = "case_renamed"
    PROCEEDING_MERGED = "proceeding_merged"
    DATA_EXPORTED = "data_exported"
    API_TOKEN_CREATED = "api_token_created"
    API_TOKEN_REVOKED = "api_token_revoked"
    MCP_WRITE = "mcp_write"
    MCP_SWITCH_CHANGED = "mcp_switch_changed"
    MCP_UPLOAD = "mcp_upload"


class ReviewerKind(enum.StrEnum):
    """Who wrote a second-opinion finding: an MCP agent or the cloud verifier."""

    AGENT = "agent"
    VERIFIER = "verifier"


class ReviewTargetKind(enum.StrEnum):
    """Which AI output a second-opinion finding is about."""

    DOCUMENT_FIELD = "document_field"
    SUMMARY = "summary"
    CASE_ASSIGNMENT = "case_assignment"
    RELATIONSHIP = "relationship"
    CLAIM = "claim"
    CLAIM_EVIDENCE_PROPOSAL = "claim_evidence_proposal"
    CLAIM_MERGE_PROPOSAL = "claim_merge_proposal"
    ACTION_ITEM = "action_item"
    COST_SIGNAL = "cost_signal"
    ENTITY = "entity"
    OCR_TEXT = "ocr_text"
    CASE_BRIEF = "case_brief"
    LEGAL_COST = "legal_cost"


class ReviewVerdict(enum.StrEnum):
    AGREE = "agree"
    DISAGREE = "disagree"
    UNCERTAIN = "uncertain"


class ReviewFindingStatus(enum.StrEnum):
    """``noted`` = an agreement (nothing to resolve); ``stale`` = the AI output
    it reviewed has changed since."""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    DISMISSED = "dismissed"
    STALE = "stale"
    NOTED = "noted"
