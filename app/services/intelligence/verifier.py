"""Opt-in verifier: a second model checks the local AI's output.

The admin picks an endpoint and model for the verifier (Settings → AI →
Verifier), the groups of output it checks and the cases it may see. Every
call here first goes through ``ai_config.verifier_for_case``: when the switch
is off, nothing is chosen or the case is out of scope, no request is made.

The call path is separate from ``call_json_ai`` on purpose: the verifier has
its own ``AIProvider`` (the ``chat_provider`` singleton is never touched), its
own options (not the Qwen-tuned stage options). It takes ``model_gate`` on its
own host (``_gate_for``): the ``verifier`` family, which excludes OCR and the
chat model there, or ``qwen`` when it runs the chat model's own model; an
external endpoint takes no gate. Each call is written to the
runs index with ``external`` set when the endpoint is public, and its prompt is
dumped only while ``ai.ai_debug_capture`` is on (encrypted, like every dump).

The model's answer lists the numbers of the items it found correct (``agreed``)
and gives a finding only for the ones it disputes (``findings``, by number).
Only items that were actually offered are recorded (an unknown number is
dropped), each through ``ai_review_service.record_finding`` as
``reviewer_kind=verifier``; an agreed item is recorded as ``agree`` with a
constant rationale, and a finding the service refuses (a bad proposed value) is
skipped, not fatal.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config import AI_READ_TIMEOUT, DATA_DIR
from app.core.async_utils import run_async
from app.core.safe_error import describe_exception, sanitize_error_text
from app.models.database import (
    ActionItem,
    AiReviewFinding,
    Case,
    Claim,
    ClaimEvidence,
    CostSignal,
    Document,
    DocumentRelationship,
)
from app.models.enums import (
    ActionItemStatus,
    CaseStatus,
    ClaimEvidenceRole,
    ClaimStatus,
    CostSignalType,
    DocumentType,
    OriginatorType,
    RelationshipConfidence,
    RelationshipType,
    ReviewerKind,
    ReviewTargetKind,
    ReviewVerdict,
    SignificanceTier,
)
from app.services import ai_review_service, family_context
from app.services.ai_config import (
    DOCUMENT_VERIFIER_GROUPS,
    VerifierConfig,
    config_host_key,
    verifier_for_case,
)
from app.services.ai_provider import AIProvider, ProviderType, is_external_endpoint
from app.services.ai_run_index import record_run
from app.services.ai_summary import content_windows
from app.services.cost_service import has_single_winner
from app.services.document_review_service import FIELD_SOURCE_MARKS
from app.services.intelligence import prompts
from app.services.intelligence._ai_call import (
    _CUT_OFF_STOP_REASONS,
    _release_read_transaction,
    _scope_file,
    _write_block,
)
from app.services.intelligence._json import parse_json_response
from app.services.intelligence._party_context import format_party_context
from app.services.model_gate import model_gate
from app.services.request_slots import request_slot
from app.services.timezone_service import get_user_tz, local_date_str

logger = logging.getLogger(__name__)

# The verifier's own options: a hosted model needs no sampler tuning, only an
# output cap. Anthropic ignores temperature (Claude 5 rejects it, so it is
# never sent there); OpenAI-compatible endpoints get a deterministic one.
VERIFIER_OPTIONS: dict[str, Any] = {
    "max_tokens": 8192,
    "temperature": 0.0,
    "_include_user_context": False,
}
# On Anthropic only the tokens used are billed and the model's thinking counts
# towards the cap, so a long document gets room. A local server may refuse or
# reserve a larger cap, so the others keep VERIFIER_OPTIONS' value.
VERIFIER_ANTHROPIC_MAX_TOKENS = 32000
# Document text sent per call: the first windows (cut at page boundaries) up
# to this many characters. The rest of a very long document is not sent.
VERIFIER_MAX_CHARS = 120_000
# Case documents listed for the brief check (newest last), and the characters
# of each one's legal summary.
VERIFIER_BRIEF_MAX_DOCS = 120
_BRIEF_SUMMARY_CHARS = 400

_GROUP_PROMPTS = {
    "document_fields": prompts.VERIFIER_DOCUMENT_FIELDS,
    "summary": prompts.VERIFIER_SUMMARY,
    "relationships": prompts.VERIFIER_RELATIONSHIPS,
    "claims": prompts.VERIFIER_CLAIMS,
    "action_items": prompts.VERIFIER_ACTION_ITEMS,
    "brief": prompts.VERIFIER_BRIEF,
}

_DOCUMENT_FIELD_ENUMS: dict[str, list[str]] = {
    "significance_tier": [e.value for e in SignificanceTier],
    "document_type": [e.value for e in DocumentType],
    "originator_type": [e.value for e in OriginatorType],
}
# Kinds whose disagreement takes no replacement (confirming rejects/dismisses).
_NO_VALUE_KINDS = (ReviewTargetKind.RELATIONSHIP,)


class VerifierItem(BaseModel):
    """A finding on one offered item, by its number: only disputes get one."""

    n: int
    verdict: Literal["disagree", "uncertain"]
    proposed_value: str | None = None
    rationale: str
    cited_excerpt: str | None = None


class VerifierFindings(BaseModel):
    agreed: list[int] = []
    findings: list[VerifierItem] = []


Key = tuple[str, int | None, str | None]

# The rationale stored for an item the verifier listed as correct (the service
# requires a text).
NO_OBJECTION = "No objection."


@dataclass
class _Checked:
    """One offered item with the verifier's verdict, looked up by number."""

    kind: str
    target_id: int | None
    field: str | None
    verdict: Literal["agree", "disagree", "uncertain"]
    proposed_value: str | None = None
    rationale: str = NO_OBJECTION
    cited_excerpt: str | None = None


@dataclass
class _Offer:
    """What one call shows the verifier: the items, each with a number ``n``
    (1, 2, 3, ... within the call) the answer refers to, and where each number
    resolves to."""

    items: list[dict[str, Any]] = field(default_factory=list)
    keys: dict[int, Key] = field(default_factory=dict)

    def add(
        self,
        kind: ReviewTargetKind,
        target_id: int | None,
        fld: str | None,
        value: Any,
        **extra: Any,
    ) -> None:
        n = len(self.items) + 1
        self.keys[n] = (kind.value, target_id, fld)
        self.items.append(
            {
                "n": n,
                "target_kind": kind.value,
                "target_id": target_id,
                "field": fld,
                "value": value,
                **extra,
            }
        )


@dataclass
class VerifyResult:
    """What a run did: ``called`` is False when the gate refused (no request)."""

    called: bool
    recorded: int = 0
    dropped: int = 0
    failed: bool = False  # a request was made but gave no usable answer
    unchanged: bool = False  # the same request was already answered: none sent


# --- Collecting the local model's output --------------------------------------


def _not_ai(doc: Document, fld: str) -> bool:
    """A field whose value a mark says was not the AI's: set by the user, read
    from the mail headers or a court manifest, or inherited from its family.

    Only those setter marks count: a high/medium/low grade is the reader's own
    confidence (the AI's, or a rule-based extractor's) and is checked.
    """
    return (doc.extraction_confidence or {}).get(fld) in FIELD_SOURCE_MARKS


def _offer_document_fields(db: Session, doc: Document, offer: _Offer) -> None:
    for fld in ai_review_service.DOCUMENT_FIELDS:
        if _not_ai(doc, fld):
            continue
        value = ai_review_service.current_value(
            db,
            ai_review_service.resolve_target(
                db, ReviewTargetKind.DOCUMENT_FIELD, document_id=doc.id, field=fld
            ),
        )
        extra = (
            {"allowed": _DOCUMENT_FIELD_ENUMS[fld]}
            if fld in _DOCUMENT_FIELD_ENUMS
            else {}
        )
        offer.add(ReviewTargetKind.DOCUMENT_FIELD, None, fld, value, **extra)


def _offer_summary(doc: Document, offer: _Offer) -> None:
    if doc.ai_summary_approved_at is not None:
        return  # approved by the user
    summary = ai_review_service.summary_value(doc.ai_summary)
    if not summary:
        return
    for key in ai_review_service.SUMMARY_KEYS:
        # ENRICH writes a court relay one line and leaves the rest null.
        if summary.get(key) is None and family_context.is_relay(doc):
            continue
        offer.add(ReviewTargetKind.SUMMARY, None, key, summary.get(key))


def _offer_relationships(db: Session, doc: Document, offer: _Offer) -> None:
    rows = (
        db.query(DocumentRelationship, Document)
        .join(Document, Document.id == DocumentRelationship.to_document_id)
        .filter(
            DocumentRelationship.from_document_id == doc.id,
            DocumentRelationship.confidence == RelationshipConfidence.AI_DETECTED,
            # Read off the email bundle's layout, which the text cannot confirm.
            DocumentRelationship.relationship_type != RelationshipType.ENCLOSES,
            # Only the case in scope: an edge into another case would send that
            # document's title and sender out with it.
            Document.case_id == doc.case_id,
        )
        .order_by(DocumentRelationship.id)
        .all()
    )
    for rel, other in rows:
        offer.add(
            ReviewTargetKind.RELATIONSHIP,
            rel.id,
            None,
            {
                "type": rel.relationship_type.value,
                "to_document": prompts.sanitize_oneline(other.title),
                "to_document_date": (
                    local_date_str(other.issued_date) if other.issued_date else None
                ),
                "to_document_sender": prompts.sanitize_oneline(other.sender),
            },
        )


def _offer_claims(db: Session, doc: Document, offer: _Offer) -> None:
    claims = (
        db.query(Claim)
        .join(ClaimEvidence, ClaimEvidence.claim_id == Claim.id)
        .filter(
            ClaimEvidence.document_id == doc.id,
            ClaimEvidence.role == ClaimEvidenceRole.ASSERTS,
            Claim.dismissed_at.is_(None),
            Claim.agent_token_id.is_(None),
        )
        .order_by(Claim.id)
        .all()
    )
    statuses = [e.value for e in ClaimStatus]
    for claim in claims:
        offer.add(ReviewTargetKind.CLAIM, claim.id, "text", claim.claim_text)
        offer.add(
            ReviewTargetKind.CLAIM,
            claim.id,
            "status",
            claim.status.value,
            allowed=statuses,
        )


def _offer_action_items(db: Session, doc: Document, offer: _Offer) -> None:
    items = (
        db.query(ActionItem)
        .filter(
            ActionItem.source_document_id == doc.id,
            ActionItem.agent_token_id.is_(None),
            ActionItem.superseded.is_(False),
        )
        .order_by(ActionItem.id)
        .all()
    )
    statuses = [e.value for e in ActionItemStatus]
    for item in items:
        offer.add(
            ReviewTargetKind.ACTION_ITEM,
            item.id,
            "due_date",
            local_date_str(item.due_date),
        )
        offer.add(ReviewTargetKind.ACTION_ITEM, item.id, "title", item.title)
        offer.add(
            ReviewTargetKind.ACTION_ITEM,
            item.id,
            "status",
            item.status.value,
            allowed=statuses,
        )
    for signal in (
        db.query(CostSignal)
        .filter(
            CostSignal.source_document_id == doc.id,
            # Only a ruling on who bears the costs has a winner and a loser.
            CostSignal.signal_type == CostSignalType.COST_RULING,
        )
        .order_by(CostSignal.id)
        .all()
    ):
        # A split between the sides has no winner or loser to check.
        if not has_single_winner(signal.allocation):
            continue
        offer.add(
            ReviewTargetKind.COST_SIGNAL,
            signal.id,
            "client_role",
            (signal.allocation or {}).get("client_role") or "unset",
            allowed=list(ai_review_service.CLIENT_ROLES),
        )


_DOCUMENT_COLLECTORS = {
    "document_fields": lambda db, doc, offer: _offer_document_fields(db, doc, offer),
    "summary": lambda db, doc, offer: _offer_summary(doc, offer),
    "relationships": _offer_relationships,
    "claims": _offer_claims,
    "action_items": _offer_action_items,
}


def _document_text(doc: Document) -> str:
    """The document's first windows, up to ``VERIFIER_MAX_CHARS``."""
    windows = content_windows(doc)
    parts: list[str] = []
    size = 0
    for w in windows:
        if parts and size + len(w.text) > VERIFIER_MAX_CHARS:
            break
        parts.append(w.text[:VERIFIER_MAX_CHARS])
        size += len(parts[-1])
    text = "".join(parts)
    if len(parts) < len(windows):
        text += "\n\n[The rest of the document is not included.]"
    return text


# --- Findings on what is no longer offered --------------------------------------


def _disputes_null_bullet(finding: AiReviewFinding) -> bool:
    """A summary finding covers the whole summary: whether it objects to a null
    bullet shows in what it proposes, or in the bullet labels ``_record_all``
    puts into the rationale."""
    before = finding.ai_value or {}
    proposed = finding.proposed_value or {}
    return any(
        before.get(key) is None
        and (
            proposed.get(key) is not None
            or f"{key.replace('_', ' ')}: " in finding.rationale
        )
        for key in ai_review_service.SUMMARY_KEYS
    )


def _close_unofferable(db: Session, doc: Document) -> None:
    """Close pending verifier findings on items it is no longer shown."""

    def unofferable(finding: AiReviewFinding) -> bool:
        if finding.target_kind == ReviewTargetKind.SUMMARY:
            return family_context.is_relay(doc) and _disputes_null_bullet(finding)
        if finding.target_kind == ReviewTargetKind.RELATIONSHIP:
            rel = db.get(DocumentRelationship, finding.target_id)
            return (
                rel is not None and rel.relationship_type == RelationshipType.ENCLOSES
            )
        if finding.target_kind == ReviewTargetKind.COST_SIGNAL:
            signal = db.get(CostSignal, finding.target_id)
            return signal is not None and not has_single_winner(signal.allocation)
        return False

    if ai_review_service.close_verifier_findings(db, doc, unofferable):
        db.commit()


# --- The call -------------------------------------------------------------------


def _system_prompt(groups: tuple[str, ...]) -> str:
    return "\n\n".join(
        [prompts.VERIFIER_BASE_SYSTEM, *(_GROUP_PROMPTS[g] for g in groups)]
    )


def _stream(
    provider: AIProvider, ptype: ProviderType, params: dict
) -> tuple[str, dict, str | None, str | None]:
    """POST the request and collect the streamed answer, token usage, stop
    reason and refusal category."""
    response_text = ""
    usage: dict = {}
    stop_reason: str | None = None
    refusal_category: str | None = None
    with httpx.Client(
        timeout=httpx.Timeout(connect=10.0, read=AI_READ_TIMEOUT, write=30.0, pool=10.0)
    ) as client:
        with client.stream(
            "POST", params["url"], json=params["json"], headers=params["headers"]
        ) as response:
            if not response.is_success:
                response.read()
                raise httpx.HTTPStatusError(
                    f"HTTP {response.status_code}",
                    request=response.request,
                    response=response,
                )
            for line in response.iter_lines():
                chunk = provider.parse_stream_line(line, ptype)
                if not chunk:
                    continue
                if chunk.get("usage"):
                    usage = {**usage, **chunk["usage"]}
                if chunk.get("stop_reason"):
                    stop_reason = str(chunk["stop_reason"])[:40]
                if chunk.get("refusal_category"):
                    refusal_category = str(chunk["refusal_category"])
                if chunk.get("done"):
                    break
                response_text += chunk.get("response") or ""
    return response_text, usage, stop_reason, refusal_category


def _gate_for(db: Session, cfg: VerifierConfig) -> tuple[str, str] | None:
    """``(family, host)`` the verifier's request takes on the gate, or None.

    None for an external endpoint (a public service shares no GPU with ours).
    Otherwise the ``verifier`` family, which on one host excludes ``chandra``
    and ``qwen``; but when the verifier runs the chat model's own model on the
    chat host nothing needs swapping, so it takes ``qwen`` and runs next to the
    chat calls (still excluding OCR).
    """
    from app.services.ai_config import get_chat_config

    if is_external_endpoint(cfg.base_url):
        return None
    host = config_host_key(cfg)
    chat = get_chat_config(db)
    if (
        config_host_key(chat) == host
        and chat.summary_model.strip() == cfg.model.strip()
    ):
        return "qwen", host
    return "verifier", host


def request_params(
    provider: AIProvider,
    cfg: VerifierConfig,
    ptype: ProviderType,
    system_prompt: str,
    user_prompt: str,
    stream: bool,
):
    """The verifier's request for ``provider`` (a coroutine: ``run_async`` it).
    One place for the options, so an immediate request and a batch entry ask
    the same."""
    return provider.get_generate_params(
        model=cfg.model,
        prompt=user_prompt,
        system_prompt=system_prompt,
        stream=stream,
        options={
            **VERIFIER_OPTIONS,
            "_cache_system": True,
            **(
                {"max_tokens": VERIFIER_ANTHROPIC_MAX_TOKENS}
                if ptype == ProviderType.ANTHROPIC
                else {}
            ),
            "_response_schema": VerifierFindings.model_json_schema(),
            "_schema_name": "VerifierFindings",
        },
    )


def check_answer(
    text: str, stop_reason: str | None, refusal_category: str | None, label: str
) -> tuple[VerifierFindings | None, str | None]:
    """``(answer, error)`` of one finished request: a refusal, a stop at the
    output limit (never parsed, so a cut-off list is not repaired into a
    shorter one) and an answer that does not parse or validate each give an
    error text that never quotes the answer."""
    if stop_reason == "refusal":
        return None, f"refused ({refusal_category or 'unknown'})"
    if stop_reason in _CUT_OFF_STOP_REASONS:
        return None, "cut off at the output limit"
    try:
        return VerifierFindings.model_validate(parse_json_response(text)), None
    except (ValueError, ValidationError) as exc:
        logger.warning(
            "Verifier call %s returned an unusable answer: %s",
            label,
            describe_exception(exc),
        )
        return None, "unusable answer"


def _call(
    db: Session,
    cfg: VerifierConfig,
    *,
    system_prompt: str,
    user_prompt: str,
    kind: str,
    scope_id: str,
    doc_id: int | None,
    batch_id: int | None,
    case_id: str,
) -> VerifierFindings | None:
    """One verifier request; None when it failed or its answer is unusable."""
    from app.services.user_settings_service import get_ai_debug_capture

    capture = get_ai_debug_capture(db)
    provider = AIProvider.for_endpoint(
        "verifier", base_url=cfg.base_url, provider=cfg.provider, api_key=cfg.api_key
    )
    label = f"{kind}_{scope_id}_verifier"
    started_at = datetime.now(get_user_tz()).isoformat(timespec="seconds")
    start = time.perf_counter()
    ptype_label = cfg.provider
    params: dict = {"json": {}}
    text = ""
    usage: dict = {}
    stop_reason: str | None = None
    refusal_category: str | None = None
    error: str | None = None
    answer: VerifierFindings | None = None
    try:
        # The verifier's host takes its own request limit (shared with the chat
        # model when it is the same host); waits in place unless the task
        # already holds the slot (the `remote` queue). The slot also covers the
        # provider detection (probe requests to the same host).
        # (A wait for a slot never sits in the caller's read transaction.)
        gate = _gate_for(db, cfg)
        _release_read_transaction(db)
        # The gate comes first, the host's request slot inside it (the slot is
        # the innermost resource, as for every other caller).
        with (
            model_gate(gate[0], host=gate[1], defer_to_ingest=False, label=label)
            if gate is not None
            else contextlib.nullcontext(),
            request_slot(config_host_key(cfg), role="verifier", label=label),
        ):
            ptype = run_async(provider.get_type())
            ptype_label = str(ptype)
            params = run_async(
                request_params(provider, cfg, ptype, system_prompt, user_prompt, True)
            )
            text, usage, stop_reason, refusal_category = _stream(
                provider, ptype, params
            )
            answer, error = check_answer(text, stop_reason, refusal_category, label)
    except Exception as exc:
        error = describe_exception(exc)
        logger.warning("Verifier call %s failed: %s", label, error)
    finally:
        duration_ms = int((time.perf_counter() - start) * 1000)
        _write_block(
            _scope_file(DATA_DIR / "ai_debug", label, batch_id),
            debug_label=label,
            stage="verifier",
            started_at=started_at,
            model=cfg.model,
            provider=ptype_label,
            kind=kind,
            scope_id=scope_id,
            ingest_batch_id=batch_id,
            duration_ms=duration_ms,
            ttfb_ms=None,
            payload=params.get("json") or {},
            thinking="",
            response=text,
            error=error,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            capture=capture,
        )
        record_run(
            started_at=started_at,
            kind=kind,
            scope_id=scope_id,
            stage="verifier",
            doc_id=doc_id,
            batch_id=batch_id,
            case_id=case_id,
            model=cfg.model,
            provider=ptype_label,
            duration_ms=duration_ms,
            response_len=len(text),
            status="error" if error else "ok",
            error=sanitize_error_text(error, 200) if error else None,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            stop_reason=stop_reason,
            cache_read_tokens=usage.get("cache_read_tokens"),
            cache_write_tokens=usage.get("cache_write_tokens"),
            refusal_category=refusal_category,
            external=is_external_endpoint(cfg.base_url),
        )
    return None if error is not None else answer


def _party_block(db: Session, case_id: str | None) -> str:
    """The user's side and the case's opposing side; "" when none is configured.

    Only called once ``verifier_for_case`` allowed the request.
    """
    from app.services.case_service import get_case_opposing_parties
    from app.services.user_settings_service import get_party_identity

    identity = get_party_identity(db)
    return format_party_context(
        own_self=identity.get("own_self", ""),
        own_parties=identity.get("own_parties", []),
        opposing_parties=get_case_opposing_parties(case_id, db) if case_id else [],
        purpose="verifier",
    )


def _user_prompt(
    items: list[dict[str, Any]], source: str, source_kind: str, parties: str = ""
) -> str:
    return (
        (parties + "\n\n" if parties else "")
        + "Items to check (the local model's output):\n"
        + prompts.fence(json.dumps(items, ensure_ascii=False, indent=1), "ai_extracted")
        + f"\n\nSource ({source_kind}):\n"
        + prompts.fence(source, "document")
    )


# --- Recording ------------------------------------------------------------------


def _record(
    db: Session,
    target: ai_review_service.Target,
    *,
    verdict: ReviewVerdict,
    rationale: str,
    proposed: Any,
    excerpt: str | None,
) -> bool:
    try:
        with db.begin_nested():
            ai_review_service.record_finding(
                db,
                target,
                reviewer_kind=ReviewerKind.VERIFIER,
                agent_token_id=None,
                verdict=verdict,
                rationale=rationale,
                proposed_value=proposed if verdict == ReviewVerdict.DISAGREE else None,
                cited_excerpt=excerpt,
                can_edit_case=lambda _case_id: False,
            )
        return True
    except (ai_review_service.ReviewFindingError, IntegrityError) as exc:
        logger.info(
            "Verifier finding on %s dropped: %s",
            target.kind.value,
            describe_exception(exc),
        )
        return False


def _is_noop(
    db: Session, target: ai_review_service.Target, kind: ReviewTargetKind, proposed: Any
) -> bool:
    """A proposal equal to the current value (a missing client_role is ``unset``)."""
    if not isinstance(proposed, str):
        return False
    current = ai_review_service.current_value(db, target)
    if kind == ReviewTargetKind.COST_SIGNAL and current is None:
        current = "unset"
    return isinstance(current, str) and current == proposed.strip()


def _verdict(items: list[_Checked]) -> ReviewVerdict:
    verdicts = {i.verdict for i in items}
    for v in ("disagree", "uncertain"):
        if v in verdicts:
            return ReviewVerdict(v)
    return ReviewVerdict.AGREE


def _resolve_answer(
    offer: _Offer, answer: VerifierFindings
) -> tuple[list[_Checked], int, int]:
    """Look the answer's numbers up: (checked items, dropped, left out).

    An unknown number, or a finding number given twice, is dropped (a number
    repeated in ``agreed`` is read once); a number in both lists counts as
    the finding; an offered item in neither list is left out.
    """
    dropped = 0
    by_n: dict[int, _Checked] = {}
    for item in answer.findings:
        key = offer.keys.get(item.n)
        if key is None or item.n in by_n:
            dropped += 1  # not an item it was shown, or judged twice
            continue
        kind, target_id, fld = key
        by_n[item.n] = _Checked(
            kind,
            target_id,
            fld,
            item.verdict,
            item.proposed_value,
            item.rationale,
            item.cited_excerpt,
        )
    for n in dict.fromkeys(answer.agreed):
        key = offer.keys.get(n)
        if key is None:
            dropped += 1
        elif n not in by_n:
            by_n[n] = _Checked(*key, "agree")
    left_out = len(offer.keys) - len(by_n)
    return [by_n[n] for n in sorted(by_n)], dropped, left_out


def _record_all(
    db: Session,
    offer: _Offer,
    answer: VerifierFindings,
    *,
    document_id: int | None,
    case_id: str,
) -> tuple[int, int, int]:
    """Record the answer on offered items; return (recorded, dropped, left out)."""
    checked, dropped, left_out = _resolve_answer(offer, answer)
    recorded = 0
    summary_items: list[_Checked] = []
    for item in checked:
        kind = ReviewTargetKind(item.kind)
        if kind == ReviewTargetKind.SUMMARY:
            summary_items.append(item)
            continue
        try:
            target = ai_review_service.resolve_target(
                db,
                kind,
                document_id=document_id
                if kind != ReviewTargetKind.CASE_BRIEF
                else None,
                case_id=case_id,
                target_id=item.target_id,
                field=item.field,
            )
        except ai_review_service.ReviewFindingError:
            dropped += 1
            continue
        proposed: Any = None if kind in _NO_VALUE_KINDS else item.proposed_value
        if item.verdict == "disagree" and _is_noop(db, target, kind, proposed):
            dropped += 1  # proposes what the output already is
            continue
        ok = _record(
            db,
            target,
            verdict=ReviewVerdict(item.verdict),
            rationale=item.rationale,
            proposed=proposed,
            excerpt=item.cited_excerpt,
        )
        recorded += ok
        dropped += not ok
    if summary_items and document_id is not None:
        # One finding on the summary: the disputed bullets replaced, the rest kept.
        target = ai_review_service.resolve_target(
            db, ReviewTargetKind.SUMMARY, document_id=document_id, case_id=case_id
        )
        proposed_summary = dict(ai_review_service.current_value(db, target) or {})
        kept: list[_Checked] = []
        for i in summary_items:
            current_bullet = proposed_summary.get(i.field or "")
            if (
                i.verdict == "disagree"
                and isinstance(i.proposed_value, str)
                and isinstance(current_bullet, str)
                and current_bullet == i.proposed_value.strip()
            ):
                dropped += 1  # proposes what the bullet already says
                continue
            kept.append(i)
        summary_items = kept
        if not summary_items:
            return recorded, dropped, left_out
        for i in summary_items:
            if i.verdict == "disagree" and i.proposed_value:
                proposed_summary[i.field or ""] = i.proposed_value
        disputed = [i for i in summary_items if i.verdict != "agree"]
        rationale = (
            " ".join(
                f"{(i.field or '').replace('_', ' ')}: {i.rationale.strip()}"
                for i in disputed
            )
            or NO_OBJECTION
        )
        ok = _record(
            db,
            target,
            verdict=_verdict(summary_items),
            rationale=rationale[: ai_review_service.MAX_TEXT],
            proposed=proposed_summary,
            excerpt=next(
                (i.cited_excerpt for i in summary_items if i.cited_excerpt), None
            ),
        )
        recorded += ok
        dropped += not ok
    return recorded, dropped, left_out


# --- Entry points ---------------------------------------------------------------


def request_hash(
    endpoint: str, model: str, system_prompt: str, user_prompt: str
) -> str:
    """What one request's answer depends on: the endpoint, the model and both
    prompts (document text, offered items with their values, party names, groups,
    wording)."""
    digest = hashlib.sha256()
    for part in (endpoint, model, system_prompt, user_prompt):
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


@dataclass
class Prepared:
    """One check ready to send: what is offered and both prompts."""

    offer: _Offer
    system_prompt: str
    user_prompt: str
    digest: str


def collect_document_offer(
    db: Session, doc: Document, groups: tuple[str, ...]
) -> _Offer:
    """The items of the document's AI output the verifier is shown now."""
    offer = _Offer()
    for group in groups:
        _DOCUMENT_COLLECTORS[group](db, doc, offer)
    return offer


def prepare_document(
    db: Session, doc: Document, cfg: VerifierConfig, groups: tuple[str, ...]
) -> Prepared | None:
    """The document's check from the data as it is now; None when there is
    nothing to offer. Closes the findings on items it is no longer shown.
    Caller has passed ``verifier_for_case``."""
    _close_unofferable(db, doc)
    offer = collect_document_offer(db, doc, groups)
    if not offer.items:
        return None
    system_prompt = _system_prompt(groups)
    user_prompt = _user_prompt(
        offer.items,
        _document_text(doc),
        "the document",
        _party_block(db, doc.case_id),
    )
    digest = request_hash(
        f"{cfg.provider}|{cfg.base_url}", cfg.model, system_prompt, user_prompt
    )
    return Prepared(offer, system_prompt, user_prompt, digest)


def verify_document(db: Session, doc_id: int, *, force: bool = False) -> VerifyResult:
    """Check one document's AI output with the verifier, if it is in scope.

    A request identical to the last one that got a usable answer
    (``meta["verified_request"]``) is not sent again, unless ``force``.

    Caller owns the session; this commits the findings it records.
    """
    doc = db.get(Document, doc_id)
    if doc is None:
        return VerifyResult(called=False)
    gate = verifier_for_case(db, doc.case_id, DOCUMENT_VERIFIER_GROUPS)
    if gate is None or not (doc.content or "").strip():
        return VerifyResult(called=False)
    cfg, groups = gate
    prepared = prepare_document(db, doc, cfg, groups)
    if prepared is None:
        return VerifyResult(called=False)
    case_id = doc.case_id
    assert case_id is not None
    digest = prepared.digest
    if not force and (doc.meta or {}).get("verified_request") == digest:
        logger.info("Doc #%d: verifier request unchanged, not sent again", doc.id)
        return VerifyResult(called=False, unchanged=True)
    answer = _call(
        db,
        cfg,
        system_prompt=prepared.system_prompt,
        user_prompt=prepared.user_prompt,
        kind="doc",
        scope_id=str(doc.id),
        doc_id=doc.id,
        batch_id=doc.ingest_batch_id,
        case_id=case_id,
    )
    if answer is None:
        return VerifyResult(called=True, failed=True)
    recorded, dropped, left_out = _record_all(
        db, prepared.offer, answer, document_id=doc.id, case_id=case_id
    )
    doc.meta = {**(doc.meta or {}), "verified_request": digest}
    flag_modified(doc, "meta")
    db.commit()
    logger.info(
        "Doc #%d: verifier recorded %d finding(s), dropped %d, left out %d",
        doc.id,
        recorded,
        dropped,
        left_out,
    )
    return VerifyResult(called=True, recorded=recorded, dropped=dropped)


def _case_documents_text(db: Session, case: Case) -> str:
    docs = (
        db.query(Document)
        .filter(Document.case_id == case.id)
        .order_by(Document.issued_date.is_(None), Document.issued_date, Document.id)
        .all()
    )[-VERIFIER_BRIEF_MAX_DOCS:]
    lines = []
    for d in docs:
        summary = ai_review_service.summary_value(d.ai_summary) or {}
        legal = (summary.get("legal_significance") or "")[:_BRIEF_SUMMARY_CHARS]
        date = local_date_str(d.issued_date) if d.issued_date else "undated"
        lines.append(
            f"- {date} · {prompts.sanitize_oneline(d.sender) or 'unknown sender'} · "
            f"{prompts.sanitize_oneline(d.title)}: {prompts.sanitize_oneline(legal, 500)}"
        )
    return "\n".join(lines)


def collect_brief_offer(case: Case) -> _Offer:
    """The brief fields the verifier is shown now."""
    offer = _Offer()
    statuses = [e.value for e in CaseStatus]
    for fld in ai_review_service.BRIEF_FIELDS:
        value = (case.ai_brief or {}).get(fld)
        if value is None:
            continue
        extra = {"allowed": statuses} if fld == "detected_status" else {}
        offer.add(ReviewTargetKind.CASE_BRIEF, None, fld, value, **extra)
    return offer


def prepare_brief(
    db: Session, case: Case, cfg: VerifierConfig, groups: tuple[str, ...]
) -> Prepared | None:
    """The brief's check from the data as it is now; None when there is nothing
    to offer. Caller has passed ``verifier_for_case``."""
    offer = collect_brief_offer(case)
    if not offer.items:
        return None
    system_prompt = _system_prompt(groups)
    user_prompt = _user_prompt(
        offer.items,
        _case_documents_text(db, case),
        "the case's documents",
        _party_block(db, case.id),
    )
    digest = request_hash(
        f"{cfg.provider}|{cfg.base_url}", cfg.model, system_prompt, user_prompt
    )
    return Prepared(offer, system_prompt, user_prompt, digest)


def verify_case_brief(db: Session, case_id: str) -> VerifyResult:
    """Check the case brief with the verifier, if the case and ``brief`` are in scope."""
    gate = verifier_for_case(db, case_id, ("brief",))
    case = db.get(Case, case_id)
    if gate is None or case is None or not case.ai_brief:
        return VerifyResult(called=False)
    cfg, groups = gate
    prepared = prepare_brief(db, case, cfg, groups)
    if prepared is None:
        return VerifyResult(called=False)
    answer = _call(
        db,
        cfg,
        system_prompt=prepared.system_prompt,
        user_prompt=prepared.user_prompt,
        kind="case",
        scope_id=case.id,
        doc_id=None,
        batch_id=None,
        case_id=case.id,
    )
    if answer is None:
        return VerifyResult(called=True, failed=True)
    recorded, dropped, left_out = _record_all(
        db, prepared.offer, answer, document_id=None, case_id=case.id
    )
    db.commit()
    logger.info(
        "Case %s: verifier recorded %d brief finding(s), dropped %d, left out %d",
        case.id,
        recorded,
        dropped,
        left_out,
    )
    return VerifyResult(called=True, recorded=recorded, dropped=dropped)


def brief_already_checked(db: Session, case_id: str) -> bool:
    """True when the verifier already checked the brief as it reads now.

    Decided from stored data: every brief field has a verifier finding (any
    status) whose newest ``ai_value`` snapshot equals the field's current text,
    so a regeneration that produced the same brief costs no second request.
    Only the latest check of a field decides: a brief that went A, B, A is
    checked again.
    """
    case = db.get(Case, case_id)
    if case is None or not case.ai_brief:
        return False
    current = {
        fld: case.ai_brief[fld]
        for fld in ai_review_service.BRIEF_FIELDS
        if case.ai_brief.get(fld) is not None
    }
    if not current:
        return False
    rows = (
        db.query(AiReviewFinding.field, AiReviewFinding.ai_value)
        .filter(
            AiReviewFinding.case_id == case_id,
            AiReviewFinding.document_id.is_(None),
            AiReviewFinding.target_kind == ReviewTargetKind.CASE_BRIEF,
            AiReviewFinding.reviewer_kind == ReviewerKind.VERIFIER,
        )
        .order_by(AiReviewFinding.id.desc())
        .all()
    )
    newest: dict[str, object] = {}
    for fld, v in rows:
        newest.setdefault(fld, v)
    return all(fld in newest and newest[fld] == value for fld, value in current.items())


def case_document_ids(db: Session, case_id: str) -> list[int]:
    """The documents a case verification checks: filed in the case, with text."""
    return [
        d_id
        for (d_id,) in db.query(Document.id)
        .filter(
            Document.case_id == case_id,
            Document.content.isnot(None),
        )
        .order_by(Document.id)
        .all()
    ]
