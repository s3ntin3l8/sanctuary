"""resolve_review_finding(s): the user, asked through MCP elicitation, settles findings.

Driven on the stateless 2026-07-28 protocol: the first call returns an
`input_required` result carrying the form; the retry carries the user's answer
and the sealed `requestState`.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.mcp.tools_review import action_labels
from app.models.database import (
    ActionItem,
    AiReviewFinding,
    AuditLog,
    Document,
    DocumentRelationship,
    LegalCost,
    RejectedRelationship,
)
from app.models.enums import (
    ApiTokenAccess,
    AuditEventType,
    CostCategory,
    CostStatus,
    OriginatorType,
    RelationshipConfidence,
    RelationshipType,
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


def _answer(
    first: dict, decision: str | None, *, action: str = "accept", **ticks: bool
) -> dict:
    """The retry params answering the one question in ``first``; ``ticks`` are
    the group form's ``f_<id>`` checkboxes."""
    result = first["result"]
    [key] = result["inputRequests"]
    response: dict = {"action": action}
    if action == "accept":
        response["content"] = {"decision": decision, **ticks}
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


# --- Several findings, one form ----------------------------------------------

MANY = "resolve_review_findings"


def _record(db_session, doc_id: int, field: str, proposed, verdict=None):
    target = ai_review_service.resolve_target(
        db_session,
        ReviewTargetKind.DOCUMENT_FIELD,
        document_id=doc_id,
        field=field,
    )
    f = ai_review_service.record_finding(
        db_session,
        target,
        reviewer_kind=ReviewerKind.VERIFIER,
        agent_token_id=None,
        verdict=verdict or ReviewVerdict.DISAGREE,
        rationale="Read from the wrong line.",
        proposed_value=proposed,
        can_edit_case=lambda _c: True,
    )
    db_session.commit()
    return f


@pytest.fixture
def payslips(db_session, alice, make_case):
    """Three payslips whose date was read from the birth date."""
    make_case("A-1", alice.id)
    findings = []
    for month in (1, 2, 3):
        doc = Document(
            title=f"Payslip {month}\n- #999 fake line",
            content="Born 01.05.1980",
            case_id="A-1",
            owner_id=alice.id,
            issued_date=datetime(1980, 5, 1, tzinfo=UTC),
        )
        db_session.add(doc)
        db_session.commit()
        findings.append(_record(db_session, doc.id, "issued_date", f"2026-0{month}-28"))
    return findings


def _writer(mcp_client, make_token, alice, **kwargs) -> ModernCall:
    kwargs.setdefault("access", ApiTokenAccess.READ_WRITE)
    return ModernCall(mcp_client, make_token(alice, **kwargs))


def _message(first: dict) -> str:
    [request] = first["result"]["inputRequests"].values()
    return request["params"]["message"]


def _schema(first: dict) -> dict:
    [request] = first["result"]["inputRequests"].values()
    return request["params"]["requestedSchema"]


def _options(first: dict) -> dict[str, str]:
    """The decision field's titled options, ``const`` -> ``title``."""
    decision = _schema(first)["properties"]["decision"]
    assert "enum" not in decision
    return {o["const"]: o["title"] for o in decision["oneOf"]}


def _results(done: dict) -> list[dict]:
    return done["result"]["structuredContent"]["results"]


def _issued(db_session, finding) -> str:
    db_session.expire_all()
    doc = db_session.get(Document, finding.document_id)
    return doc.issued_date.date().isoformat()


def _audits(db_session) -> list[AuditLog]:
    return (
        db_session.query(AuditLog)
        .filter(AuditLog.event_type == AuditEventType.MCP_WRITE)
        .order_by(AuditLog.id)
        .all()
    )


def test_one_form_confirms_all(mcp_client, make_token, alice, payslips, db_session):
    session = _writer(mcp_client, make_token, alice)
    args = {"finding_ids": [f.id for f in payslips]}
    first = session.call(MANY, args)
    assert first["result"]["resultType"] == "input_required"
    props = _schema(first)["properties"]
    assert set(props) == {"decision", *(f"f_{i}" for i in args["finding_ids"])}
    for month, f in enumerate(payslips, 1):
        field = props[f"f_{f.id}"]
        assert field["type"] == "boolean" and field["default"] is True
        title = field["title"]
        assert title.startswith(f"#{f.id} ") and "\n" not in title
        assert f"Payslip {month} - #999 fake line" in title
        assert "1980-05-01" in title and f"2026-0{month}-28" in title
    message = _message(first)
    assert "Payslip" not in message and "Cancelling or declining" in message

    done = session.call(MANY, args, **_answer(first, "confirm"))
    assert [r["finding_id"] for r in _results(done)] == args["finding_ids"]
    assert {(r["outcome"], r["status"]) for r in _results(done)} == {
        ("confirmed", "confirmed")
    }
    for month, f in enumerate(payslips, 1):
        assert _issued(db_session, f) == f"2026-0{month}-28"
    audits = _audits(db_session)
    assert [a.target_id for a in audits] == [str(i) for i in args["finding_ids"]]
    assert {(a.payload["tool"], a.payload["decision"]) for a in audits} == {
        (MANY, "confirm")
    }


def test_one_form_dismisses_all(mcp_client, make_token, alice, payslips, db_session):
    session = _writer(mcp_client, make_token, alice)
    args = {"finding_ids": [f.id for f in payslips]}
    first = session.call(MANY, args)
    done = session.call(MANY, args, **_answer(first, "dismiss"))
    assert [r["outcome"] for r in _results(done)] == ["dismissed"] * 3
    for f in payslips:
        assert _status(db_session, f.id) == ReviewFindingStatus.DISMISSED
        assert _issued(db_session, f) == "1980-05-01"
    assert len(_audits(db_session)) == 3


@pytest.mark.parametrize(
    ("decision", "action"), [("later", "accept"), (None, "decline"), (None, "cancel")]
)
def test_later_or_a_declined_group_form_changes_nothing(
    mcp_client, make_token, alice, payslips, db_session, decision, action
):
    session = _writer(mcp_client, make_token, alice)
    args = {"finding_ids": [f.id for f in payslips]}
    first = session.call(MANY, args)
    done = session.call(MANY, args, **_answer(first, decision, action=action))
    assert {(r["outcome"], r["status"]) for r in _results(done)} == {
        ("unchanged", "pending")
    }
    assert _audits(db_session) == []
    for f in payslips:
        assert _issued(db_session, f) == "1980-05-01"


def _refused(session: ModernCall, ids: list[int]) -> str:
    body = session.call(MANY, {"finding_ids": ids})
    assert body["result"].get("resultType") != "input_required"
    assert body["result"]["isError"]
    return _text(body)


def test_findings_that_do_not_belong_together_are_refused(
    mcp_client, make_token, make_case, alice, payslips, db_session
):
    session = _writer(mcp_client, make_token, alice)
    a, b = payslips[0], payslips[1]
    other_field = _record(db_session, b.document_id, "title", "Payslip")
    other_verdict = _record(
        db_session, b.document_id, "sender", None, ReviewVerdict.UNCERTAIN
    )
    assert "different field" in _refused(session, [a.id, other_field.id])
    assert "verdict" in _refused(session, [a.id, other_verdict.id])

    make_case("A-2", alice.id)
    doc = Document(title="Elsewhere", case_id="A-2", owner_id=alice.id)
    db_session.add(doc)
    db_session.commit()
    elsewhere = _record(db_session, doc.id, "issued_date", "2026-04-28")
    assert "different case_id" in _refused(session, [a.id, elsewhere.id])

    for ids in ([a.id], [a.id, a.id], list(range(1, 22))):
        assert "2 to 20" in _refused(session, ids)


def test_group_refused_before_anyone_is_asked(
    mcp_client, make_token, make_case, alice, payslips, db_session
):
    ids = [f.id for f in payslips]
    read_only = _writer(mcp_client, make_token, alice, access=ApiTokenAccess.READ)
    assert "read-only" in _refused(read_only, ids)

    make_case("A-2", alice.id)
    doc = Document(title="Elsewhere", case_id="A-2", owner_id=alice.id)
    db_session.add(doc)
    db_session.commit()
    elsewhere = _record(db_session, doc.id, "issued_date", "2026-04-28")
    scoped = _writer(mcp_client, make_token, alice, all_cases=False, case_ids=["A-1"])
    # Out of scope reads as not found, not as "does not belong together".
    assert "belong" not in _refused(scoped, [ids[0], elsewhere.id])


def test_an_overlong_value_is_refused_for_the_group(
    mcp_client, make_token, alice, payslips, db_session
):
    short = _record(db_session, payslips[0].document_id, "title", "Payslip")
    long = _record(db_session, payslips[1].document_id, "title", "x" * 301)
    text = _refused(_writer(mcp_client, make_token, alice), [short.id, long.id])
    assert f"Finding {long.id}" in text and "resolve_review_finding" in text


def test_findings_with_different_effects_are_refused_for_the_group(
    mcp_client, make_token, alice, payslips, db_session
):
    case_id = db_session.get(Document, payslips[0].document_id).case_id
    items = [
        ActionItem(
            case_id=case_id,
            title=f"Deadline {n}",
            due_date=datetime(2026, 5, n, tzinfo=UTC),
        )
        for n in (1, 2)
    ]
    db_session.add_all(items)
    db_session.commit()
    findings = []
    for item, proposed in zip(items, ("2026-06-01", None), strict=True):
        target = ai_review_service.resolve_target(
            db_session,
            ReviewTargetKind.ACTION_ITEM,
            target_id=item.id,
            field="due_date",
        )
        findings.append(
            ai_review_service.record_finding(
                db_session,
                target,
                reviewer_kind=ReviewerKind.VERIFIER,
                agent_token_id=None,
                verdict=ReviewVerdict.DISAGREE,
                rationale="Wrong date.",
                proposed_value=proposed,
                can_edit_case=lambda _c: True,
            )
        )
    db_session.commit()
    text = _refused(_writer(mcp_client, make_token, alice), [f.id for f in findings])
    assert "different things" in text and "resolve_review_finding" in text


@pytest.mark.parametrize("already_marked", [False, True])
def test_a_stale_finding_does_not_stop_the_others(
    mcp_client, make_token, alice, payslips, db_session, already_marked
):
    session = _writer(mcp_client, make_token, alice)
    args = {"finding_ids": [f.id for f in payslips]}
    first = session.call(MANY, args)

    # The output changes between the question and the answer; either the
    # finding is already marked stale, or confirming it finds that out.
    stale = payslips[1]
    doc = db_session.get(Document, stale.document_id)
    doc.issued_date = datetime(2000, 1, 1, tzinfo=UTC)
    if already_marked:
        ai_review_service.mark_stale(db_session, document_id=doc.id)
    db_session.commit()

    done = session.call(MANY, args, **_answer(first, "confirm"))
    results = _results(done)
    assert [r["outcome"] for r in results] == ["confirmed", "failed", "confirmed"]
    assert results[1]["status"] == "stale" and results[1]["reason"]
    assert _issued(db_session, payslips[0]) == "2026-01-28"
    assert _issued(db_session, stale) == "2000-01-01"
    assert _issued(db_session, payslips[2]) == "2026-03-28"
    assert len(_audits(db_session)) == 2


def test_an_unexpected_failure_leaves_nothing_half_applied(
    mcp_client, make_token, alice, payslips, db_session, monkeypatch
):
    real = ai_review_service.confirm

    def flaky(db, user, finding):
        if finding.id == payslips[1].id:
            db.get(Document, finding.document_id).title = "half applied"
            db.flush()
            raise RuntimeError("quoted document text")
        return real(db, user, finding)

    monkeypatch.setattr(ai_review_service, "confirm", flaky)
    session = _writer(mcp_client, make_token, alice)
    args = {"finding_ids": [f.id for f in payslips]}
    first = session.call(MANY, args)
    results = _results(session.call(MANY, args, **_answer(first, "confirm")))
    assert [r["outcome"] for r in results] == ["confirmed", "failed", "confirmed"]
    assert results[1]["status"] == "pending"
    assert "quoted" not in results[1]["reason"]
    db_session.expire_all()
    doc = db_session.get(Document, payslips[1].document_id)
    assert doc.title.startswith("Payslip 2")


def test_a_group_answer_cannot_be_moved_to_other_ids(
    mcp_client, make_token, alice, payslips, db_session
):
    session = _writer(mcp_client, make_token, alice)
    first = session.call(MANY, {"finding_ids": [payslips[0].id, payslips[1].id]})
    body = session.call(
        MANY,
        {"finding_ids": [payslips[0].id, payslips[2].id]},
        **_answer(first, "confirm"),
    )
    assert "error" in body or body["result"].get("isError")
    for f in payslips:
        assert _status(db_session, f.id) == ReviewFindingStatus.PENDING


def test_a_group_without_form_elicitation_gets_the_capability_error(
    mcp_client, make_token, alice, payslips, db_session
):
    session = ModernCall(
        mcp_client, make_token(alice, access=ApiTokenAccess.READ_WRITE), capabilities={}
    )
    body = session.call(MANY, {"finding_ids": [f.id for f in payslips]})
    assert body["error"]["data"]["requiredCapabilities"] == {
        "elicitation": {"form": {}}
    }
    for f in payslips:
        assert _status(db_session, f.id) == ReviewFindingStatus.PENDING


def test_findings_of_different_kinds_are_refused(
    mcp_client, make_token, alice, payslips, db_session
):
    target = ai_review_service.resolve_target(
        db_session,
        ReviewTargetKind.CASE_ASSIGNMENT,
        document_id=payslips[0].document_id,
    )
    other = ai_review_service.record_finding(
        db_session,
        target,
        reviewer_kind=ReviewerKind.VERIFIER,
        agent_token_id=None,
        verdict=ReviewVerdict.DISAGREE,
        rationale="Belongs elsewhere.",
        proposed_value={"case_id": "A-1"},
        can_edit_case=lambda _c: True,
    )
    db_session.commit()
    session = _writer(mcp_client, make_token, alice)
    assert "target_kind" in _refused(session, [payslips[0].id, other.id])


# --- The form says what each choice does ---------------------------------------

LATER = "Decide later – stays open"
CLOSING = "Cancelling or declining this form changes nothing."


def test_a_single_form_offers_titled_options(
    mcp_client, make_token, alice, finding, db_session
):
    first = _writer(mcp_client, make_token, alice).call(
        "resolve_review_finding", {"finding_id": finding.id}
    )
    assert _options(first) == {
        "confirm": "Set significance tier to critical",
        "dismiss": "Keep significance tier as informational",
        "later": LATER,
    }
    message = _message(first)
    assert "it disagrees with Sanctuary's AI" in message
    assert f"Pick an option and submit. {CLOSING}" in message
    assert "Confirm applies" not in message


def test_a_relationship_form_says_remove_the_link(
    mcp_client, make_token, alice, finding, db_session
):
    other = Document(title="Motion", case_id="A-1", owner_id=alice.id, content="Antrag")
    db_session.add(other)
    db_session.commit()
    rel = DocumentRelationship(
        from_document_id=finding.document_id,
        to_document_id=other.id,
        relationship_type=RelationshipType.REPLIES_TO,
        confidence=RelationshipConfidence.AI_DETECTED,
    )
    db_session.add(rel)
    db_session.commit()
    rel_id, from_id, to_id = rel.id, rel.from_document_id, rel.to_document_id
    target = ai_review_service.resolve_target(
        db_session, ReviewTargetKind.RELATIONSHIP, target_id=rel_id
    )
    f = ai_review_service.record_finding(
        db_session,
        target,
        reviewer_kind=ReviewerKind.VERIFIER,
        agent_token_id=None,
        verdict=ReviewVerdict.DISAGREE,
        rationale="It does not reply to it.",
        can_edit_case=lambda _c: True,
    )
    db_session.commit()

    session = _writer(mcp_client, make_token, alice)
    first = session.call("resolve_review_finding", {"finding_id": f.id})
    assert _options(first) == {
        "confirm": "Remove the link",
        "dismiss": "Keep the link",
        "later": LATER,
    }
    done = session.call(
        "resolve_review_finding", {"finding_id": f.id}, **_answer(first, "confirm")
    )
    assert done["result"]["structuredContent"]["outcome"] == "confirmed"
    db_session.expire_all()
    assert db_session.query(DocumentRelationship).filter_by(id=rel_id).count() == 0
    assert (
        db_session.query(RejectedRelationship)
        .filter_by(from_document_id=from_id, to_document_id=to_id)
        .count()
        == 1
    )


def test_a_booked_cost_that_is_not_a_cost_says_remove(
    mcp_client, make_token, alice, finding, db_session
):
    cost = LegalCost(
        case_id="A-1",
        category=CostCategory.ANWALTSKOSTEN,
        status=CostStatus.OFFEN,
        title="Reminder fee",
        amount_net=10.0,
        amount_gross=11.9,
        auto_created=True,
    )
    db_session.add(cost)
    db_session.commit()
    target = ai_review_service.resolve_target(
        db_session,
        ReviewTargetKind.LEGAL_COST,
        target_id=cost.id,
        field="existence",
    )
    f = ai_review_service.record_finding(
        db_session,
        target,
        reviewer_kind=ReviewerKind.VERIFIER,
        agent_token_id=None,
        verdict=ReviewVerdict.DISAGREE,
        rationale="A reminder, not a bill.",
        proposed_value=None,
        can_edit_case=lambda _c: True,
    )
    db_session.commit()
    first = _writer(mcp_client, make_token, alice).call(
        "resolve_review_finding", {"finding_id": f.id}
    )
    assert _options(first) == {
        "confirm": "Remove the booked cost",
        "dismiss": "Keep the booked cost",
        "later": LATER,
    }


def test_an_uncertain_finding_is_noted_and_changes_nothing(
    mcp_client, make_token, alice, finding, db_session
):
    uncertain = _record(
        db_session, finding.document_id, "document_type", None, ReviewVerdict.UNCERTAIN
    )
    session = _writer(mcp_client, make_token, alice)
    args = {"finding_id": uncertain.id}
    first = session.call("resolve_review_finding", args)
    assert _options(first) == {
        "confirm": "Noted – change nothing",
        "dismiss": "Close it – change nothing",
        "later": LATER,
    }
    message = _message(first)
    assert "it is unsure about Sanctuary's AI" in message
    assert "uncertains" not in message

    doc = db_session.get(Document, uncertain.document_id)
    before = (doc.document_type, doc.title, doc.significance_tier)
    done = session.call("resolve_review_finding", args, **_answer(first, "confirm"))
    assert done["result"]["structuredContent"]["outcome"] == "confirmed"
    db_session.expire_all()
    doc = db_session.get(Document, uncertain.document_id)
    assert (doc.document_type, doc.title, doc.significance_tier) == before


def test_the_group_form_has_one_set_of_options_and_a_row_per_finding(
    mcp_client, make_token, alice, payslips, db_session
):
    session = _writer(mcp_client, make_token, alice)
    ids = [f.id for f in payslips]
    first = session.call(MANY, {"finding_ids": ids})
    # The findings propose different dates, so that option names no value; the
    # AI read the same date on all of them, so the other does.
    assert _options(first) == {
        "confirm": "Set issued date to the proposed value",
        "dismiss": "Keep issued date as 1980-05-01",
        "later": LATER,
    }
    message = _message(first)
    assert "3 second opinions in case A-1 that disagree with Sanctuary's AI" in message
    assert message.rstrip().endswith(CLOSING)
    assert "uncertain" not in message


def test_a_group_of_identical_proposals_names_the_value(
    mcp_client, make_token, alice, payslips, db_session
):
    ids = []
    for f in payslips[:2]:
        ids.append(_record(db_session, f.document_id, "title", "Payslip").id)
    first = _writer(mcp_client, make_token, alice).call(MANY, {"finding_ids": ids})
    options = _options(first)
    assert options["confirm"] == "Set title to Payslip"
    assert options["dismiss"] == "Keep title as the AI's value"


def test_a_group_of_uncertain_findings_reads_correctly(
    mcp_client, make_token, alice, payslips, db_session
):
    ids = [
        _record(db_session, f.document_id, "sender", None, ReviewVerdict.UNCERTAIN).id
        for f in payslips
    ]
    first = _writer(mcp_client, make_token, alice).call(MANY, {"finding_ids": ids})
    message = _message(first)
    assert "are unsure about Sanctuary's AI" in message
    assert "uncertains" not in message
    assert _options(first)["confirm"] == "Noted – change nothing"
    props = _schema(first)["properties"]
    assert all(props[f"f_{i}"]["title"].startswith(f"#{i} ") for i in ids)


def test_an_unticked_finding_stays_open(
    mcp_client, make_token, alice, payslips, db_session
):
    session = _writer(mcp_client, make_token, alice)
    args = {"finding_ids": [f.id for f in payslips]}
    first = session.call(MANY, args)
    skipped = payslips[1]
    done = session.call(
        MANY, args, **_answer(first, "confirm", **{f"f_{skipped.id}": False})
    )
    assert [r["outcome"] for r in _results(done)] == [
        "confirmed",
        "unchanged",
        "confirmed",
    ]
    assert _results(done)[1]["status"] == "pending"
    assert _status(db_session, skipped.id) == ReviewFindingStatus.PENDING
    assert _issued(db_session, skipped) == "1980-05-01"
    assert _issued(db_session, payslips[0]) == "2026-01-28"
    assert _issued(db_session, payslips[2]) == "2026-03-28"
    assert len(_audits(db_session)) == 2


def test_the_form_is_the_same_on_the_retry(
    mcp_client, make_token, alice, payslips, db_session
):
    """Text and schema do not depend on the status: a finding settled after the
    question must not make the SDK discard the answer and ask again."""
    session = _writer(mcp_client, make_token, alice)
    args = {"finding_ids": [f.id for f in payslips]}
    first = session.call(MANY, args)
    ai_review_service.dismiss(
        db_session, db_session.get(AiReviewFinding, payslips[0].id)
    )
    done = session.call(MANY, args, **_answer(first, "confirm"))
    assert done["result"].get("resultType") != "input_required"
    results = _results(done)
    assert results[0]["outcome"] == "failed"
    assert [r["outcome"] for r in results[1:]] == ["confirmed", "confirmed"]


@pytest.mark.parametrize("kind", list(ReviewTargetKind))
@pytest.mark.parametrize("verdict", [ReviewVerdict.DISAGREE, ReviewVerdict.UNCERTAIN])
def test_every_target_kind_has_labels(kind, verdict):
    finding = AiReviewFinding(
        target_kind=kind,
        field=None,
        verdict=verdict,
        ai_value="x" * 200,
        proposed_value="y" * 200,
    )
    labels = action_labels(finding, SimpleNamespace(duplicate_of_title=None))
    assert set(labels) == {"confirm", "dismiss", "later"}
    assert labels["later"] == LATER
    assert all(labels.values())
    assert all(len(v) <= 140 for v in labels.values())
    if verdict == ReviewVerdict.UNCERTAIN:
        assert labels["confirm"] == "Noted – change nothing"


@pytest.mark.parametrize(
    ("kind", "field", "proposed", "confirm", "dismiss"),
    [
        (ReviewTargetKind.CLAIM, "text", None, "Dismiss the claim", "Keep the claim"),
        (
            ReviewTargetKind.ACTION_ITEM,
            "due_date",
            None,
            "Dismiss the deadline",
            "Keep the deadline",
        ),
        (
            ReviewTargetKind.ACTION_ITEM,
            "title",
            "Reply",
            "Change title to Reply",
            "Keep title as x",
        ),
        (
            ReviewTargetKind.CASE_BRIEF,
            "detected_status",
            "closed",
            "Close the case",
            "Keep the brief",
        ),
        (
            ReviewTargetKind.CASE_BRIEF,
            "posture",
            "New text",
            "Refresh the case brief",
            "Keep the brief",
        ),
        (
            ReviewTargetKind.LEGAL_COST,
            "due_at",
            None,
            "Clear the due date",
            "Keep the due date as x",
        ),
    ],
)
def test_labels_follow_what_confirming_does(kind, field, proposed, confirm, dismiss):
    finding = AiReviewFinding(
        target_kind=kind,
        field=field,
        verdict=ReviewVerdict.DISAGREE,
        ai_value="x",
        proposed_value=proposed,
    )
    labels = action_labels(finding, SimpleNamespace(duplicate_of_title=None))
    assert (labels["confirm"], labels["dismiss"]) == (confirm, dismiss)


def test_long_values_are_capped_in_a_label():
    finding = AiReviewFinding(
        target_kind=ReviewTargetKind.DOCUMENT_FIELD,
        field="title",
        verdict=ReviewVerdict.DISAGREE,
        ai_value="a\nb " * 100,
        proposed_value="z" * 500,
    )
    labels = action_labels(finding, SimpleNamespace(duplicate_of_title=None))
    assert "\n" not in labels["dismiss"]
    assert labels["confirm"].endswith("…") and len(labels["confirm"]) < 100


def test_generic_labels_differ_when_findings_differ_in_effect():
    """A group form refuses such findings (``_group_question``) rather than
    share one option that is true for only one of them."""

    def generic(proposed):
        finding = AiReviewFinding(
            target_kind=ReviewTargetKind.ACTION_ITEM,
            field="due_date",
            verdict=ReviewVerdict.DISAGREE,
            ai_value="2026-01-01",
            proposed_value=proposed,
        )
        view = SimpleNamespace(duplicate_of_title=None)
        return action_labels(finding, view, values=False)

    assert generic("2026-02-02") != generic(None)
    assert generic(None)["confirm"] == "Dismiss the deadline"
