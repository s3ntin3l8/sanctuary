"""Second-opinion tools: record whether you agree with Sanctuary's AI output.

``review_output`` writes an ``AiReviewFinding`` (needs a read-write token and
edit rights on the target); ``list_review_findings`` reads them. A
disagreement is only a proposal: only the user resolves it, in the app or
through ``resolve_review_finding``, which asks the user in a form the MCP
client shows (elicitation) and applies only their answer. An agent cannot
confirm or dismiss on its own.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Elicit, ElicitationResult, Resolve
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.mcp.db import run
from app.mcp.principal import NOT_FOUND, McpPrincipal
from app.mcp.serializers import decode_cursor, encode_cursor, untrusted
from app.models.database import AiReviewFinding
from app.models.enums import (
    AuditEventType,
    ReviewerKind,
    ReviewFindingStatus,
    ReviewTargetKind,
    ReviewVerdict,
)
from app.services import ai_review_service, api_token_service, audit_service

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


class ResolveDecision(BaseModel):
    """The form the user answers (elicitation: primitive fields only)."""

    decision: Literal["confirm", "dismiss", "later"]


class ResolveOut(BaseModel):
    finding_id: int
    # What happened: the user's decision, or "unchanged" (later / declined).
    outcome: Literal["confirmed", "dismissed", "unchanged"]
    status: str


_SHORT = 300


def _short(value: Any) -> str:
    """A plain, bounded rendering for the form text (the user reads it)."""
    if value is None:
        return "—"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= _SHORT else text[: _SHORT - 1] + "…"


def _too_long(value: Any) -> bool:
    if value is None:
        return False
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return len(" ".join(text.split())) > _SHORT


def _resolvable(db: Session, p: McpPrincipal, finding_id: int) -> AiReviewFinding:
    """The pending finding this token may resolve; refused before anyone is asked."""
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
    if finding.status != ReviewFindingStatus.PENDING:
        raise ToolError(
            f"This finding is {finding.status.value}; only pending ones resolve."
        )
    return finding


def _question(db: Session, p: McpPrincipal, finding_id: int) -> str:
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
        + f": it {finding.verdict.value}s with Sanctuary's AI.",
        f"AI value: {_short(finding.ai_value)}",
    ]
    if finding.verdict == ReviewVerdict.DISAGREE:
        proposed = _short(finding.proposed_value)
        if view.duplicate_of_title:
            proposed = f"remove, a duplicate of {_short(view.duplicate_of_title)}"
        elif finding.field == "existence":
            # Only legal_cost has this field; say that confirming removes a row.
            proposed = (
                "remove from the ledger: not a cost"
                if finding.proposed_value is None
                else "remove from the ledger as a duplicate"
            )
        elif (
            finding.target_kind == ReviewTargetKind.LEGAL_COST
            and finding.field == "due_at"
            and finding.proposed_value is None
        ):
            proposed = "clear the due date"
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
    lines.append(
        "Confirm applies the proposed value; dismiss keeps the AI's; later leaves it open."
    )
    return "\n".join(lines)


async def _ask_user(finding_id: int, ctx: Context) -> Elicit[ResolveDecision]:
    """Check access, then ask the user (never the agent) what to do."""
    message = await run(ctx, lambda db, p: _question(db, p, finding_id))
    return Elicit(message, ResolveDecision)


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
        resolve_review_finding, which asks the user in a form; confirming
        applies `proposed_value`. Quote the passage you relied on in `cited_excerpt`;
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

        Sanctuary asks the user in a form your client shows (MCP elicitation):
        confirm applies the proposed value through the app's own service,
        dismiss keeps the AI's output, later leaves it open. You cannot answer
        for the user; offer this for each pending disagreement you think they
        should settle now. Needs a read-write token with edit access, and a
        client that supports form elicitation (otherwise it fails with a
        missing-capability error: the user can resolve it in the app).
        """
        return await run(
            ctx, lambda db, p: resolve_review_finding(db, p, finding_id, answer)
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
