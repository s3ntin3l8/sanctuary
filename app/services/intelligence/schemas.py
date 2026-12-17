"""Pydantic schemas for grammar-constrained AI output, one per intelligence stage.

These models drive two things:
- the JSON schema we send to the LLM via `response_format` / `format` (server
  enforces the shape grammar-side)
- runtime validation of the parsed response inside `call_json_ai`

Every field name here must match the keys the prompt asks the model to emit.
Enum values must match the prompt's allowed-values lists — the JSON schema
emitted to the model uses these as its `enum` constraint.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import (
    CaseStatus,
    CaseType,
    ClaimEvidenceRole,
    ClaimType,
    DocumentType,
    OriginatorType,
    ProceedingCourtLevel,
    SignificanceTier,
)

_ConfidenceLevel = Literal["high", "medium", "low"]
_ActionType = Literal[
    "deadline",
    "court_date",
    "response_required",
    "filing_required",
    "payment_due",
]
_Addressee = Literal["user", "opposing", "third_party", "court"]
_RelationshipType = Literal[
    "replies_to", "references", "supersedes", "attaches_as_proof"
]
_EntityType = Literal[
    "person",
    "organization",
    "court",
    "law_firm",
    "citation",
    "financial",
    "legal_category",
]
_CostDeltaKind = Literal[
    "streitwert",
    "cost_ruling",
    "invoice_lawyer",
    "invoice_court",
    "vorschuss_lawyer",
    "vorschuss_court",
    "pkh_grant",
    "pkh_denied",
]
_CostDirection = Literal["incoming", "outgoing", "ruling", "none"]
_CostPayer = Literal["user", "opposing", "other"]


class CutJudgment(BaseModel):
    """SLICING_CUT_SYSTEM output."""

    model_config = ConfigDict(extra="ignore")

    is_new_document: bool
    kind: Literal["letter", "attachment"]
    notes: str = Field(description="One sentence reason.")


class _OutlinePart(BaseModel):
    model_config = ConfigDict(extra="ignore")

    part: int = Field(description="The part's number as given.")
    kind: Literal["letter", "forwarded", "attachment"]
    notes: str = Field(description="Few words: why.")


class SliceOutline(BaseModel):
    """SLICING_OUTLINE_SYSTEM output."""

    model_config = ConfigDict(extra="ignore")

    parts: list[_OutlinePart]


class _Entity(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: _EntityType = Field(description="The entity category (lowercase).")
    name: str = Field(description="Canonical full official name.")
    context_quote: str | None = Field(
        None, description="10–30 words of surrounding text from the document."
    )


class EntityList(BaseModel):
    """ENTITY_EXTRACTOR_SYSTEM output."""

    model_config = ConfigDict(extra="ignore")

    entities: list[_Entity] = Field(default_factory=list)


class _NewClaim(BaseModel):
    model_config = ConfigDict(extra="ignore", use_enum_values=True)

    claim_text: str
    claim_type: ClaimType
    excerpt: str | None = None
    # Whose statement it is: the document's writer, or one the document reports.
    asserted_by: Literal["author", "user", "opposing", "third_party"] = "author"


class _EvidenceLink(BaseModel):
    model_config = ConfigDict(extra="ignore", use_enum_values=True)

    claim_id: int
    role: ClaimEvidenceRole
    excerpt: str | None = None


class ClaimExtraction(BaseModel):
    """CLAIM_EXTRACTOR_SYSTEM output."""

    model_config = ConfigDict(extra="ignore")

    new_claims: list[_NewClaim] = Field(default_factory=list)
    evidence_links: list[_EvidenceLink] = Field(default_factory=list)


class ClaimDedupJudgement(BaseModel):
    """CLAIM_DEDUP_JUDGE_SYSTEM output (single-pair, used by propose_merges_for_new_claim)."""

    model_config = ConfigDict(extra="ignore")

    action: Literal["merge", "new"]
    confidence: _ConfidenceLevel
    rationale: str = ""


class ClaimPairJudgement(BaseModel):
    """One merge verdict inside a CLAIM_DEDUP_BATCH_SYSTEM response."""

    model_config = ConfigDict(extra="ignore")

    new_claim_id: int
    existing_claim_id: int
    confidence: _ConfidenceLevel
    rationale: str = ""


class ClaimDedupBatchResult(BaseModel):
    """CLAIM_DEDUP_BATCH_SYSTEM output: only merge verdicts, empty list if none."""

    model_config = ConfigDict(extra="ignore")

    merges: list[ClaimPairJudgement] = Field(default_factory=list)


class _KeyPassage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str
    rationale: str | None = None


class _CostDelta(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: _CostDeltaKind
    amount: float | None = None
    direction: _CostDirection = "none"
    description: str | None = None
    allocation: dict | None = None
    vat_included: bool | None = None
    offsets_signal_id: int | None = None
    due_date: str | None = None
    payer: _CostPayer | None = None

    @field_validator("payer", mode="before")
    @classmethod
    def _known_payer(cls, value: object) -> str | None:
        """An unreadable payer is "unknown", never a rejected enrichment."""
        value = value.strip().lower() if isinstance(value, str) else None
        return value if value in ("user", "opposing", "other") else None


class _ManagementSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    legal_significance: str | None = None
    required_action: str | None = None
    financial_impact: str | None = None


class SummaryReduction(_ManagementSummary):
    """ENRICH_SUMMARY_REDUCE_SYSTEM output: the summary of a document read in parts."""


class _ActionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str
    action_type: _ActionType
    due_date: str | None = None
    description: str | None = None
    confidence: _ConfidenceLevel | None = None
    supersedes_date: str | None = None
    # Whom the action targets. Null when the AI can't tell. Items where
    # addressee != "user" are tracked but hidden from the default action list;
    # see app/services/intelligence/action_items.py and the UI filter.
    addressee: _Addressee | None = None


class DocumentEnrichment(BaseModel):
    """DOCUMENT_ENRICHER_SYSTEM output."""

    model_config = ConfigDict(extra="ignore", use_enum_values=True)

    title: str | None = None
    issued_date: str | None = None
    significance_tier: SignificanceTier | None = None
    document_type: DocumentType | None = None
    key_passages: list[_KeyPassage] = Field(default_factory=list)
    cost_delta: _CostDelta | None = None
    management_summary: _ManagementSummary = Field(default_factory=_ManagementSummary)
    action_items: list[_ActionItem] = Field(default_factory=list)
    court_relay: bool = Field(
        False,
        description=(
            "True when this document has a court as letterhead sender but its "
            "substantive content (Schriftsatz, motion, statement) was authored by "
            "a party, not the court itself."
        ),
    )


class _Enclosure(BaseModel):
    model_config = ConfigDict(extra="ignore", use_enum_values=True)

    description: str
    attributed_originator: str | None = None
    originator_type: OriginatorType
    enclosed_doc_id: int | None = None
    matched_filename: str | None = None


class _Bundle(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cover_letter_doc_id: int | None = None
    enclosed: list[_Enclosure] = Field(default_factory=list)


class BatchAnalysis(BaseModel):
    """BATCH_ANALYZER_SYSTEM output."""

    model_config = ConfigDict(extra="ignore")

    bundles: list[_Bundle] = Field(default_factory=list)


class _Relationship(BaseModel):
    model_config = ConfigDict(extra="ignore")

    to_document_id: int
    relationship_type: _RelationshipType
    confidence: _ConfidenceLevel | None = None
    notes: str | None = None
    # Optional here so one missing quote does not fail the whole answer; the
    # detector requires it for ``references`` and ``attaches_as_proof``.
    quote: str | None = None


class RelationshipDetection(BaseModel):
    """RELATIONSHIP_DETECTOR_SYSTEM output."""

    model_config = ConfigDict(extra="ignore")

    relationships: list[_Relationship] = Field(default_factory=list)


class CaseBrief(BaseModel):
    """CASE_BRIEF_SYSTEM output."""

    model_config = ConfigDict(extra="ignore", use_enum_values=True)

    posture: str
    pressure_points: list[str] = Field(default_factory=list)
    next_move: str
    detected_status: CaseStatus = Field(
        description="The procedural stage the case is currently in, derived from documents, action items, and proceedings."
    )
    status_rationale: str = Field(
        description="One short sentence naming the concrete signal that pinned the status (e.g. 'Ruling issued 2026-03-12; appeal window open')."
    )


class _Phase1Confidence(BaseModel):
    model_config = ConfigDict(extra="ignore")

    az_court: _ConfidenceLevel | None = None
    internal_id: _ConfidenceLevel | None = None
    case_title: _ConfidenceLevel | None = None
    sender: _ConfidenceLevel | None = None
    issued_date: _ConfidenceLevel | None = None
    originator_type: _ConfidenceLevel | None = None


class Phase1Metadata(BaseModel):
    """PHASE1_METADATA_SYSTEM output."""

    model_config = ConfigDict(extra="ignore", use_enum_values=True)

    az_court: str | None = Field(
        None,
        description="The official court Aktenzeichen / docket number (e.g. 12 F 100/24).",
    )
    internal_id: str | None = Field(
        None, description="The lawyer's internal reference number (e.g. 1234/25)."
    )
    case_title: str | None = Field(
        None,
        description="Short title: '[Party1] ./. [Party2] - [Matter]'. Surnames only.",
    )
    sender: str | None = Field(
        None, description="The organization or person who authored/sent the document."
    )
    issued_date: str | None = Field(
        None, description="The date shown on the document (ISO format: YYYY-MM-DD)."
    )
    originator_type: OriginatorType | None = Field(
        None, description="Categorize the document's author/source."
    )
    confidence: _Phase1Confidence = Field(default_factory=_Phase1Confidence)
    contradictions: list[str] = Field(
        default_factory=list,
        description="List of factual/procedural contradictions with case knowledge.",
    )
    is_court_document: bool = Field(
        False,
        description="True ONLY for documents issued by a court (not lawyer letters).",
    )
    court_level: ProceedingCourtLevel | None = Field(
        None, description="One of: ag, lg, olg, bgh, other."
    )
    court_name: str | None = Field(
        None, description="Actual court name (e.g. 'Amtsgericht Ingolstadt')."
    )
    subject_matter: str | None = None
    appeal_deadline_days: int | None = Field(
        None, description="Formal appeal deadline days if this is a ruling."
    )
    case_type: CaseType | None = Field(
        None,
        description="Legal domain of the case: civil, family, administrative, or criminal. Null when not determinable from document content alone.",
    )


class HomeBriefingOut(BaseModel):
    """HOME_BRIEFING_SYSTEM output."""

    model_config = ConfigDict(extra="ignore")

    summary: str
    priorities: list[str] = Field(default_factory=list)
