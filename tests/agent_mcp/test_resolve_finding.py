"""resolve_review_finding: the user, asked through MCP elicitation, settles a finding.

Driven on the stateless 2026-07-28 protocol: the first call returns an
`input_required` result carrying the form; the retry carries the user's answer
and the sealed `requestState`.
"""

import json
from datetime import UTC, datetime

import pytest

from app.models.database import AiReviewFinding, AuditLog, Document
from app.models.enums import (
    ApiTokenAccess,
    AuditEventType,
    OriginatorType,
    ReviewerKind,
    ReviewFindingStatus,
    ReviewTargetKind,
    ReviewVerdict,
    SignificanceTier,
)
from app.services import ai_review_service

VERSION = "2026-07-28"
FORM = {"elicitation": {"form": {}}}


class ModernCall:
    """A tools/call on protocol 2026-07-28 (per-request envelope, no session)."""

    def __init__(self, client, secret: str, capabilities=FORM):
        self.client = client
        self.secret = secret
        self.capabilities = capabilities
        self._id = 0

    def call(self, tool: str, arguments: dict, **retry):
        self._id += 1
        params = {
            "name": tool,
            "arguments": arguments,
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": VERSION,
                "io.modelcontextprotocol/clientCapabilities": self.capabilities,
            },
            **retry,
        }
        resp = self.client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {self.secret}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "mcp-protocol-version": VERSION,
                "mcp-method": "tools/call",
                "mcp-name": tool,
            },
            content=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": self._id,
                    "method": "tools/call",
                    "params": params,
                }
            ),
        )
        # A refused envelope (bad state, missing capability) is a JSON-RPC
        # error with HTTP 400; a tool error is a 200 with isError.
        assert resp.status_code in (200, 400), resp.text
        return resp.json()


def _answer(first: dict, decision: str | None, *, action: str = "accept") -> dict:
    """The retry params answering the one question in ``first``."""
    result = first["result"]
    [key] = result["inputRequests"]
    response = {"action": action}
    if action == "accept":
        response["content"] = {"decision": decision}
    return {"inputResponses": {key: response}, "requestState": result["requestState"]}


def _text(body: dict) -> str:
    return body["result"]["content"][0]["text"]


@pytest.fixture
def finding(db_session, alice, make_case):
    make_case("A-1", alice.id)
    doc = Document(
        title="Beschluss",
        content="Frist zur Stellungnahme: zwei Wochen.",
        case_id="A-1",
        owner_id=alice.id,
        originator_type=OriginatorType.COURT,
        significance_tier=SignificanceTier.INFORMATIONAL,
        issued_date=datetime(2026, 3, 1, tzinfo=UTC),
    )
    db_session.add(doc)
    db_session.commit()
    target = ai_review_service.resolve_target(
        db_session,
        ReviewTargetKind.DOCUMENT_FIELD,
        document_id=doc.id,
        field="significance_tier",
    )
    f = ai_review_service.record_finding(
        db_session,
        target,
        reviewer_kind=ReviewerKind.VERIFIER,
        agent_token_id=None,
        verdict=ReviewVerdict.DISAGREE,
        rationale="The order sets a two-week deadline.",
        proposed_value="critical",
        can_edit_case=lambda _c: True,
    )
    db_session.commit()
    return f


def _status(db_session, finding_id: int) -> ReviewFindingStatus:
    db_session.expire_all()
    return db_session.get(AiReviewFinding, finding_id).status


def test_the_user_confirms_and_the_value_is_applied(
    mcp_client, make_token, alice, finding, db_session
):
    session = ModernCall(
        mcp_client, make_token(alice, access=ApiTokenAccess.READ_WRITE)
    )
    first = session.call("resolve_review_finding", {"finding_id": finding.id})
    result = first["result"]
    assert result["resultType"] == "input_required"
    [request] = result["inputRequests"].values()
    assert request["method"] == "elicitation/create"
    message = request["params"]["message"]
    assert "critical" in message and "two-week deadline" in message

    done = session.call(
        "resolve_review_finding",
        {"finding_id": finding.id},
        **_answer(first, "confirm"),
    )
    assert done["result"]["structuredContent"]["outcome"] == "confirmed"
    assert _status(db_session, finding.id) == ReviewFindingStatus.CONFIRMED
    doc = db_session.get(Document, finding.document_id)
    assert doc.significance_tier == SignificanceTier.CRITICAL
    audit = (
        db_session.query(AuditLog)
        .filter(AuditLog.event_type == AuditEventType.MCP_WRITE)
        .one()
    )
    assert audit.payload["tool"] == "resolve_review_finding"
    assert audit.payload["decision"] == "confirm"
    assert audit.payload["via"] == "elicitation"
    assert audit.target_id == str(finding.id)


def test_dismiss_keeps_the_ai_value(mcp_client, make_token, alice, finding, db_session):
    session = ModernCall(
        mcp_client, make_token(alice, access=ApiTokenAccess.READ_WRITE)
    )
    first = session.call("resolve_review_finding", {"finding_id": finding.id})
    done = session.call(
        "resolve_review_finding",
        {"finding_id": finding.id},
        **_answer(first, "dismiss"),
    )
    assert done["result"]["structuredContent"]["outcome"] == "dismissed"
    assert _status(db_session, finding.id) == ReviewFindingStatus.DISMISSED
    doc = db_session.get(Document, finding.document_id)
    assert doc.significance_tier == SignificanceTier.INFORMATIONAL


@pytest.mark.parametrize(
    ("decision", "action"), [("later", "accept"), (None, "decline"), (None, "cancel")]
)
def test_later_or_a_declined_form_changes_nothing(
    mcp_client, make_token, alice, finding, db_session, decision, action
):
    session = ModernCall(
        mcp_client, make_token(alice, access=ApiTokenAccess.READ_WRITE)
    )
    first = session.call("resolve_review_finding", {"finding_id": finding.id})
    done = session.call(
        "resolve_review_finding",
        {"finding_id": finding.id},
        **_answer(first, decision, action=action),
    )
    assert done["result"]["structuredContent"]["outcome"] == "unchanged"
    assert _status(db_session, finding.id) == ReviewFindingStatus.PENDING


def test_refused_before_anyone_is_asked(
    mcp_client, make_token, make_case, alice, finding, db_session
):
    read_only = ModernCall(mcp_client, make_token(alice))
    body = read_only.call("resolve_review_finding", {"finding_id": finding.id})
    assert body["result"].get("resultType") != "input_required"
    assert body["result"]["isError"] and "read-only" in _text(body)

    make_case("A-2", alice.id)
    other_case = ModernCall(
        mcp_client,
        make_token(
            alice, access=ApiTokenAccess.READ_WRITE, all_cases=False, case_ids=["A-2"]
        ),
    )
    body = other_case.call("resolve_review_finding", {"finding_id": finding.id})
    assert body["result"].get("resultType") != "input_required"
    assert body["result"]["isError"]

    finding.status = ReviewFindingStatus.DISMISSED
    db_session.commit()
    writer = ModernCall(mcp_client, make_token(alice, access=ApiTokenAccess.READ_WRITE))
    body = writer.call("resolve_review_finding", {"finding_id": finding.id})
    assert body["result"].get("resultType") != "input_required"
    assert body["result"]["isError"] and "only pending" in _text(body)


def test_a_forged_or_borrowed_request_state_is_rejected(
    mcp_client, make_token, alice, finding, db_session
):
    session = ModernCall(
        mcp_client, make_token(alice, access=ApiTokenAccess.READ_WRITE)
    )
    first = session.call("resolve_review_finding", {"finding_id": finding.id})
    retry = _answer(first, "confirm")

    tampered = dict(retry, requestState=retry["requestState"][:-4] + "AAAA")
    body = session.call(
        "resolve_review_finding", {"finding_id": finding.id}, **tampered
    )
    assert "error" in body or body["result"].get("isError")

    other = ModernCall(mcp_client, make_token(alice, access=ApiTokenAccess.READ_WRITE))
    body = other.call("resolve_review_finding", {"finding_id": finding.id}, **retry)
    assert "error" in body or body["result"].get("isError")

    assert _status(db_session, finding.id) == ReviewFindingStatus.PENDING


def test_an_answer_without_the_question_being_asked_does_nothing(
    mcp_client, make_token, alice, finding, db_session
):
    """A client cannot skip the form by sending an answer with no sealed state."""
    session = ModernCall(
        mcp_client, make_token(alice, access=ApiTokenAccess.READ_WRITE)
    )
    first = session.call("resolve_review_finding", {"finding_id": finding.id})
    [key] = first["result"]["inputRequests"]
    body = session.call(
        "resolve_review_finding",
        {"finding_id": finding.id},
        inputResponses={key: {"action": "accept", "content": {"decision": "confirm"}}},
    )
    assert body["result"].get("resultType") == "input_required" or "error" in body
    assert _status(db_session, finding.id) == ReviewFindingStatus.PENDING


def test_a_client_without_form_elicitation_gets_a_capability_error(
    mcp_client, make_token, alice, finding, db_session
):
    session = ModernCall(
        mcp_client, make_token(alice, access=ApiTokenAccess.READ_WRITE), capabilities={}
    )
    body = session.call("resolve_review_finding", {"finding_id": finding.id})
    assert body["error"]["data"]["requiredCapabilities"] == {
        "elicitation": {"form": {}}
    }
    assert _status(db_session, finding.id) == ReviewFindingStatus.PENDING


def test_an_older_protocol_client_is_refused_and_nothing_changes(
    mcp_session, make_token, alice, finding, db_session
):
    """Before 2026-07-28 the question would be a mid-call request, which this
    stateless JSON transport has no channel for: the call fails cleanly."""
    session = mcp_session(make_token(alice, access=ApiTokenAccess.READ_WRITE))
    body = session.rpc(
        "tools/call",
        {"name": "resolve_review_finding", "arguments": {"finding_id": finding.id}},
    )
    assert "error" in body or body["result"].get("isError")
    assert _status(db_session, finding.id) == ReviewFindingStatus.PENDING


def test_an_answer_for_one_finding_cannot_resolve_another(
    mcp_client, make_token, alice, finding, db_session
):
    """The sealed state records the exact question asked; replayed on another
    finding the question differs, so the user is asked again."""
    target = ai_review_service.resolve_target(
        db_session,
        ReviewTargetKind.DOCUMENT_FIELD,
        document_id=finding.document_id,
        field="document_type",
    )
    other = ai_review_service.record_finding(
        db_session,
        target,
        reviewer_kind=ReviewerKind.VERIFIER,
        agent_token_id=None,
        verdict=ReviewVerdict.UNCERTAIN,
        rationale="Could be an order or a notice.",
        can_edit_case=lambda _c: True,
    )
    db_session.commit()
    session = ModernCall(
        mcp_client, make_token(alice, access=ApiTokenAccess.READ_WRITE)
    )
    first = session.call("resolve_review_finding", {"finding_id": finding.id})
    body = session.call(
        "resolve_review_finding", {"finding_id": other.id}, **_answer(first, "confirm")
    )
    assert "error" in body or body["result"].get("resultType") == "input_required"
    assert _status(db_session, other.id) == ReviewFindingStatus.PENDING
    assert _status(db_session, finding.id) == ReviewFindingStatus.PENDING


def test_state_sealed_before_a_key_rotation_still_opens(monkeypatch):
    """SECRETS_ENCRYPTION_KEY_PREVIOUS keeps an in-flight question answerable
    across a key rotation."""
    from cryptography.fernet import Fernet
    from mcp.server.request_state import AESGCMRequestStateCodec, InvalidRequestState

    from app import config
    from app.mcp import server

    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.setattr(config, "SECRETS_ENCRYPTION_KEY", old)
    monkeypatch.setattr(config, "SECRETS_ENCRYPTION_KEY_PREVIOUS", "")
    token = AESGCMRequestStateCodec(server._request_state_keys()).seal(b"answer")

    monkeypatch.setattr(config, "SECRETS_ENCRYPTION_KEY", new)
    monkeypatch.setattr(config, "SECRETS_ENCRYPTION_KEY_PREVIOUS", old)
    assert (
        AESGCMRequestStateCodec(server._request_state_keys()).unseal(token) == b"answer"
    )

    monkeypatch.setattr(config, "SECRETS_ENCRYPTION_KEY_PREVIOUS", "")
    with pytest.raises(InvalidRequestState):
        AESGCMRequestStateCodec(server._request_state_keys()).unseal(token)
