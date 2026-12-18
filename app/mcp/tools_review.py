"""Second-opinion tools: record whether you agree with Sanctuary's AI output.

``review_output`` writes an ``AiReviewFinding`` (needs a read-write token and
edit rights on the target); ``list_review_findings`` reads them. A
disagreement is only a proposal: only the user resolves it, in the app or
through ``resolve_review_finding`` (one finding) and ``resolve_review_findings``
(several similar ones, one decision), which ask the user in a form the MCP
client shows (elicitation) and apply only their answer. An agent cannot
confirm or dismiss on its own.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Annotated, Any, Literal, Protocol

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, ElicitationResult, Resolve
from pydantic import BaseModel, Field, create_model
from sqlalchemy.orm import Session

from app.core.safe_error import describe_exception
from app.mcp.db import run
from app.mcp.principal import NOT_FOUND, McpPrincipal
from app.mcp.serializers import decode_cursor, encode_cursor, untrusted
from app.models.database import AiReviewFinding
from app.models.enums import (
    AuditEventType,
    CaseStatus,
    ReviewerKind,
    ReviewFindingStatus,
    ReviewTargetKind,
    ReviewVerdict,
)
from app.schemas.review_findings import ReviewFindingView
from app.services import ai_review_service, api_token_service, audit_service

logger = logging.getLogger(__name__)

TargetKind = Literal[
    "document_field",
    "summary",
    "case_assignment",
    "relationship",
    "claim",
    "claim_evidence_proposal",
    "claim_merge_proposal",
    "action_item",
    "cost_signal",
    "entity",
    "ocr_text",
    "case_brief",
    "legal_cost",
]


class FindingOut(BaseModel):
    finding_id: int
    target_kind: str
    target: str
    document_id: int | None
    case_id: str
    target_id: int | None
    field: str | None
    verdict: str
    status: str
    # The AI output as recorded (fenced: it can quote the document).
    ai_value: str | None
    proposed_value: Any
    rationale: str
    cited_excerpt: str | None
    reviewer: str
    reviewed_model: str | None
    reviewed_prompt_version: str | None
    created_at: str


class FindingsPage(BaseModel):
    findings: list[FindingOut]
    # Matching the filters, across all pages.
    total: int
    next_cursor: str | None
    # Pending findings of the whole case per target kind, whatever the filters.
    pending_by_kind: dict[str, int]


def _fenced_json(value: Any) -> str | None:
    if value is None:
        return None
    return untrusted(json.dumps(value, ensure_ascii=False))


def _out(db: Session, findings: list[AiReviewFinding]) -> list[FindingOut]:
    names = api_token_service.token_names(db, (f.agent_token_id for f in findings))
    return [
        FindingOut(
            finding_id=f.id,
            target_kind=f.target_kind.value,
            target=ai_review_service.target_label(db, f),
            document_id=f.document_id,
            case_id=f.case_id,
            target_id=f.target_id,
            field=f.field,
            verdict=f.verdict.value,
            status=f.status.value,
            ai_value=_fenced_json(f.ai_value),
            proposed_value=f.proposed_value,
            rationale=f.rationale,
            cited_excerpt=untrusted(f.cited_excerpt) if f.cited_excerpt else None,
            reviewer=(
                "verifier"
                if f.reviewer_kind == ReviewerKind.VERIFIER
                else f"agent {names.get(f.agent_token_id) or '(deleted token)'}"
            ),
            reviewed_model=f.reviewed_model,
            reviewed_prompt_version=f.reviewed_prompt_version,
            created_at=f.created_at.isoformat(),
        )
        for f in findings
    ]


def _require_target(
    db: Session, p: McpPrincipal, target: ai_review_service.Target
) -> None:
    """Edit rights on everything confirming the finding would change."""
    kind, row = target.kind, target.row
    if kind == ReviewTargetKind.RELATIONSHIP:
        p.require_document(db, row.from_document_id, write=True)
        p.require_document(db, row.to_document_id, write=True)
    elif kind == ReviewTargetKind.CLAIM:
        p.require_claim(db, row.id, write=True)
    elif kind == ReviewTargetKind.CLAIM_EVIDENCE_PROPOSAL:
        p.require_document(db, row.source_document_id, write=True)
        p.require_claim(db, row.target_claim_id, write=True)
    elif kind == ReviewTargetKind.CLAIM_MERGE_PROPOSAL:
        p.require_claim(db, row.new_claim_id, write=True)
        p.require_claim(db, row.existing_claim_id, write=True)
    elif kind == ReviewTargetKind.ACTION_ITEM:
        p.require_action_item(db, row.id, write=True)
    elif kind == ReviewTargetKind.LEGAL_COST:
        # The row belongs to its own case, wherever its source document sits.
        p.require_case(db, row.case_id, write=True)
        if target.document is not None:
            p.require_document(db, target.document.id, write=True)
    elif target.document is not None:
        p.require_document(db, target.document.id, write=True)
    else:
        p.require_case(db, target.case_id, write=True)


def review_output(
    db: Session,
    p: McpPrincipal,
    target_kind: ReviewTargetKind,
    verdict: ReviewVerdict,
    rationale: str,
    document_id: int | None = None,
    case_id: str | None = None,
    target_id: int | None = None,
    field: str | None = None,
    proposed_value: Any = None,
    cited_excerpt: str | None = None,
) -> FindingOut:
    if not p.can_write:
        raise ToolError("This token is read-only.")
    try:
        target = ai_review_service.resolve_target(
            db,
            target_kind,
            document_id=document_id,
            case_id=case_id,
            target_id=target_id,
            field=field,
        )
    except ai_review_service.ReviewFindingError as exc:
        raise ToolError(NOT_FOUND if exc.status == 404 else exc.detail) from None
    _require_target(db, p, target)

    def can_edit_case(other: str) -> bool:
        try:
            p.require_case(db, other, write=True)
        except ToolError:
            return False
        return True

    try:
        finding = ai_review_service.record_finding(
            db,
            target,
            reviewer_kind=ReviewerKind.AGENT,
            agent_token_id=p.token_id,
            verdict=verdict,
            rationale=rationale,
            proposed_value=proposed_value,
            cited_excerpt=cited_excerpt,
            can_edit_case=can_edit_case,
        )
    except ai_review_service.ReviewFindingError as exc:
        raise ToolError(exc.detail) from None
    audit_service.record(
        db,
        AuditEventType.MCP_WRITE,
        target_type="ai_review_finding",
        target_id=str(finding.id),
        payload={
            "tool": "review_output",
            "api_token_id": p.token_id,
            "target_kind": target_kind.value,
            "verdict": verdict.value,
            "case_id": target.case_id,
        },
        actor_user_id=p.user.id,
        actor_label=p.audit_label,
    )
    return _out(db, [finding])[0]


def list_review_findings(
    db: Session,
    p: McpPrincipal,
    case_id: str,
    status: ReviewFindingStatus | None = None,
    document_id: int | None = None,
    target_kind: ReviewTargetKind | None = None,
    field: str | None = None,
    verdict: ReviewVerdict | None = None,
    reviewer: ReviewerKind | None = None,
    cursor: str | None = None,
    limit: int = 30,
) -> FindingsPage:
    case = p.require_case(db, case_id)
    if document_id is not None and p.require_document(db, document_id).case_id != (
        case.id
    ):
        raise ToolError(NOT_FOUND)
    limit = max(1, min(limit, 100))
    offset = decode_cursor(cursor)
    findings, total = ai_review_service.page_for_case(
        db,
        case.id,
        offset=offset,
        limit=limit,
        status=status,
        document_id=document_id,
        target_kind=target_kind,
        field=field,
        verdict=verdict,
        reviewer_kind=reviewer,
    )
    return FindingsPage(
        findings=_out(db, findings),
        total=total,
        next_cursor=encode_cursor(offset + limit) if offset + limit < total else None,
        pending_by_kind={
            kind.value: count
            for kind, count in ai_review_service.pending_by_kind(db, case.id).items()
        },
    )


# --- Resolving through the user ---------------------------------------------


Decision = Literal["confirm", "dismiss", "later"]


class ResolveDecision(BaseModel):
    """The form the user answers (elicitation: primitive fields only).

    The forms actually sent are built per call (``_decision_form``): the same
    ``decision`` field, but with options titled by what they do for the finding."""

    decision: Decision


class ResolveOut(BaseModel):
    finding_id: int
    # What happened: the user's decision, or "unchanged" (later / declined).
    outcome: Literal["confirmed", "dismissed", "unchanged"]
    status: str


_SHORT = 300
_GROUP_MIN, _GROUP_MAX = 2, 20


def _plain(value: Any) -> str:
    """One line of form text (the user reads it): a value cannot fake a line."""
    if value is None:
        return "—"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return " ".join(text.split())


def _short(value: Any) -> str:
    """``_plain``, bounded."""
    text = _plain(value)
    return text if len(text) <= _SHORT else text[: _SHORT - 1] + "…"


def _too_long(value: Any) -> bool:
    return len(_plain(value)) > _SHORT


_LABEL_CAP = 80
_TITLE_CAP = 120
LATER_LABEL = "Decide later – stays open"
_NOTHING = ("Noted – change nothing", "Close it – change nothing")


class _HasDuplicateTitle(Protocol):
    duplicate_of_title: str | None


def _cap(value: Any, limit: int = _LABEL_CAP) -> str:
    """``_plain``, cut to ``limit`` characters (a title in a form)."""
    text = _plain(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _field_name(finding: AiReviewFinding) -> str:
    name = (finding.field or "value").replace("_", " ")
    return "due date" if name == "due at" else name


def _disagree_labels(
    finding: AiReviewFinding, view: _HasDuplicateTitle, *, values: bool
) -> tuple[str, str]:
    """(confirm, dismiss) for a disagreement: what ``ai_review_service._apply``
    does with the proposal, and what keeping the AI's output means.

    ``values=False`` leaves the findings' own values out (a group form whose
    findings differ in them)."""
    kind, field = finding.target_kind, finding.field
    proposed, ai = finding.proposed_value, finding.ai_value

    def new(value: Any = proposed) -> str:
        return _cap(value) if values else "the proposed value"

    def old(value: Any = ai) -> str:
        return _cap(value) if values else "the AI's value"

    name = _field_name(finding)
    change = (f"Change {name} to {new()}", f"Keep {name} as {old()}")
    if kind == ReviewTargetKind.DOCUMENT_FIELD:
        return f"Set {name} to {new()}", f"Keep {name} as {old()}"
    if kind == ReviewTargetKind.SUMMARY:
        return "Replace the summary with the proposed one", "Keep the AI's summary"
    if kind == ReviewTargetKind.CASE_ASSIGNMENT:
        current = ai.get("case_id") if isinstance(ai, dict) else ai
        target = proposed.get("case_id") if isinstance(proposed, dict) else proposed
        if not values:
            return "Move the document to the proposed case", "Keep it where it is"
        return (
            f"Move the document to case {_cap(target)}",
            f"Keep it in {_cap(current)}",
        )
    if kind == ReviewTargetKind.RELATIONSHIP:
        return "Remove the link", "Keep the link"
    if kind == ReviewTargetKind.CLAIM:
        if field == "status":
            return f"Set the claim's status to {new()}", f"Keep status as {old()}"
        return "Dismiss the claim", "Keep the claim"
    if kind in (
        ReviewTargetKind.CLAIM_EVIDENCE_PROPOSAL,
        ReviewTargetKind.CLAIM_MERGE_PROPOSAL,
    ):
        return "Reject the AI's proposal", "Leave the proposal open"
    if kind == ReviewTargetKind.ACTION_ITEM:
        if field != "status" and proposed is None:
            return "Dismiss the deadline", "Keep the deadline"
        return change
    if kind == ReviewTargetKind.COST_SIGNAL:
        return f"Set your side's role to {new()}", f"Keep {old()}"
    if kind == ReviewTargetKind.LEGAL_COST:
        if field == "existence":
            if view.duplicate_of_title:
                of = f" of {_cap(view.duplicate_of_title)}" if values else ""
                return f"Remove it as a duplicate{of}", "Keep both"
            return "Remove the booked cost", "Keep the booked cost"
        if field == "due_at" and proposed is None:
            return "Clear the due date", f"Keep the due date as {old()}"
        return change
    if kind == ReviewTargetKind.OCR_TEXT:
        return "Read the document again", "Keep the current text"
    if kind == ReviewTargetKind.CASE_BRIEF:
        if field == "detected_status" and proposed == CaseStatus.CLOSED.value:
            return "Close the case", "Keep the brief"
        return "Refresh the case brief", "Keep the brief"
    if kind == ReviewTargetKind.ENTITY:
        return "Record it – nothing changes", "Close it – nothing changes"
    raise AssertionError(kind)  # a new target kind needs its wording here


def action_labels(
    finding: AiReviewFinding, view: _HasDuplicateTitle, *, values: bool = True
) -> dict[Decision, str]:
    """What each choice does for this finding, in the user's words.

    Depends only on kind, field, verdict and the stored values (never on the
    status): the form must read the same on the retry that carries the answer.
    Only a ``disagree`` changes anything when confirmed; confirming any other
    verdict is acknowledged only (``ai_review_service.confirm``)."""
    if finding.verdict == ReviewVerdict.DISAGREE:
        confirm, dismiss = _disagree_labels(finding, view, values=values)
    else:
        confirm, dismiss = _NOTHING
    return {"confirm": confirm, "dismiss": dismiss, "later": LATER_LABEL}


def _decision_form(
    labels: dict[Decision, str], items: list[tuple[int, str]] | None = None
) -> type[ResolveDecision]:
    """The form for one question: ``decision`` as a titled single-select
    (``oneOf`` of ``{const, title}``), plus, for a group, one checkbox per
    finding (``f_<id>``, ticked, titled with its one-line label). Everything
    depends on the ids and stored values only, so the retry renders it again
    identically."""

    def titled(schema: dict[str, Any]) -> None:
        schema.pop("enum", None)
        schema["oneOf"] = [{"const": k, "title": v} for k, v in labels.items()]

    fields: dict[str, Any] = {
        "decision": (
            Decision,
            Field(title="What should happen?", json_schema_extra=titled),
        )
    }
    for finding_id, title in items or []:
        fields[f"f_{finding_id}"] = (bool, Field(default=True, title=title))
    return create_model("ResolveDecisionForm", __base__=ResolveDecision, **fields)


def _proposal(
    finding: AiReviewFinding,
    duplicate_of_title: str | None,
    render: Callable[[Any], str],
) -> str:
    """What confirming a disagreement does, in the user's words."""
    if duplicate_of_title:
        return f"remove, a duplicate of {render(duplicate_of_title)}"
    if finding.field == "existence":
        # Only legal_cost has this field; say that confirming removes a row.
        return (
            "remove from the ledger: not a cost"
            if finding.proposed_value is None
            else "remove from the ledger as a duplicate"
        )
    if (
        finding.target_kind == ReviewTargetKind.LEGAL_COST
        and finding.field == "due_at"
        and finding.proposed_value is None
    ):
        return "clear the due date"
    return render(finding.proposed_value)


def _resolvable(
    db: Session, p: McpPrincipal, finding_id: int, *, pending: bool = True
) -> AiReviewFinding:
    """The pending finding this token may resolve; refused before anyone is asked.

    ``pending=False`` checks the token's access only (``_group_question``)."""
    if not p.can_write:
        raise ToolError("This token is read-only.")
    finding = db.get(AiReviewFinding, finding_id)
    if finding is None:
        raise ToolError(NOT_FOUND)
    if finding.document_id is not None:
        p.require_document(db, finding.document_id, write=True)
    else:
        p.require_case(db, finding.case_id, write=True)
    target = ai_review_service.target_of(db, finding)
    if target is not None:
        _require_target(db, p, target)
    if pending and finding.status != ReviewFindingStatus.PENDING:
        raise ToolError(
            f"This finding is {finding.status.value}; only pending ones resolve."
        )
    return finding


_VERDICT_PHRASE = {
    ReviewVerdict.DISAGREE: "disagrees with",
    ReviewVerdict.UNCERTAIN: "is unsure about",
    ReviewVerdict.AGREE: "agrees with",
}
_GROUP_VERDICT_PHRASE = {
    ReviewVerdict.DISAGREE: "disagree with",
    ReviewVerdict.UNCERTAIN: "are unsure about",
    ReviewVerdict.AGREE: "agree with",
}
_CLOSING = (
    "Pick an option and submit. Cancelling or declining this form changes nothing."
)


def _question(
    db: Session, p: McpPrincipal, finding_id: int
) -> tuple[str, type[ResolveDecision]]:
    finding = _resolvable(db, p, finding_id)
    [view] = ai_review_service.views(db, [finding])
    reviewer = (
        "the verifier"
        if finding.reviewer_kind == ReviewerKind.VERIFIER
        else f"the agent {view.agent_token_name or ''}".rstrip()
    )
    lines = [
        f"Second opinion from {reviewer} on {view.target_label}"
        + (f" ({view.document_title})" if view.document_title else "")
        + f": it {_VERDICT_PHRASE[finding.verdict]} Sanctuary's AI.",
        f"AI value: {_short(finding.ai_value)}",
    ]
    if finding.verdict == ReviewVerdict.DISAGREE:
        proposed = _proposal(finding, view.duplicate_of_title, _short)
        lines.append(f"Proposed: {proposed}")
    if _too_long(finding.ai_value) or _too_long(finding.proposed_value):
        where = (
            f"/document/{finding.document_id}"
            if finding.document_id is not None
            else f"/cases/{finding.case_id}"
        )
        lines.append(
            f"The full values are too long for this form: read them in the app "
            f"({where}, Second opinion) before you confirm."
        )
    lines.append(f"Why: {_short(finding.rationale)}")
    lines.append(_CLOSING)
    return "\n".join(lines), _decision_form(action_labels(finding, view))


async def _ask_user(finding_id: int, ctx: Context) -> Elicit[ResolveDecision]:
    """Check access, then ask the user (never the agent) what to do."""
    message, form = await run(ctx, lambda db, p: _question(db, p, finding_id))
    return Elicit(message, form)


def resolve_review_finding(
    db: Session,
    p: McpPrincipal,
    finding_id: int,
    answer: ElicitationResult[ResolveDecision],
) -> ResolveOut:
    finding = _resolvable(db, p, finding_id)
    decision = answer.data.decision if answer.action == "accept" else None
    # confirm()/dismiss() commit inside the service (they apply the target's
    # own change); the MCP_WRITE row below is committed by run() right after,
    # so a crash in between leaves a resolved finding without its audit row.
    outcome: Literal["confirmed", "dismissed", "unchanged"] = "unchanged"
    try:
        if decision == "confirm":
            finding = ai_review_service.confirm(db, p.user, finding)
            outcome = "confirmed"
        elif decision == "dismiss":
            finding = ai_review_service.dismiss(db, finding)
            outcome = "dismissed"
    except ai_review_service.ReviewFindingError as exc:
        raise ToolError(exc.detail) from None
    if outcome != "unchanged":
        audit_service.record(
            db,
            AuditEventType.MCP_WRITE,
            target_type="ai_review_finding",
            target_id=str(finding.id),
            payload={
                "tool": "resolve_review_finding",
                "api_token_id": p.token_id,
                "finding_id": finding.id,
                "decision": decision,
                "via": "elicitation",
            },
            actor_user_id=p.user.id,
            actor_label=p.audit_label,
        )
    return ResolveOut(
        finding_id=finding.id, outcome=outcome, status=finding.status.value
    )


# --- Several similar findings, one decision ----------------------------------


class ResolvedItem(BaseModel):
    finding_id: int
    outcome: Literal["confirmed", "dismissed", "unchanged", "failed"]
    # None: the finding no longer exists.
    status: str | None
    reason: str | None = None


class ResolveManyOut(BaseModel):
    results: list[ResolvedItem]


def _item_title(finding: AiReviewFinding, view: ReviewFindingView) -> str:
    """One finding's row in the group form: id, target, document, AI value and
    proposal, on one line."""
    text = f"#{finding.id} {_plain(view.target_label)}"
    if view.document_title:
        text += f" ({_plain(view.document_title)})"
    text += f": {_plain(finding.ai_value)}"
    if finding.verdict == ReviewVerdict.DISAGREE:
        text += f" → {_proposal(finding, view.duplicate_of_title, _plain)}"
    return _cap(text, _TITLE_CAP)


def _group_question(
    db: Session, p: McpPrincipal, finding_ids: list[int], *, answering: bool
) -> tuple[str, type[ResolveDecision]]:
    """The one form for ``finding_ids``; refuses the group before anyone is asked.

    ``answering``: the retry that carries the user's answer. A finding resolved
    or gone stale since the question must not refuse the others there: it fails
    on its own when settled. The text must not depend on the status, or the SDK
    would discard the answer and ask again."""
    if len(set(finding_ids)) != len(finding_ids) or not (
        _GROUP_MIN <= len(finding_ids) <= _GROUP_MAX
    ):
        raise ToolError(
            f"Give {_GROUP_MIN} to {_GROUP_MAX} different finding ids; for one "
            "finding use resolve_review_finding."
        )
    # Access first: nothing below may describe a finding the token cannot see.
    findings = [
        _resolvable(db, p, finding_id, pending=not answering)
        for finding_id in finding_ids
    ]
    first = findings[0]
    for other in findings[1:]:
        differs = [
            name
            for name in ("case_id", "target_kind", "field", "verdict")
            if getattr(other, name) != getattr(first, name)
        ]
        if differs:
            raise ToolError(
                f"Findings {first.id} and {other.id} do not belong together "
                f"(different {', '.join(differs)}): group only findings with the "
                "same case, target kind, field and verdict."
            )
    views = ai_review_service.views(db, findings)
    for finding, view in zip(findings, views, strict=True):
        if _too_long(finding.ai_value) or _too_long(finding.proposed_value):
            raise ToolError(
                f"Finding {finding.id} ({_short(view.target_label)}) has a value "
                "too long for this form: ask about it with resolve_review_finding."
            )
    message = (
        f"{len(findings)} second opinions in case {first.case_id} that "
        f"{_GROUP_VERDICT_PHRASE[first.verdict]} Sanctuary's AI. One decision "
        "covers every ticked finding below; untick one to leave it open.\n" + _CLOSING
    )
    # One set of options for the group: an option names the value when every
    # finding reads the same, else it is worded without values.
    own = [action_labels(f, v) for f, v in zip(findings, views, strict=True)]
    plain = [
        action_labels(f, v, values=False) for f, v in zip(findings, views, strict=True)
    ]
    if any(pl != plain[0] for pl in plain):
        # The findings differ in what confirming does (e.g. one proposes a
        # date, another none): no shared option could say it truthfully.
        raise ToolError(
            "These findings would do different things when confirmed (for "
            "example one changes a value, another removes the item): ask about "
            "them separately with resolve_review_finding."
        )
    labels: dict[Decision, str] = {
        key: own[0][key] if all(o[key] == own[0][key] for o in own) else plain[0][key]
        for key in plain[0]
    }
    form = _decision_form(
        labels,
        [
            (finding.id, _item_title(finding, view))
            for finding, view in zip(findings, views, strict=True)
        ],
    )
    return message, form


async def _ask_user_group(
    finding_ids: list[int], ctx: Context
) -> Elicit[ResolveDecision]:
    """Check every finding, then ask the user once."""
    # A requestState that reached us was sealed by this server for this tool,
    # these arguments and this token: the question for these ids was asked.
    answering = ctx.request_state is not None and bool(ctx.input_responses)
    message, form = await run(
        ctx,
        lambda db, p: _group_question(db, p, finding_ids, answering=answering),
    )
    return Elicit(message, form)


def _status_of(db: Session, finding_id: int) -> str | None:
    finding = db.get(AiReviewFinding, finding_id)
    return finding.status.value if finding else None


def _settle(
    db: Session,
    p: McpPrincipal,
    finding_id: int,
    decision: Literal["confirm", "dismiss"],
) -> ResolvedItem:
    """Settle one finding of a group and commit it with its audit row, so a
    later failure's rollback cannot take either back."""
    reason: str
    try:
        finding = _resolvable(db, p, finding_id)
        if decision == "confirm":
            finding = ai_review_service.confirm(db, p.user, finding)
        else:
            finding = ai_review_service.dismiss(db, finding)
    except ToolError as exc:
        reason = str(exc)
    except ai_review_service.ReviewFindingError as exc:
        reason = exc.detail
    except Exception as exc:
        logger.error(
            "Resolving review finding %s failed: %s",
            finding_id,
            describe_exception(exc),
        )
        # The target services commit on their own, so the rollback below
        # may not undo everything.
        reason = (
            "It failed (see the server log). The change may be partly applied: "
            "check the item before trying again."
        )
    else:
        audit_service.record(
            db,
            AuditEventType.MCP_WRITE,
            target_type="ai_review_finding",
            target_id=str(finding.id),
            payload={
                "tool": "resolve_review_findings",
                "api_token_id": p.token_id,
                "finding_id": finding.id,
                "decision": decision,
                "via": "elicitation",
            },
            actor_user_id=p.user.id,
            actor_label=p.audit_label,
        )
        db.commit()
        return ResolvedItem(
            finding_id=finding.id,
            outcome="confirmed" if decision == "confirm" else "dismissed",
            status=finding.status.value,
        )
    db.rollback()
    return ResolvedItem(
        finding_id=finding_id,
        outcome="failed",
        status=_status_of(db, finding_id),
        reason=reason,
    )


def resolve_review_findings(
    db: Session,
    p: McpPrincipal,
    finding_ids: list[int],
    answer: ElicitationResult[ResolveDecision],
) -> ResolveManyOut:
    decision = answer.data.decision if answer.action == "accept" else None
    # A finding the user unticked stays open, like "later".
    ticked = (
        {i for i in finding_ids if getattr(answer.data, f"f_{i}", True)}
        if answer.action == "accept"
        else set()
    )
    if decision is None or decision == "later":
        ticked = set()
    return ResolveManyOut(
        results=[
            _settle(db, p, i, decision)
            if i in ticked and decision in ("confirm", "dismiss")
            else ResolvedItem(
                finding_id=i, outcome="unchanged", status=_status_of(db, i)
            )
            for i in finding_ids
        ]
    )


def register(mcp: MCPServer) -> None:
    @mcp.tool(name="review_output")
    async def _review_output(
        ctx: Context,
        target_kind: TargetKind,
        verdict: Literal["agree", "disagree", "uncertain"],
        rationale: str,
        document_id: int | None = None,
        case_id: str | None = None,
        target_id: int | None = None,
        field: str | None = None,
        proposed_value: Any = None,
        cited_excerpt: str | None = None,
    ) -> FindingOut:
        """Record a second opinion on one piece of Sanctuary's AI output. Call it
        once per item you checked, `agree` included. `disagree` is a proposal
        the user confirms or dismisses, in the app or right here: offer
        resolve_review_finding (or resolve_review_findings for several similar
        ones), which asks the user in a form; confirming applies
        `proposed_value`. Quote the passage you relied on in `cited_excerpt`;
        no probabilities. Calling again for the same open item updates it.

        Targets (identify with document_id, target_id or case_id; `field` where
        listed; `proposed_value` only with `disagree`):
        - document_field (document_id, field: title, significance_tier,
          document_type, originator_type, sender, issued_date, received_date,
          az_court, internal_id): the corrected value (enum value or ISO date)
        - summary (document_id): {legal_significance, required_action,
          financial_impact}
        - case_assignment (document_id): {case_id, proceeding_id?}
        - relationship (target_id = relationship id): no value; confirming
          rejects the link
        - claim (target_id, field: status | text): a status, or for text an
          optional corrected wording; confirming dismisses the claim
        - claim_evidence_proposal / claim_merge_proposal (target_id): no
          value; confirming dismisses the proposal
        - action_item (target_id, field: due_date | title | status): the
          corrected value; null for due_date/title = not a real deadline
        - cost_signal (target_id, field: client_role): winner | loser | unset
        - entity (target_id): optional {type, name}; recorded only
        - ocr_text (document_id): {pages: [{page, text}]}; confirming
          re-reads the document
        - case_brief (case_id, field: posture | next_move | detected_status):
          the corrected text or case status
        - legal_cost (target_id = cost id, field: amounts | category | due_at |
          existence): a booked ledger row the AI made and the user has not
          edited. amounts: {amount_net, vat_rate} (vat_rate a fraction, 0.19);
          category: a cost category; due_at: ISO date or null; existence:
          {duplicate_of: <cost id of the same case>}, or null = not a cost
          (confirming removes the row)
        Needs a read-write token."""
        return await run(
            ctx,
            lambda db, p: review_output(
                db,
                p,
                ReviewTargetKind(target_kind),
                ReviewVerdict(verdict),
                rationale,
                document_id=document_id,
                case_id=case_id,
                target_id=target_id,
                field=field,
                proposed_value=proposed_value,
                cited_excerpt=cited_excerpt,
            ),
        )

    @mcp.tool(name="resolve_review_finding")
    async def _resolve_review_finding(
        ctx: Context,
        finding_id: int,
        answer: Annotated[ElicitationResult[ResolveDecision], Resolve(_ask_user)],
    ) -> ResolveOut:
        """Let the user confirm or dismiss a pending second-opinion finding.

        Sanctuary asks the user in a form your client shows (MCP elicitation).
        The options name what each choice does for this finding (e.g. "Remove
        the link" / "Keep the link" / "Decide later – stays open"): confirming a
        `disagree` applies the proposed value through the app's own service,
        dismissing keeps the AI's output, later leaves it open. Confirming an
        `uncertain` finding changes nothing (it is only acknowledged), and
        cancelling or declining the form changes nothing. You cannot answer
        for the user; offer this for each pending disagreement you think they
        should settle now. For several similar ones use
        resolve_review_findings. Needs a read-write token with edit access, and a
        client that supports form elicitation (otherwise it fails with a
        missing-capability error: the user can resolve it in the app).
        """
        return await run(
            ctx, lambda db, p: resolve_review_finding(db, p, finding_id, answer)
        )

    @mcp.tool(name="resolve_review_findings")
    async def _resolve_review_findings(
        ctx: Context,
        finding_ids: list[int],
        answer: Annotated[ElicitationResult[ResolveDecision], Resolve(_ask_user_group)],
    ) -> ResolveManyOut:
        """Let the user settle 2 to 20 similar pending findings with one decision.

        Like resolve_review_finding, but one form shows every finding as its
        own ticked row, with one set of options titled with what each does
        for these findings (confirm, dismiss or later). The decision applies
        to the ticked ones; the user can untick a finding to leave it open
        (`unchanged` in `results`). Confirming an `uncertain` finding changes
        nothing, and cancelling or declining the form changes nothing. They
        must share case, target kind, field and verdict, confirming must do
        the same kind of thing for each (not a change for one and a removal
        for another), and no AI or proposed value may be too long to show in
        full; otherwise nothing is asked. Each is settled on its own: one
        that fails (e.g. the AI output changed) does not stop the
        others, see `results`. Needs what resolve_review_finding needs.
        """
        return await run(
            ctx, lambda db, p: resolve_review_findings(db, p, finding_ids, answer)
        )

    @mcp.tool(name="list_review_findings")
    async def _list_review_findings(
        ctx: Context,
        case_id: str,
        status: Literal["pending", "confirmed", "dismissed", "stale", "noted"]
        | None = None,
        document_id: int | None = None,
        target_kind: TargetKind | None = None,
        field: str | None = None,
        verdict: Literal["agree", "disagree", "uncertain"] | None = None,
        reviewer: Literal["agent", "verifier"] | None = None,
        cursor: str | None = None,
        limit: int = 30,
    ) -> FindingsPage:
        """Second opinions recorded on a case's AI output (yours, other agents'
        and the verifier's), newest first, one page at a time.

        Optional filters, combined with AND: `status` (`pending` = the user has
        not decided, `stale` = the AI output changed since, `noted` = an
        agreement), `document_id` (a document of this case), `target_kind`,
        `field` (as in review_output), `verdict` and `reviewer` (`agent` or
        `verifier`).

        Returns `findings`, `total` (matching the filters) and `next_cursor`:
        pass it as `cursor`, with the same filters, for the next page; null on
        the last. `limit` defaults to 30, at most 100. `pending_by_kind` counts
        the whole case's pending findings per target kind, ignoring filters and
        page: use it to decide what to read first."""
        return await run(
            ctx,
            lambda db, p: list_review_findings(
                db,
                p,
                case_id,
                status=ReviewFindingStatus(status) if status else None,
                document_id=document_id,
                target_kind=ReviewTargetKind(target_kind) if target_kind else None,
                field=field,
                verdict=ReviewVerdict(verdict) if verdict else None,
                reviewer=ReviewerKind(reviewer) if reviewer else None,
                cursor=cursor,
                limit=limit,
            ),
        )
