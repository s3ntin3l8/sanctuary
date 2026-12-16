"""An answer cut off at the token limit is no result (issue #625).

The stubbed stream sends real provider lines through the real parsers, so the
stop reason's whole path is covered: parser → ``_stream_response`` →
``call_json_ai`` → ``runs.jsonl``.
"""

import contextlib
import json
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.services import ai_run_index
from app.services.ai_provider import AIProvider, ProviderType
from app.services.intelligence import _ai_call
from app.services.intelligence.prompts import PASS2_USER_SUFFIX
from app.services.intelligence.schemas import DocumentEnrichment
from app.tasks.enrich_document import enrich_document_task

_ANALYSIS = "The letter is a court order setting a deadline for the response. " * 5
_OPENING = "I will analyse this document step by step."
_ANSWER = '{"document_type": "ruling", "significance_tier": "critical"}'


def _anthropic_lines(answer: str, stop_reason: str) -> list[str]:
    events = [
        {"type": "content_block_delta", "delta": {"text": answer}},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": {"output_tokens": 5},
        },
        {"type": "message_stop"},
    ]
    return [f"data: {json.dumps(e)}" for e in events]


def _openai_lines(answer: str, stop_reason: str) -> list[str]:
    chunks = [
        {"choices": [{"delta": {"content": answer}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": stop_reason}]},
        # The usage chunk follows and must not erase the reason.
        {"choices": [], "usage": {"completion_tokens": 5}},
    ]
    return [*(f"data: {json.dumps(c)}" for c in chunks), "data: [DONE]"]


_FORMATS = {
    "anthropic": (_anthropic_lines, "max_tokens", "end_turn"),
    "openai": (_openai_lines, "length", "stop"),
}


@pytest.fixture
def run_two_pass(monkeypatch, tmp_path):
    """``call_json_ai`` over a stubbed HTTP stream; returns what was sent."""
    monkeypatch.setattr(_ai_call, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ai_run_index, "DATA_DIR", tmp_path)
    monkeypatch.setattr(_ai_call, "get_chat_config", lambda _db: None)
    monkeypatch.setattr(_ai_call.chat_provider, "reload_from_db", lambda _db: None)
    monkeypatch.setattr(
        "app.services.user_settings_service.get_ai_debug_capture", lambda _db: False
    )
    monkeypatch.setattr(_ai_call, "track_ai_call", lambda _: contextlib.nullcontext())

    def run(provider: str, *streams: list[str]):
        monkeypatch.setattr(_ai_call.chat_provider, "provider", provider)
        monkeypatch.setattr(_ai_call.chat_provider, "base_url", "http://stub.local")
        sent: list[dict] = []
        pending = list(streams)

        class _Response:
            is_success = True

            def __init__(self, lines):
                self._lines = lines

            def iter_lines(self):
                yield from self._lines

        class _Client:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def stream(self, _method, _url, *, json, headers):
                sent.append(json)
                return contextlib.nullcontext(_Response(pending.pop(0)))

        monkeypatch.setattr(_ai_call.httpx, "Client", _Client)
        result = _ai_call.call_json_ai(
            system_prompt="sys",
            user_prompt="ORIGINAL_DOCUMENT",
            options={},
            debug_label="doc_7_enricher",
            schema=DocumentEnrichment,
            model="test-model",
            db=object(),
            two_pass=True,
        )
        runs = [
            json.loads(line)
            for line in (tmp_path / "ai_debug" / "runs.jsonl").read_text().splitlines()
        ]
        return result, sent, runs

    return run


def _user_prompt(body: dict) -> str:
    return body["messages"][-1]["content"]


@pytest.mark.unit
@pytest.mark.parametrize("provider", _FORMATS)
@pytest.mark.parametrize(
    "first_pass",
    [
        _ANALYSIS,
        # The truncation repair would read this as a valid, empty enrichment.
        _ANALYSIS + '\n```json\n{"title": "Besch',
    ],
    ids=["prose", "half-an-object"],
)
def test_a_cut_off_first_pass_sends_the_document_again(
    run_two_pass, provider, first_pass
):
    lines, limit, done = _FORMATS[provider]

    result, sent, runs = run_two_pass(
        provider, lines(first_pass, limit), lines(_ANSWER, done)
    )

    assert result.document_type == "ruling"
    assert len(sent) == 2
    assert _user_prompt(sent[1]).startswith("ORIGINAL_DOCUMENT\n\n")
    assert "Your prior analysis" not in _user_prompt(sent[1])
    assert [r["stop_reason"] for r in runs] == [limit, done]


@pytest.mark.unit
@pytest.mark.parametrize("provider", _FORMATS)
def test_a_too_short_first_pass_sends_the_document_again(run_two_pass, provider):
    lines, _limit, done = _FORMATS[provider]

    _result, sent, _runs = run_two_pass(
        provider, lines(_OPENING, done), lines(_ANSWER, done)
    )

    assert _user_prompt(sent[1]).startswith("ORIGINAL_DOCUMENT\n\n")
    assert "Your prior analysis" not in _user_prompt(sent[1])


@pytest.mark.unit
@pytest.mark.parametrize("provider", _FORMATS)
def test_a_complete_first_pass_is_formatted_without_the_document(
    run_two_pass, provider
):
    lines, _limit, done = _FORMATS[provider]

    _result, sent, _runs = run_two_pass(
        provider, lines(_ANALYSIS, done), lines(_ANSWER, done)
    )

    assert _user_prompt(sent[1]) == (
        f"--- Your prior analysis ---\n{_ANALYSIS.strip()}\n\n{PASS2_USER_SUFFIX}"
    )


@pytest.mark.unit
def test_ollama_reports_its_stop_reason_on_the_final_chunk():
    chunk = AIProvider().parse_stream_line(
        '{"response": "", "done": true, "done_reason": "length"}', ProviderType.OLLAMA
    )

    assert chunk is not None
    assert (chunk["done"], chunk["stop_reason"]) == (True, "length")


@pytest.mark.unit
def test_an_empty_enrichment_fails_the_stage_and_keeps_the_document(
    db_session, sample_document
):
    sample_document.content = "Sehr geehrte Damen und Herren, die Frist läuft. " * 3
    sample_document.title = "Earlier title"
    sample_document.ai_summary = {"legal_significance": "Earlier summary"}
    db_session.execute(
        text(
            "INSERT INTO document_pipeline_stages (document_id, stage, status) "
            "VALUES (:d, 'batch_analysis', 'completed'), (:d, 'enrich', 'pending')"
        ),
        {"d": sample_document.id},
    )
    db_session.commit()
    doc_id = sample_document.id

    with (
        patch(
            "app.services.intelligence.document_enricher.call_json_ai",
            return_value=DocumentEnrichment(
                title="Nothing provided",
                management_summary={"legal_significance": "No content was provided"},
            ),
        ),
        patch(
            "app.services.intelligence.orchestrator.trigger_case_brief_if_ready",
        ),
        patch("app.tasks.enrich_document.release_relationship_gate"),
        patch("app.tasks.enrich_document._trigger_cost_rollup"),
    ):
        # The last attempt: the stage's retry budget is already spent.
        outcome = enrich_document_task.apply(args=[doc_id], retries=1).get()

    assert outcome["status"] == "failed"
    db_session.expire_all()
    status, error = db_session.execute(
        text(
            "SELECT status, error FROM document_pipeline_stages "
            "WHERE document_id = :d AND stage = 'enrich'"
        ),
        {"d": doc_id},
    ).one()
    assert status == "failed"
    assert "neither a significance tier nor a document type" in error
    assert sample_document.title == "Earlier title"
    assert sample_document.ai_summary == {"legal_significance": "Earlier summary"}
    assert sample_document.significance_tier is None
