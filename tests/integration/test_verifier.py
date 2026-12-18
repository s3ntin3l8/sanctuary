"""Opt-in verifier (#512): a second model checks the local AI's output.

The endpoint is a mocked Anthropic API: every httpx transport is replaced, so a
test that expects no egress can assert that not a single request was made.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.database import (
    AiReviewFinding,
    Case,
    Claim,
    ClaimEvidence,
    Document,
    User,
)
from app.models.enums import (
    CaseStatus,
    ClaimEvidenceRole,
    ClaimStatus,
    ClaimType,
    CostSignalType,
    DocumentType,
    Jurisdiction,
    OriginatorType,
    PipelineStage,
    RelationshipType,
    ReviewerKind,
    ReviewFindingStatus,
    ReviewTargetKind,
    ReviewVerdict,
    SignificanceTier,
)
from app.services import ai_config
from app.services.ai_config import VerifierSettings
from app.services.ai_provider import chat_provider
from app.services.intelligence import verifier
from app.services.pipeline_status import mark_completed

pytestmark = pytest.mark.integration

client = TestClient(app)

SECRET = "sk-ant-verifier-test-0123456789"  # pragma: allowlist secret
BASE = "https://api.anthropic.com"
MODEL = "claude-test-verifier"


_IDENTITY = ("target_kind", "target_id", "field")


class FakeAnthropic:
    """Answers httpx requests like the Anthropic API and records every one."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        # Verdicts by item identity (target_kind, target_id, field); the fake
        # turns them into the numbered answer the verifier asks for.
        self.findings: list[dict] = []
        # A numbered answer sent as it is, e.g. {"agreed": [1], "findings": []}.
        self.answer: dict | None = None
        self.raw: str | None = None
        # The message_delta's stop_reason / stop_details, when set.
        self.stop_reason: str | None = None
        self.stop_details: dict | None = None
        self.status = 200
        # The message batches API (``/v1/messages/batches``).
        self.batches: dict[str, dict] = {}
        self.ended = False
        self.result_type = "succeeded"  # succeeded | errored | expired | canceled
        self.reverse_results = False
        self.create_status = 200
        self.get_status = 200
        self.delete_status = 200

    def messages(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == "/v1/messages"]

    def batch_calls(self, method: str) -> list[httpx.Request]:
        return [
            r
            for r in self.requests
            if r.method == method and r.url.path.startswith("/v1/messages/batches")
        ]

    def answer_for(self, request: httpx.Request) -> dict:
        return self.answer_for_body(json.loads(request.content))

    def answer_for_body(self, body: dict) -> dict:
        if self.answer is not None:
            return self.answer
        prompt = body["messages"][0]["content"]
        prompt = prompt if isinstance(prompt, str) else prompt[0]["text"]
        offered = json.loads(
            prompt.split("<ai_extracted>")[1].split("</ai_extracted>")[0]
        )
        numbers = {
            (i["target_kind"], i["target_id"], i["field"]): i["n"] for i in offered
        }
        agreed: list[int] = []
        findings: list[dict] = []
        for f in self.findings:
            # An item that was never offered gets a number nobody was shown.
            n = numbers.get((f["target_kind"], f["target_id"], f["field"]), 999)
            if f["verdict"] == "agree":
                agreed.append(n)
                continue
            findings.append(
                {
                    "n": n,
                    **{k: v for k, v in f.items() if k not in _IDENTITY + ("verdict",)},
                    "verdict": f["verdict"],
                }
            )
        return {"agreed": agreed, "findings": findings}

    def _batch_result(self, entry: dict) -> dict:
        if self.result_type != "succeeded":
            result: dict = {"type": self.result_type}
            if self.result_type == "errored":
                result["error"] = {"type": "error", "error": {"type": "api_error"}}
            return {"custom_id": entry["custom_id"], "result": result}
        text = (
            self.raw
            if self.raw is not None
            else json.dumps(self.answer_for_body(entry["params"]))
        )
        message: dict = {
            "type": "message",
            "content": [{"type": "text", "text": text}],
            "stop_reason": self.stop_reason or "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 40},
        }
        if self.stop_details is not None:
            message["stop_details"] = self.stop_details
        return {
            "custom_id": entry["custom_id"],
            "result": {"type": "succeeded", "message": message},
        }

    def handle_batches(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split(
            "/"
        )  # "", v1, messages, batches, [id, [results]]
        if request.method == "POST":
            if self.create_status != 200:
                return httpx.Response(self.create_status, json={"type": "error"})
            batch_id = f"msgbatch_{len(self.batches) + 1}"
            self.batches[batch_id] = {
                "requests": json.loads(request.content)["requests"],
                "deleted": False,
            }
            return httpx.Response(200, json={"id": batch_id})
        batch = self.batches.get(parts[4]) if len(parts) > 4 else None
        if batch is None or batch["deleted"]:
            return httpx.Response(404, json={"type": "error"})
        if request.method == "DELETE":
            if self.delete_status != 200:
                return httpx.Response(self.delete_status, json={"type": "error"})
            batch["deleted"] = True
            return httpx.Response(
                200, json={"id": parts[4], "type": "message_batch_deleted"}
            )
        if self.get_status != 200:
            return httpx.Response(self.get_status, json={"type": "error"})
        if len(parts) > 5 and parts[5] == "results":
            entries = list(batch["requests"])
            if self.reverse_results:
                entries.reverse()
            body = "".join(json.dumps(self._batch_result(e)) + "\n" for e in entries)
            return httpx.Response(200, content=body.encode())
        return httpx.Response(
            200,
            json={
                "id": parts[4],
                "processing_status": "ended" if self.ended else "in_progress",
                "results_url": f"{BASE}/v1/messages/batches/{parts[4]}/results",
            },
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.startswith("/v1/messages/batches"):
            return self.handle_batches(request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"type": "model", "id": MODEL}]})
        if request.url.path == "/v1/messages":
            if self.status != 200:
                return httpx.Response(
                    self.status,
                    json={"type": "error", "error": {"type": "authentication_error"}},
                )
            text = (
                self.raw
                if self.raw is not None
                else json.dumps(self.answer_for(request))
            )
            events = [
                {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": 120, "output_tokens": 1}},
                },
                {"type": "content_block_delta", "delta": {"text": text}},
                {
                    "type": "message_delta",
                    "usage": {"output_tokens": 42},
                    "delta": {
                        k: v
                        for k, v in (
                            ("stop_reason", self.stop_reason),
                            ("stop_details", self.stop_details),
                        )
                        if v is not None
                    },
                },
                {"type": "message_stop"},
            ]
            body = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
            return httpx.Response(200, content=body.encode())
        return httpx.Response(404)


@pytest.fixture
def fake_api():
    fake = FakeAnthropic()

    def handle(_transport, request):
        return fake.handle(request)

    async def handle_async(_transport, request):
        return fake.handle(request)

    with (
        patch.object(httpx.HTTPTransport, "handle_request", handle),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle_async),
    ):
        yield fake


def _owner(db) -> User:
    return db.query(User).filter_by(email="admin@localhost").one()


def _configure(
    db,
    *,
    enabled=True,
    case_ids=("TEST-001",),
    all_cases=False,
    groups=None,
    batch=False,
):
    ai_config.save_instance(
        db,
        {
            "id": "inst_cloud",
            "label": "Anthropic",
            "base_url": BASE,
            "provider": "auto",
            "api_key": SECRET,
        },
    )
    ai_config.save_verifier_settings(
        db,
        VerifierSettings(
            enabled=enabled,
            instance_id="inst_cloud",
            model=MODEL,
            groups=tuple(groups or ai_config.VERIFIER_GROUPS),
            all_cases=all_cases,
            case_ids=tuple(case_ids),
            batch=batch,
        ),
    )


def _case(db, case_id: str) -> Case:
    case = Case(
        id=case_id,
        title=f"Case {case_id}",
        status=CaseStatus.INTAKE,
        jurisdiction=Jurisdiction.DE,
    )
    db.add(case)
    db.commit()
    return case


def _doc(db, case_id: str) -> Document:
    doc = Document(
        title="Beschluss",
        case_id=case_id,
        owner_id=_owner(db).id,
        originator_type=OriginatorType.COURT,
        sender="Amtsgericht Berlin",
        issued_date=datetime(2026, 3, 1, tzinfo=UTC),
        significance_tier=SignificanceTier.INFORMATIONAL,
        content="Der Antrag wird zurückgewiesen. Frist zur Stellungnahme: 2 Wochen.",
        ai_summary={
            "legal_significance": "Der Antrag wird zurückgewiesen.",
            "required_action": "Keine.",
            "financial_impact": "Keine.",
        },
        ai_summary_created_at=datetime(2026, 3, 2, tzinfo=UTC),
    )
    db.add(doc)
    db.commit()
    return doc


def _claim(db, doc: Document) -> Claim:
    claim = Claim(
        claim_text="Der Antrag wurde zurückgewiesen.",
        claim_type=ClaimType.PROCEDURAL,
        status=ClaimStatus.ASSERTED,
    )
    db.add(claim)
    db.flush()
    db.add(
        ClaimEvidence(
            claim_id=claim.id, document_id=doc.id, role=ClaimEvidenceRole.ASSERTS
        )
    )
    db.commit()
    return claim


def _run_claims(db, doc: Document) -> None:
    """CLAIMS for ``doc`` as the pipeline runs it, the queued verification inline."""
    from app.tasks.extract_claims import extract_claims_task
    from app.tasks.verify import verify_document_task

    mark_completed(doc.id, PipelineStage.ENRICH, db)
    with (
        patch("app.services.intelligence.claim_extractor.extract", return_value=None),
        patch("app.services.intelligence.orchestrator.trigger_case_brief_if_ready"),
        patch(
            "app.tasks.verify.verify_document_task.delay",
            side_effect=lambda doc_id: verify_document_task(doc_id),
        ),
    ):
        extract_claims_task(doc.id)


def _findings(db) -> list[AiReviewFinding]:
    db.expire_all()
    return db.query(AiReviewFinding).order_by(AiReviewFinding.id).all()


def _runs(tmp_data) -> list[dict]:
    path = tmp_data / "ai_debug" / "runs.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


# --- No egress unless switched on and in scope ------------------------------------


def test_off_by_default_makes_no_call(db_session, sample_case, fake_api):
    doc = _doc(db_session, sample_case.id)
    _run_claims(db_session, doc)
    assert fake_api.requests == []
    assert _findings(db_session) == []
    assert ai_config.get_verifier_settings(db_session).enabled is False


def test_switched_off_makes_no_call(db_session, sample_case, fake_api):
    _configure(db_session, enabled=False)
    doc = _doc(db_session, sample_case.id)
    _run_claims(db_session, doc)
    assert verifier.verify_document(db_session, doc.id).called is False
    assert fake_api.requests == []


def test_case_not_on_allowlist_makes_no_call(db_session, sample_case, fake_api):
    _configure(db_session, case_ids=("TEST-001",))
    other = _case(db_session, "OTHER-002")
    doc = _doc(db_session, other.id)
    _run_claims(db_session, doc)
    assert verifier.verify_document(db_session, doc.id).called is False
    assert fake_api.requests == []
    assert _findings(db_session) == []


def test_triage_document_makes_no_call_even_for_all_cases(db_session, fake_api):
    _configure(db_session, all_cases=True, case_ids=())
    doc = _doc(db_session, "_TRIAGE")
    assert verifier.verify_document(db_session, doc.id).called is False
    assert fake_api.requests == []


def test_unselected_groups_make_no_call(db_session, sample_case, fake_api):
    _configure(db_session, groups=("brief",))
    doc = _doc(db_session, sample_case.id)
    _run_claims(db_session, doc)
    assert fake_api.requests == []


# --- An allowlisted case ----------------------------------------------------------


def test_claims_in_allowlisted_case_records_verifier_findings(
    db_session, sample_case, fake_api, isolate_data_dir
):
    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    claim = _claim(db_session, doc)
    fake_api.findings = [
        {
            "target_kind": "document_field",
            "target_id": None,
            "field": "significance_tier",
            "verdict": "disagree",
            "proposed_value": "significant",
            "rationale": "A rejection with a deadline matters.",
            "cited_excerpt": "Der Antrag wird zurückgewiesen.",
        },
        {
            "target_kind": "claim",
            "target_id": claim.id,
            "field": "text",
            "verdict": "agree",
            "proposed_value": None,
            "rationale": "The decision says so.",
            "cited_excerpt": None,
        },
    ]
    chat_url, chat_key = chat_provider.base_url, chat_provider.api_key
    gate = MagicMock(side_effect=AssertionError("verifier took the model gate"))
    with patch("app.services.intelligence.verifier.model_gate", gate):
        _run_claims(db_session, doc)

    findings = _findings(db_session)
    assert {(f.target_kind, f.field) for f in findings} == {
        (ReviewTargetKind.DOCUMENT_FIELD, "significance_tier"),
        (ReviewTargetKind.CLAIM, "text"),
    }
    assert all(f.reviewer_kind == ReviewerKind.VERIFIER for f in findings)
    assert all(f.agent_token_id is None for f in findings)
    tier = next(f for f in findings if f.field == "significance_tier")
    assert tier.status == ReviewFindingStatus.PENDING
    assert tier.proposed_value == "significant"

    # The request went to the verifier's endpoint, with its model and key.
    (call,) = fake_api.messages()
    body = json.loads(call.content)
    assert body["model"] == MODEL
    assert call.headers["x-api-key"] == SECRET
    assert "Der Antrag wird zurückgewiesen" in body["messages"][0]["content"]

    run = [r for r in _runs(isolate_data_dir) if r["stage"] == "verifier"][-1]
    assert run["model"] == MODEL
    assert run["provider"] == "anthropic"
    assert run["external"] is True
    assert run["doc_id"] == doc.id and run["case_id"] == sample_case.id

    # The chat singleton was not reloaded or repointed; no model gate taken.
    assert (chat_provider.base_url, chat_provider.api_key) == (chat_url, chat_key)
    gate.assert_not_called()


def test_offered_items_only_and_bad_values_dropped(db_session, sample_case, fake_api):
    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    elsewhere = _doc(db_session, sample_case.id)
    foreign_claim = _claim(db_session, elsewhere)  # never shown for ``doc``
    fake_api.findings = [
        {
            "target_kind": "claim",
            "target_id": foreign_claim.id,
            "field": "status",
            "verdict": "disagree",
            "proposed_value": "refuted",
            "rationale": "Made up.",
            "cited_excerpt": None,
        },
        {
            "target_kind": "document_field",
            "target_id": None,
            "field": "document_type",
            "verdict": "disagree",
            "proposed_value": "not-a-type",
            "rationale": "Bad value.",
            "cited_excerpt": None,
        },
        {
            "target_kind": "summary",
            "target_id": None,
            "field": "required_action",
            "verdict": "disagree",
            "proposed_value": "Stellungnahme binnen 2 Wochen.",
            "rationale": "The order sets a deadline.",
            "cited_excerpt": "Frist zur Stellungnahme: 2 Wochen.",
        },
    ]
    result = verifier.verify_document(db_session, doc.id)
    assert result.called and result.recorded == 1 and result.dropped == 2
    (finding,) = _findings(db_session)
    assert finding.target_kind == ReviewTargetKind.SUMMARY
    assert finding.proposed_value == {
        "legal_significance": "Der Antrag wird zurückgewiesen.",
        "required_action": "Stellungnahme binnen 2 Wochen.",
        "financial_impact": "Keine.",
    }


def _numbers(fake_api, doc_items=None) -> dict[tuple, int]:
    """The number each offered item got in the latest request."""
    body = json.loads(fake_api.messages()[-1].content)
    prompt = body["messages"][0]["content"]
    prompt = prompt if isinstance(prompt, str) else prompt[0]["text"]
    items = json.loads(prompt.split("<ai_extracted>")[1].split("</ai_extracted>")[0])
    return {(i["target_kind"], i["target_id"], i["field"]): i["n"] for i in items}


def test_items_are_numbered_and_agreed_ones_stored_without_a_rationale(
    db_session, sample_case, fake_api
):
    _configure(db_session, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.answer = {"agreed": [], "findings": []}
    verifier.verify_document(db_session, doc.id)
    numbers = _numbers(fake_api)
    assert sorted(numbers.values()) == list(range(1, len(numbers) + 1))
    sender = numbers[("document_field", None, "sender")]
    title = numbers[("document_field", None, "title")]
    fake_api.answer = {
        "agreed": [sender],
        "findings": [
            {
                "n": title,
                "verdict": "disagree",
                "proposed_value": "Zurückweisungsbeschluss",
                "rationale": "Too vague.",
                "cited_excerpt": "Der Antrag wird zurückgewiesen.",
            }
        ],
    }
    result = verifier.verify_document(db_session, doc.id, force=True)
    assert result.recorded == 2 and result.dropped == 0
    by_field = {f.field: f for f in _findings(db_session)}
    agreed = by_field["sender"]
    assert agreed.verdict == ReviewVerdict.AGREE
    assert agreed.status == ReviewFindingStatus.NOTED
    assert agreed.rationale == verifier.NO_OBJECTION
    assert agreed.cited_excerpt is None
    disputed = by_field["title"]
    assert disputed.status == ReviewFindingStatus.PENDING
    assert disputed.proposed_value == "Zurückweisungsbeschluss"
    assert disputed.rationale == "Too vague."


def test_unknown_number_dropped_both_lists_is_a_finding_unlisted_is_left_out(
    db_session, sample_case, fake_api, caplog
):
    _configure(db_session, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.answer = {"agreed": [], "findings": []}
    verifier.verify_document(db_session, doc.id)
    numbers = _numbers(fake_api)
    total = len(numbers)
    sender = numbers[("document_field", None, "sender")]
    title = numbers[("document_field", None, "title")]
    fake_api.answer = {
        "agreed": [sender, title, total + 40],  # title is also a finding
        "findings": [
            {
                "n": title,
                "verdict": "uncertain",
                "proposed_value": None,
                "rationale": "The text does not say.",
                "cited_excerpt": None,
            },
            {
                "n": total + 41,
                "verdict": "disagree",
                "proposed_value": "x",
                "rationale": "Made up.",
                "cited_excerpt": None,
            },
        ],
    }
    with caplog.at_level(logging.INFO):
        result = verifier.verify_document(db_session, doc.id, force=True)
    # Two unknown numbers dropped; sender and title recorded; the rest left out.
    assert result.recorded == 2 and result.dropped == 2
    by_field = {f.field: f for f in _findings(db_session)}
    assert set(by_field) == {"sender", "title"}
    assert by_field["title"].verdict == ReviewVerdict.UNCERTAIN
    assert by_field["title"].status == ReviewFindingStatus.PENDING
    assert by_field["sender"].verdict == ReviewVerdict.AGREE
    assert f"left out {total - 2}" in caplog.text


def test_summary_with_one_disputed_and_two_agreed_bullets_is_one_finding(
    db_session, sample_case, fake_api
):
    _configure(db_session, groups=("summary",))
    doc = _doc(db_session, sample_case.id)
    fake_api.answer = {"agreed": [], "findings": []}
    verifier.verify_document(db_session, doc.id)
    numbers = _numbers(fake_api)
    fake_api.answer = {
        "agreed": [
            numbers[("summary", None, "legal_significance")],
            numbers[("summary", None, "financial_impact")],
        ],
        "findings": [
            {
                "n": numbers[("summary", None, "required_action")],
                "verdict": "disagree",
                "proposed_value": "Stellungnahme binnen 2 Wochen.",
                "rationale": "The order sets a deadline.",
                "cited_excerpt": "Frist zur Stellungnahme: 2 Wochen.",
            }
        ],
    }
    verifier.verify_document(db_session, doc.id, force=True)
    (finding,) = _findings(db_session)
    assert finding.target_kind == ReviewTargetKind.SUMMARY
    assert finding.verdict == ReviewVerdict.DISAGREE
    assert finding.proposed_value == {
        "legal_significance": "Der Antrag wird zurückgewiesen.",
        "required_action": "Stellungnahme binnen 2 Wochen.",
        "financial_impact": "Keine.",
    }
    assert finding.rationale == "required action: The order sets a deadline."


def test_summary_all_agreed_is_one_agreement(db_session, sample_case, fake_api):
    _configure(db_session, groups=("summary",))
    doc = _doc(db_session, sample_case.id)
    fake_api.answer = {"agreed": [1, 2, 3], "findings": []}
    verifier.verify_document(db_session, doc.id)
    (finding,) = _findings(db_session)
    assert finding.verdict == ReviewVerdict.AGREE
    assert finding.status == ReviewFindingStatus.NOTED
    assert finding.rationale == verifier.NO_OBJECTION


def test_all_agreed_brief_counts_as_checked(db_session, sample_case, fake_api):
    _configure(db_session, groups=("brief",))
    sample_case.ai_brief = {"posture": "Defensive.", "next_move": "Wait."}
    db_session.commit()
    assert verifier.brief_already_checked(db_session, sample_case.id) is False
    fake_api.answer = {"agreed": [1, 2], "findings": []}
    result = verifier.verify_case_brief(db_session, sample_case.id)
    assert result.recorded == 2
    assert {f.rationale for f in _findings(db_session)} == {verifier.NO_OBJECTION}
    assert verifier.brief_already_checked(db_session, sample_case.id) is True


def test_unusable_answer_records_nothing(db_session, sample_case, fake_api):
    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    fake_api.raw = "I cannot help with that."
    result = verifier.verify_document(db_session, doc.id)
    assert result.called and result.recorded == 0
    assert _findings(db_session) == []


def _verifier_runs(tmp_data, kind: str, scope_id) -> list[dict]:
    return [
        r
        for r in _runs(tmp_data)
        if r["stage"] == "verifier"
        and r["kind"] == kind
        and r["scope_id"] == str(scope_id)
    ]


def _fail_cases():
    valid = json.dumps({"agreed": [1], "findings": []})
    return [
        # The beginning is valid JSON: a repair would turn it into a shorter list.
        ("cut", valid[:-1], "max_tokens", None, "cut off at the output limit"),
        ("refused", "", "refusal", {"category": "cyber"}, "refused (cyber)"),
        ("invalid", "I cannot help with that.", None, None, "unusable answer"),
    ]


@pytest.mark.parametrize(
    ("raw", "stop", "details", "error"),
    [c[1:] for c in _fail_cases()],
    ids=[c[0] for c in _fail_cases()],
)
def test_a_failed_document_answer_is_one_error_row_and_no_finding(
    db_session, sample_case, fake_api, isolate_data_dir, raw, stop, details, error
):
    _configure(db_session, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.raw, fake_api.stop_reason, fake_api.stop_details = raw, stop, details
    result = verifier.verify_document(db_session, doc.id)
    assert result.called and result.failed and result.recorded == 0
    assert _findings(db_session) == []
    assert len(fake_api.messages()) == 1
    (run,) = _verifier_runs(isolate_data_dir, "doc", doc.id)
    assert run["status"] == "error" and run["error"] == error
    db_session.refresh(doc)
    assert "verified_request" not in (doc.meta or {})


@pytest.mark.parametrize(
    ("raw", "stop", "details", "error"),
    [c[1:] for c in _fail_cases()],
    ids=[c[0] for c in _fail_cases()],
)
def test_a_failed_brief_answer_is_one_error_row_and_reports_failure(
    db_session, sample_case, fake_api, isolate_data_dir, raw, stop, details, error
):
    from app.tasks.verify import _verify_case_brief

    _configure(db_session, groups=("brief",))
    sample_case.ai_brief = {"posture": "Defensive.", "next_move": "Wait."}
    db_session.commit()
    fake_api.raw, fake_api.stop_reason, fake_api.stop_details = raw, stop, details
    before = len(_verifier_runs(isolate_data_dir, "case", sample_case.id))
    assert _verify_case_brief(sample_case.id) == {
        "status": "failed",
        "case_id": sample_case.id,
    }
    assert _findings(db_session) == []
    assert len(fake_api.messages()) == 1
    runs = _verifier_runs(isolate_data_dir, "case", sample_case.id)
    assert len(runs) == before + 1
    assert runs[-1]["status"] == "error" and runs[-1]["error"] == error
    assert verifier.verify_case_brief(db_session, sample_case.id).failed


def test_a_complete_answer_still_works_with_a_stop_reason(
    db_session, sample_case, fake_api, isolate_data_dir
):
    _configure(db_session, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.stop_reason = "end_turn"
    result = verifier.verify_document(db_session, doc.id)
    assert not result.failed
    (run,) = _verifier_runs(isolate_data_dir, "doc", doc.id)
    assert run["status"] == "ok"


def _max_tokens(request: httpx.Request) -> int:
    return json.loads(request.content)["max_tokens"]


def test_anthropic_gets_32000_output_tokens(db_session, sample_case, fake_api):
    _configure(db_session, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    verifier.verify_document(db_session, doc.id)
    (request,) = fake_api.messages()
    assert _max_tokens(request) == 32000


def test_an_openai_compatible_endpoint_keeps_8192(db_session, sample_case, fake_api):
    from app.services.ai_provider import AIProvider, ProviderType

    _configure(db_session, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)

    async def openai(_self):
        return ProviderType.OPENAI

    with patch.object(AIProvider, "get_type", openai):
        verifier.verify_document(db_session, doc.id)
    (request,) = [r for r in fake_api.requests if r.url.path.endswith("/completions")]
    assert _max_tokens(request) == 8192


def test_repeated_agreement_is_one_row(db_session, sample_case, fake_api):
    _configure(db_session, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.findings = [
        {
            "target_kind": "document_field",
            "target_id": None,
            "field": "sender",
            "verdict": "agree",
            "proposed_value": None,
            "rationale": "Letterhead.",
            "cited_excerpt": None,
        }
    ]
    verifier.verify_document(db_session, doc.id)
    verifier.verify_document(db_session, doc.id, force=True)
    (finding,) = _findings(db_session)
    assert finding.verdict == ReviewVerdict.AGREE
    assert finding.status == ReviewFindingStatus.NOTED


def test_case_brief_is_verified(db_session, sample_case, fake_api):
    _configure(db_session, groups=("brief",))
    sample_case.ai_brief = {"posture": "Defensive.", "next_move": "Wait."}
    db_session.commit()
    fake_api.findings = [
        {
            "target_kind": "case_brief",
            "target_id": None,
            "field": "next_move",
            "verdict": "disagree",
            "proposed_value": "Reply within two weeks.",
            "rationale": "The court set a deadline.",
            "cited_excerpt": None,
        }
    ]
    result = verifier.verify_case_brief(db_session, sample_case.id)
    assert result.recorded == 1
    (finding,) = _findings(db_session)
    assert finding.target_kind == ReviewTargetKind.CASE_BRIEF
    assert finding.document_id is None and finding.case_id == sample_case.id


# --- The API key stays secret -----------------------------------------------------


def test_api_key_never_returned_or_logged(
    db_session, sample_case, fake_api, isolate_data_dir, caplog
):
    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    fake_api.status = 401
    with caplog.at_level(logging.DEBUG):
        result = verifier.verify_document(db_session, doc.id)
    assert result.called and result.recorded == 0
    assert SECRET not in caplog.text
    assert SECRET not in (isolate_data_dir / "ai_debug" / "runs.jsonl").read_text()
    for url in ("/api/v1/settings/ai/verifier", "/api/v1/settings/ai"):
        response = client.get(url)
        assert response.status_code == 200
        assert SECRET not in response.text


# --- Renaming keeps the allowlist ------------------------------------------------


def test_renaming_an_allowlisted_case_keeps_it_allowlisted(db_session, sample_case):
    from app.services.merge_service import rename_case

    _configure(db_session, case_ids=("TEST-001",))
    rename_case(db_session, "TEST-001", "TEST-009")
    db_session.expire_all()
    assert ai_config.get_verifier_settings(db_session).case_ids == ("TEST-009",)
    assert ai_config.verifier_for_case(db_session, "TEST-009") is not None
    assert ai_config.verifier_for_case(db_session, "TEST-001") is None


# --- Settings API -----------------------------------------------------------------


def test_settings_roundtrip_and_validation(db_session, sample_case):
    ai_config.save_instance(
        db_session,
        {"id": "inst_cloud", "label": "Anthropic", "base_url": BASE, "api_key": SECRET},
    )
    view = client.get("/api/v1/settings/ai/verifier").json()
    assert view["enabled"] is False and view["instance_id"] is None

    incomplete = client.put(
        "/api/v1/settings/ai/verifier",
        json={"enabled": True, "instance_id": "inst_cloud", "model": MODEL},
    )
    assert incomplete.status_code == 422
    assert incomplete.json()["code"] == "verifier_incomplete"

    unknown = client.put(
        "/api/v1/settings/ai/verifier",
        json={"enabled": False, "case_ids": ["NOPE-1"]},
    )
    assert unknown.json()["code"] == "unknown_case"

    ok = client.put(
        "/api/v1/settings/ai/verifier",
        json={
            "enabled": True,
            "instance_id": "inst_cloud",
            "model": MODEL,
            "groups": ["claims", "brief", "claims"],
            "case_ids": [" TEST-001 "],
        },
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["groups"] == ["claims", "brief"]
    assert body["case_ids"] == ["TEST-001"]
    assert body["is_external"] is True
    assert body["endpoint_label"] == "Anthropic"
    assert SECRET not in ok.text

    # The endpoint the verifier uses cannot be removed from under it.
    assert client.delete("/api/v1/settings/ai/instances/inst_cloud").status_code == 409


# --- Verify on demand -------------------------------------------------------------


def test_verify_routes_follow_the_scope(db_session, sample_case):
    doc = _doc(db_session, sample_case.id)
    status = client.get(f"/api/v1/documents/{doc.id}/verifier").json()
    assert status == {"available": False, "model": None}
    with patch("app.tasks.dispatch.dispatch_task") as dispatch:
        refused = client.post(f"/api/v1/documents/{doc.id}/verify")
        assert refused.status_code == 409
        assert refused.json()["code"] == "verifier_unavailable"
        dispatch.assert_not_called()

        _configure(db_session)
        assert client.get(f"/api/v1/documents/{doc.id}/verifier").json() == {
            "available": True,
            "model": MODEL,
        }
        assert client.get(f"/api/v1/cases/{sample_case.id}/verifier").json() == {
            "available": True,
            "model": MODEL,
        }
        assert client.post(f"/api/v1/documents/{doc.id}/verify").status_code == 202
        assert client.post(f"/api/v1/cases/{sample_case.id}/verify").status_code == 202
        assert dispatch.call_count == 2


def test_merging_an_allowlisted_case_does_not_widen_the_scope(db_session, sample_case):
    from app.services.merge_service import merge_cases

    _case(db_session, "OTHER-002")
    _configure(db_session, case_ids=("TEST-001",))
    merge_cases(db_session, "TEST-001", "OTHER-002")
    db_session.expire_all()
    assert ai_config.get_verifier_settings(db_session).case_ids == ()
    assert ai_config.verifier_for_case(db_session, "OTHER-002") is None


@pytest.mark.parametrize("method", ["delete_and_revert", "purge"])
def test_deleting_an_allowlisted_case_takes_it_off_the_list(
    db_session, sample_case, method
):
    from app.services.case_service import CaseService

    _configure(db_session, case_ids=("TEST-001",))
    getattr(CaseService(db_session), method)("TEST-001")
    db_session.expire_all()
    assert ai_config.get_verifier_settings(db_session).case_ids == ()


def test_edges_into_another_case_are_not_sent(db_session, sample_case, fake_api):
    from app.models.database import DocumentRelationship
    from app.models.enums import RelationshipConfidence, RelationshipType

    _configure(db_session, groups=("relationships",))
    doc = _doc(db_session, sample_case.id)
    other = _case(db_session, "OTHER-002")
    foreign = _doc(db_session, other.id)
    foreign.title = "Geheimes Gutachten"
    db_session.add(
        DocumentRelationship(
            from_document_id=doc.id,
            to_document_id=foreign.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.AI_DETECTED,
        )
    )
    db_session.commit()
    assert verifier.verify_document(db_session, doc.id).called is False
    assert fake_api.requests == []


def test_graded_fields_are_offered_and_setter_marked_ones_are_not(
    db_session, sample_case
):
    """A high/medium/low grade is the AI's (or an extractor's) own confidence and
    must be checked; only a mark naming another setter keeps a field back."""
    doc = _doc(db_session, sample_case.id)
    doc.extraction_confidence = {
        "title": "high",
        "issued_date": "medium",
        "sender": "user_set",
        "received_date": "bea_manifest",
        "az_court": "email_header",
        "internal_id": "inherited",
    }
    db_session.commit()
    offer = verifier._Offer()
    verifier._offer_document_fields(db_session, doc, offer)
    offered = {item["field"] for item in offer.items}
    assert {"title", "issued_date", "significance_tier", "document_type"} <= offered
    assert not offered & {"sender", "received_date", "az_court", "internal_id"}


# --- Debug dumps follow the opt-in capture switch ----------------------------------


def test_prompt_dump_only_with_capture_and_encrypted(
    db_session, sample_case, fake_api, isolate_data_dir
):
    from app.services import ai_debug_store
    from app.services.user_settings_service import set_ai_debug_capture

    _configure(db_session, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    dump = isolate_data_dir / "ai_debug" / "unbatched" / f"doc_{doc.id}.md"
    verifier.verify_document(db_session, doc.id)
    assert not dump.exists()

    set_ai_debug_capture(db_session, True)
    verifier.verify_document(db_session, doc.id, force=True)
    raw = dump.read_text()
    assert raw.startswith("enc:v1:")
    assert "zurückgewiesen" not in raw
    plain = ai_debug_store.read_text(dump)
    assert "stage=verifier" in plain and "zurückgewiesen" in plain
    assert SECRET not in plain


# --- Case verification ------------------------------------------------------------


def test_verify_case_task_out_of_scope_does_nothing(db_session, sample_case, fake_api):
    from app.tasks.verify import verify_case_task

    _configure(db_session, case_ids=("OTHER-002",))
    _doc(db_session, sample_case.id)
    with patch("app.tasks.verify.verify_document_task.delay") as delay:
        verify_case_task(sample_case.id)
    delay.assert_not_called()
    assert fake_api.requests == []


def test_verify_case_task_checks_brief_and_queues_each_document(
    db_session, sample_case, fake_api
):
    from app.tasks.verify import verify_case_task

    _configure(db_session)
    sample_case.ai_brief = {"posture": "Defensive."}
    db_session.commit()
    docs = [_doc(db_session, sample_case.id) for _ in range(2)]
    with patch("app.tasks.verify.verify_document_task.delay") as delay:
        result = verify_case_task(sample_case.id)
    assert result["brief_checked"] is True
    assert result["brief_failed"] is False
    assert len(fake_api.messages()) == 1  # the brief; documents run in their own tasks
    assert sorted(c.args[0] for c in delay.call_args_list) == [d.id for d in docs]


# --- Brief verification after generation ------------------------------------------


def _brief_agree(fake_api) -> None:
    fake_api.findings = [
        {
            "target_kind": "case_brief",
            "target_id": None,
            "field": fld,
            "verdict": "agree",
            "proposed_value": None,
            "rationale": "Fits the documents.",
            "cited_excerpt": None,
        }
        for fld in ("posture", "next_move")
    ]


def _generate_with(task_name: str, case_id: str):
    """Run a brief task with generation stubbed; the verifier call is real."""
    from app.tasks import generate_case_brief as tasks

    task = getattr(tasks, task_name)
    with (
        patch("app.services.intelligence.case_brief_generator.generate"),
        patch("app.tasks.generate_case_brief._release_brief_claim"),
        patch("app.tasks.verify.verify_case_brief_task.delay") as delay,
    ):
        try:
            task.run(case_id)
        except Exception:
            pass
    return delay


@pytest.mark.parametrize(
    "task_name", ["generate_case_brief_task", "refresh_case_brief_task"]
)
def test_brief_task_queues_verification_when_in_scope(
    db_session, sample_case, task_name
):
    _configure(db_session, groups=("brief",))
    sample_case.ai_brief = {"posture": "Defensive.", "next_move": "Wait."}
    db_session.commit()
    _generate_with(task_name, sample_case.id).assert_called_once_with(sample_case.id)


@pytest.mark.parametrize(
    "task_name", ["generate_case_brief_task", "refresh_case_brief_task"]
)
@pytest.mark.parametrize("scenario", ["off", "group", "scope"])
def test_brief_task_queues_nothing_out_of_scope(
    db_session, sample_case, task_name, scenario
):
    if scenario == "off":
        _configure(db_session, enabled=False, groups=("brief",))
    elif scenario == "group":
        _configure(db_session, groups=("claims",))
    else:
        _configure(db_session, case_ids=("OTHER-002",), groups=("brief",))
    sample_case.ai_brief = {"posture": "Defensive."}
    db_session.commit()
    _generate_with(task_name, sample_case.id).assert_not_called()


@pytest.mark.parametrize(
    "task_name", ["generate_case_brief_task", "refresh_case_brief_task"]
)
def test_failed_generation_queues_nothing(db_session, sample_case, task_name):
    from app.tasks import generate_case_brief as tasks

    _configure(db_session, groups=("brief",))
    sample_case.ai_brief = {"posture": "Defensive."}
    db_session.commit()
    task = getattr(tasks, task_name)
    with (
        patch(
            "app.services.intelligence.case_brief_generator.generate",
            side_effect=RuntimeError("boom"),
        ),
        patch("app.services.intelligence.case_brief_generator.mark_brief_failed"),
        patch("app.tasks.generate_case_brief._release_brief_claim"),
        patch("app.tasks.verify.verify_case_brief_task.delay") as delay,
        patch.object(task, "retry", side_effect=RuntimeError("retry")),
    ):
        with pytest.raises(RuntimeError):
            task.run(sample_case.id)
    delay.assert_not_called()


def test_unchanged_brief_costs_no_second_request(db_session, sample_case, fake_api):
    from app.tasks.verify import verify_case_brief_task

    _configure(db_session, groups=("brief",))
    sample_case.ai_brief = {"posture": "Defensive.", "next_move": "Wait."}
    db_session.commit()
    _brief_agree(fake_api)
    assert verify_case_brief_task(sample_case.id)["status"] == "done"
    assert len(fake_api.messages()) == 1
    # Regenerated to the same text: not queued, and the task itself skips.
    _generate_with("generate_case_brief_task", sample_case.id).assert_not_called()
    assert verify_case_brief_task(sample_case.id)["status"] == "skipped"
    assert len(fake_api.messages()) == 1
    # A changed brief is checked again.
    sample_case.ai_brief = {"posture": "Offensive.", "next_move": "Wait."}
    db_session.commit()
    _generate_with("refresh_case_brief_task", sample_case.id).assert_called_once()
    assert verify_case_brief_task(sample_case.id)["status"] == "done"
    assert len(fake_api.messages()) == 2
    # Back to the first text: only the latest check counts, so it is checked
    # again rather than matched against the older snapshot.
    sample_case.ai_brief = {"posture": "Defensive.", "next_move": "Wait."}
    db_session.commit()
    _generate_with("generate_case_brief_task", sample_case.id).assert_called_once()


# --- Which side the user is on ----------------------------------------------------

OWN_NAME = "Erika Beispiel"
OWN_FIRM = "Kanzlei Muster"
OPPOSING = "Gegenseite GmbH"


def _set_parties(db, case: Case) -> None:
    from app.services.user_settings_service import set_party_identity

    set_party_identity({"own_self": OWN_NAME, "own_parties": [OWN_FIRM]}, db)
    case.opposing_parties = [OPPOSING]
    db.commit()


def _body(fake_api) -> str:
    (request,) = fake_api.messages()
    return request.content.decode()


def _cost_signal(db, doc: Document, signal_type, allocation=None):
    from app.models.database import CostSignal

    signal = CostSignal(
        case_id=doc.case_id,
        source_document_id=doc.id,
        signal_type=signal_type,
        allocation=allocation,
    )
    db.add(signal)
    db.commit()
    return signal


def test_document_request_carries_the_party_block(db_session, sample_case, fake_api):
    _configure(db_session, groups=("summary",))
    _set_parties(db_session, sample_case)
    doc = _doc(db_session, sample_case.id)
    assert verifier.verify_document(db_session, doc.id).called is True
    body = _body(fake_api)
    for name in (OWN_NAME, OWN_FIRM, OPPOSING):
        assert name in body
    assert "- YOUR SIDE" in body and "- OPPOSING SIDE" in body
    assert "originator_type" not in body.split("Items to check")[0]


def test_no_party_block_without_parties(db_session, sample_case, fake_api):
    _configure(db_session, groups=("summary",))
    doc = _doc(db_session, sample_case.id)
    verifier.verify_document(db_session, doc.id)
    assert "- YOUR SIDE" not in _body(fake_api)


def test_case_brief_request_carries_the_party_block(db_session, sample_case, fake_api):
    _configure(db_session, groups=("brief",))
    _set_parties(db_session, sample_case)
    sample_case.ai_brief = {"posture": "Defensive."}
    db_session.commit()
    verifier.verify_case_brief(db_session, sample_case.id)
    body = _body(fake_api)
    assert OPPOSING in body and OWN_NAME in body


def test_party_names_stay_home_when_out_of_scope(db_session, sample_case, fake_api):
    _configure(db_session, case_ids=("OTHER-002",))
    _set_parties(db_session, sample_case)
    sample_case.ai_brief = {"posture": "Defensive."}
    db_session.commit()
    doc = _doc(db_session, sample_case.id)
    assert verifier.verify_document(db_session, doc.id).called is False
    assert verifier.verify_case_brief(db_session, sample_case.id).called is False
    assert fake_api.requests == []


def test_only_cost_rulings_are_offered_and_a_missing_role_is_unset(
    db_session, sample_case, fake_api
):
    from app.models.enums import CostSignalType

    _configure(db_session, groups=("action_items",))
    doc = _doc(db_session, sample_case.id)
    streitwert = _cost_signal(db_session, doc, CostSignalType.STREITWERT)
    ruling = _cost_signal(db_session, doc, CostSignalType.COST_RULING, {"loser": 1.0})
    verifier.verify_document(db_session, doc.id)
    prompt = json.loads(_body(fake_api))["messages"][0]["content"]
    prompt = prompt if isinstance(prompt, str) else prompt[0]["text"]
    items = json.loads(prompt.split("<ai_extracted>")[1].split("</ai_extracted>")[0])
    offered = [i for i in items if i["target_kind"] == "cost_signal"]
    assert [(i["target_id"], i["value"]) for i in offered] == [(ruling.id, "unset")]
    assert streitwert.id not in [i["target_id"] for i in offered]


def test_noop_unset_proposal_creates_no_pending_finding(
    db_session, sample_case, fake_api
):
    from app.models.enums import CostSignalType

    _configure(db_session, groups=("action_items",))
    doc = _doc(db_session, sample_case.id)
    ruling = _cost_signal(db_session, doc, CostSignalType.COST_RULING, {"loser": 1.0})
    fake_api.findings = [
        {
            "target_kind": "cost_signal",
            "target_id": ruling.id,
            "field": "client_role",
            "verdict": "disagree",
            "proposed_value": "unset",
            "rationale": "Role is not stated.",
            "cited_excerpt": None,
        }
    ]
    result = verifier.verify_document(db_session, doc.id)
    assert result.recorded == 0 and result.dropped == 1
    assert _findings(db_session) == []


def test_noop_summary_proposal_creates_no_pending_finding(
    db_session, sample_case, fake_api
):
    _configure(db_session, groups=("summary",))
    doc = _doc(db_session, sample_case.id)
    fake_api.findings = [
        {
            "target_kind": "summary",
            "target_id": doc.id,
            "field": "required_action",
            "verdict": "disagree",
            "proposed_value": "Keine.",
            "rationale": "Says the same.",
            "cited_excerpt": None,
        }
    ]
    result = verifier.verify_document(db_session, doc.id)
    assert result.recorded == 0 and result.dropped == 1
    assert _findings(db_session) == []


# --- Output that is right by design is neither offered nor kept open (#621) -------


def _offered(fake_api) -> list[dict]:
    """The items of the latest request."""
    body = json.loads(fake_api.messages()[-1].content)
    prompt = body["messages"][0]["content"]
    prompt = prompt if isinstance(prompt, str) else prompt[0]["text"]
    return json.loads(prompt.split("<ai_extracted>")[1].split("</ai_extracted>")[0])


def _relay(db, case_id: str) -> Document:
    doc = _doc(db, case_id)
    doc.court_relay = True
    doc.ai_summary = {
        "legal_significance": None,
        "required_action": "Zur Kenntnisnahme.",
        "financial_impact": None,
    }
    db.commit()
    return doc


def _edge(db, source: Document, target: Document, kind) -> int:
    from app.models.database import DocumentRelationship
    from app.models.enums import RelationshipConfidence

    edge = DocumentRelationship(
        from_document_id=source.id,
        to_document_id=target.id,
        relationship_type=kind,
        confidence=RelationshipConfidence.AI_DETECTED,
    )
    db.add(edge)
    db.commit()
    return edge.id


def _pending_finding(db, doc, kind, *, token_id=None, verdict="disagree", **target):
    """A finding recorded before these items stopped being offered."""
    from app.services import ai_review_service

    proposed = target.pop("proposed", None)
    rationale = target.pop("rationale", "The bullet is empty.")
    finding = ai_review_service.record_finding(
        db,
        ai_review_service.resolve_target(db, kind, document_id=doc.id, **target),
        reviewer_kind=ReviewerKind.AGENT if token_id else ReviewerKind.VERIFIER,
        agent_token_id=token_id,
        verdict=ReviewVerdict(verdict),
        rationale=rationale,
        proposed_value=proposed,
        can_edit_case=lambda _case_id: False,
    )
    db.commit()
    return finding


def _agent_token(db) -> int:
    from app.models.database import ApiToken
    from app.models.enums import ApiTokenAccess

    token = ApiToken(
        user_id=_owner(db).id,
        name="Agent",
        token_hash="0" * 64,
        prefix="snc_test",
        access=ApiTokenAccess.READ_WRITE,
        all_cases=True,
    )
    db.add(token)
    db.commit()
    return token.id


@pytest.mark.parametrize("marked_by", ["court_relay", "document_type"])
def test_relay_null_bullets_are_not_offered(
    db_session, sample_case, fake_api, marked_by
):
    _configure(db_session, groups=("summary",))
    doc = _relay(db_session, sample_case.id)
    if marked_by == "document_type":
        doc.court_relay = False
        doc.document_type = DocumentType.RELAY
        db_session.commit()
    verifier.verify_document(db_session, doc.id)
    assert [i["field"] for i in _offered(fake_api)] == ["required_action"]


def test_null_bullet_on_a_normal_letter_is_offered(db_session, sample_case, fake_api):
    _configure(db_session, groups=("summary",))
    doc = _doc(db_session, sample_case.id)
    doc.ai_summary = {**doc.ai_summary, "financial_impact": None}
    db_session.commit()
    verifier.verify_document(db_session, doc.id)
    values = {i["field"]: i["value"] for i in _offered(fake_api)}
    assert "financial_impact" in values and values["financial_impact"] is None


def test_encloses_edges_are_not_offered(db_session, sample_case, fake_api):
    _configure(db_session, groups=("relationships",))
    doc = _doc(db_session, sample_case.id)
    other = _doc(db_session, sample_case.id)
    _edge(db_session, doc, other, RelationshipType.ENCLOSES)
    reply = _edge(db_session, doc, other, RelationshipType.REPLIES_TO)
    verifier.verify_document(db_session, doc.id)
    assert [i["target_id"] for i in _offered(fake_api)] == [reply]
    assert "encloses" not in _body(fake_api)


@pytest.mark.parametrize(
    ("allocation", "offered"),
    [
        ({"own": 0.2, "opposing": 0.8, "client_role": "shared"}, False),
        ({"each_own": True, "client_role": "each_own"}, False),
        ({"loser": 1.0, "client_role": "winner"}, True),
        ({"client_role": "winner", "client_role_user_set": True}, True),
        ({"client_role": "loser"}, True),
        (None, True),
    ],
)
def test_client_role_is_offered_only_with_a_single_winner(
    db_session, sample_case, fake_api, allocation, offered
):
    _configure(db_session, groups=("action_items",))
    doc = _doc(db_session, sample_case.id)
    _cost_signal(db_session, doc, CostSignalType.COST_RULING, allocation)
    assert verifier.verify_document(db_session, doc.id).called is offered
    assert len(fake_api.messages()) == int(offered)


def test_old_findings_on_unoffered_items_turn_stale(db_session, sample_case, fake_api):
    _configure(db_session)
    doc = _relay(db_session, sample_case.id)
    other = _doc(db_session, sample_case.id)
    encloses = _edge(db_session, doc, other, RelationshipType.ENCLOSES)
    reply = _edge(db_session, doc, other, RelationshipType.REPLIES_TO)
    split = _cost_signal(
        db_session,
        doc,
        CostSignalType.COST_RULING,
        {"own": 0.2, "opposing": 0.8, "client_role": "shared"},
    )
    summary = ReviewTargetKind.SUMMARY
    edge_kind = ReviewTargetKind.RELATIONSHIP
    empty = {**doc.ai_summary, "financial_impact": "Keine Angabe."}
    closed = [
        _pending_finding(db_session, doc, summary, proposed=empty),
        _pending_finding(db_session, doc, edge_kind, target_id=encloses),
        _pending_finding(
            db_session,
            doc,
            ReviewTargetKind.COST_SIGNAL,
            target_id=split.id,
            field="client_role",
            proposed="winner",
        ),
    ]
    token_id = _agent_token(db_session)
    kept = [
        _pending_finding(db_session, doc, summary, proposed=empty, token_id=token_id),
        _pending_finding(
            db_session, doc, edge_kind, target_id=encloses, token_id=token_id
        ),
        _pending_finding(db_session, doc, edge_kind, target_id=reply),
    ]
    closed_ids, kept_ids = [f.id for f in closed], [f.id for f in kept]

    assert verifier.verify_document(db_session, doc.id).called is True

    offered = _offered(fake_api)
    assert not [i for i in offered if i["target_kind"] == "cost_signal"]
    edges = [i["target_id"] for i in offered if i["target_kind"] == "relationship"]
    assert edges == [reply]
    bullets = [i["field"] for i in offered if i["target_kind"] == "summary"]
    assert bullets == ["required_action"]
    status = {f.id: f.status for f in _findings(db_session)}
    assert [status[i] for i in closed_ids] == [ReviewFindingStatus.STALE] * 3
    assert [status[i] for i in kept_ids] == [ReviewFindingStatus.PENDING] * 3


@pytest.mark.parametrize(
    ("rationale", "expected"),
    [
        ("legal significance: The bullet is empty.", ReviewFindingStatus.STALE),
        ("required action: The deadline is missing.", ReviewFindingStatus.PENDING),
    ],
)
def test_relay_summary_doubt_is_closed_only_for_a_null_bullet(
    db_session, sample_case, fake_api, rationale, expected
):
    _configure(db_session, groups=("summary",))
    doc = _relay(db_session, sample_case.id)
    _pending_finding(
        db_session,
        doc,
        ReviewTargetKind.SUMMARY,
        verdict="uncertain",
        rationale=rationale,
    )
    verifier.verify_document(db_session, doc.id)
    (finding,) = _findings(db_session)
    assert finding.status == expected


def test_findings_close_even_when_nothing_is_left_to_offer(
    db_session, sample_case, fake_api
):
    _configure(db_session, groups=("relationships",))
    doc = _doc(db_session, sample_case.id)
    edge = _edge(
        db_session, doc, _doc(db_session, sample_case.id), RelationshipType.ENCLOSES
    )
    _pending_finding(db_session, doc, ReviewTargetKind.RELATIONSHIP, target_id=edge)
    assert verifier.verify_document(db_session, doc.id).called is False
    (finding,) = _findings(db_session)
    assert finding.status == ReviewFindingStatus.STALE
    assert fake_api.messages() == []


# --- An unchanged request is not sent again ---------------------------------------


def test_verifying_a_case_twice_sends_each_document_once(
    db_session, sample_case, fake_api
):
    from app.tasks.verify import verify_case_task, verify_document_task

    _configure(db_session)
    docs = [_doc(db_session, sample_case.id) for _ in range(2)]
    for doc in docs:
        _claim(db_session, doc)

    def run_inline(*args, **kwargs):
        return verify_document_task.run(*args, **kwargs)

    with patch(
        "app.tasks.verify.verify_document_task.delay", side_effect=run_inline
    ) as delay:
        verify_case_task(sample_case.id)
        verify_case_task(sample_case.id)
    assert len(delay.call_args_list) == 4
    assert all("force" not in c.kwargs for c in delay.call_args_list)
    assert len(fake_api.messages()) == 2
    db_session.expire_all()
    assert all("verified_request" in d.meta for d in docs)


def test_another_endpoint_is_sent_again(db_session, sample_case, fake_api):
    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    _claim(db_session, doc)
    verifier.verify_document(db_session, doc.id)
    ai_config.save_instance(
        db_session,
        {
            "id": "inst_cloud",
            "label": "Anthropic",
            "base_url": "https://other.example.com",
            "provider": "auto",
            "api_key": SECRET,
        },
    )
    result = verifier.verify_document(db_session, doc.id)
    assert result.called and not result.unchanged


def test_unchanged_result_and_marker(db_session, sample_case, fake_api):
    from app.tasks.verify import verify_document_task

    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    _claim(db_session, doc)
    assert verifier.verify_document(db_session, doc.id).called
    doc.meta = {**(doc.meta or {}), "verification_queued_for": "2026-03-02"}
    db_session.commit()
    second = verifier.verify_document(db_session, doc.id)
    assert second.unchanged and not second.called and not second.failed
    out = verify_document_task.run(doc.id)
    assert out["status"] == "unchanged"
    db_session.expire_all()
    assert doc.meta["verification_queued_for"] == "2026-03-02"
    assert len(fake_api.messages()) == 1


def test_changed_input_is_sent_again(db_session, sample_case, fake_api):
    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    claim = _claim(db_session, doc)
    verifier.verify_document(db_session, doc.id)
    assert len(fake_api.messages()) == 1

    claim.claim_text = "Der Antrag wurde angenommen."
    db_session.commit()
    verifier.verify_document(db_session, doc.id)
    assert len(fake_api.messages()) == 2

    doc.content = doc.content + " Nachtrag."
    db_session.commit()
    verifier.verify_document(db_session, doc.id)
    assert len(fake_api.messages()) == 3

    verifier.verify_document(db_session, doc.id)
    assert len(fake_api.messages()) == 3  # unchanged again

    ai_config.save_verifier_settings(
        db_session,
        VerifierSettings(
            enabled=True,
            instance_id="inst_cloud",
            model=MODEL + "-2",
            groups=tuple(ai_config.VERIFIER_GROUPS),
            all_cases=False,
            case_ids=("TEST-001",),
        ),
    )
    verifier.verify_document(db_session, doc.id)
    assert len(fake_api.messages()) == 4

    ai_config.save_verifier_settings(
        db_session,
        VerifierSettings(
            enabled=True,
            instance_id="inst_cloud",
            model=MODEL + "-2",
            groups=("claims",),
            all_cases=False,
            case_ids=("TEST-001",),
        ),
    )
    verifier.verify_document(db_session, doc.id)
    assert len(fake_api.messages()) == 5


def test_failed_answer_is_sent_again(db_session, sample_case, fake_api):
    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    _claim(db_session, doc)
    fake_api.raw = "I cannot help with that."
    verifier.verify_document(db_session, doc.id)
    db_session.refresh(doc)
    assert "verified_request" not in (doc.meta or {})
    fake_api.status = 401
    assert verifier.verify_document(db_session, doc.id).failed
    db_session.refresh(doc)
    assert "verified_request" not in (doc.meta or {})
    fake_api.status = 200
    fake_api.raw = None
    verifier.verify_document(db_session, doc.id)
    assert len(fake_api.messages()) == 3


def test_force_sends_an_answered_request_again(db_session, sample_case, fake_api):
    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    _claim(db_session, doc)
    verifier.verify_document(db_session, doc.id)
    result = verifier.verify_document(db_session, doc.id, force=True)
    assert result.called and not result.unchanged
    assert len(fake_api.messages()) == 2


def test_single_document_endpoint_forces(db_session, sample_case):
    doc = _doc(db_session, sample_case.id)
    _configure(db_session)
    with patch("app.tasks.dispatch.dispatch_task") as dispatch:
        assert client.post(f"/api/v1/documents/{doc.id}/verify").status_code == 202
    assert dispatch.call_args.kwargs == {"force": True}


def test_force_survives_a_put_back_and_a_move(db_session, sample_case):
    from app.tasks.verify import verify_document_task

    with (
        patch("app.tasks.verify._hosted", return_value=None) as hosted,
    ):
        verify_document_task.run(7, True)
    assert hosted.call_args.args[1] == (7, True)

    with (
        patch("app.tasks.verify._hosted") as hosted,
        patch("app.tasks.verify._verify_document", return_value={}) as run,
    ):
        hosted.return_value.__enter__.return_value = True
        verify_document_task.run(7, True)
        verify_document_task.run(8)
    assert [c.args for c in run.call_args_list] == [(7, True), (8, False)]
    assert hosted.call_args_list[1].args[1] == (8,)
