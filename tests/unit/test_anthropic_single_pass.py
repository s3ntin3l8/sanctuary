"""`call_json_ai` answers in one pass on Anthropic, with only the HTTP layer mocked.

Local models keep their two requests (free-form analysis, then the schema pass).
"""

import contextlib
import json
from unittest.mock import patch

import httpx
import pytest
from pydantic import BaseModel

from app.services.ai_provider import ProviderType
from app.services.intelligence import _ai_call
from app.services.intelligence.prompts import (
    PASS1_USER_SUFFIX,
    PASS2_USER_SUFFIX,
    SINGLE_PASS_USER_SUFFIX,
)


class _Answer(BaseModel):
    name: str | None = None


class _Cfg:
    summary_model = "test-model"


def _anthropic_stream(text: str, stop_reason: str = "end_turn") -> str:
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 5}}},
        {
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": text},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": {"output_tokens": len(text)},
        },
        {"type": "message_stop"},
    ]
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events)


def _ollama_stream(text: str) -> str:
    # The consumer stops at the `done` line, so the text goes on its own line.
    lines = [
        {"response": text, "done": False},
        {"response": "", "done": True, "done_reason": "stop"},
    ]
    return "".join(json.dumps(x) + "\n" for x in lines)


def _openai_stream(text: str) -> str:
    chunk = {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"


def _run(monkeypatch, tmp_path, ptype, bodies, **call_kwargs):
    """Run call_json_ai; return (result or exception, the request bodies sent)."""
    sent: list[dict] = []
    remaining = list(bodies)

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, text=remaining.pop(0))

    real_client = httpx.Client

    async def get_type():
        return ptype

    monkeypatch.setattr(_ai_call, "DATA_DIR", tmp_path)
    monkeypatch.setattr("app.services.ai_run_index.DATA_DIR", tmp_path, raising=True)
    monkeypatch.setattr(_ai_call, "get_chat_config", lambda _db: _Cfg())
    monkeypatch.setattr(_ai_call.chat_provider, "reload_from_db", lambda _db: None)
    with (
        patch.object(_ai_call.chat_provider, "get_type", get_type),
        patch.object(_ai_call.chat_provider, "provider", ptype.value),
        patch.object(_ai_call.chat_provider, "base_url", "http://llm.test"),
        patch.object(
            _ai_call.chat_provider, "api_key", "k"
        ),  # pragma: allowlist secret
        patch.object(_ai_call.chat_provider, "host_name", ""),
        patch.object(_ai_call.chat_provider, "_user_context", ""),
        patch.object(_ai_call, "model_gate", lambda *a, **k: contextlib.nullcontext()),
        patch.object(
            _ai_call, "request_slot", lambda *a, **k: contextlib.nullcontext()
        ),
        patch.object(
            _ai_call.httpx,
            "Client",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        ),
    ):
        try:
            result = _ai_call.call_json_ai(
                system_prompt="sys",
                user_prompt="the document",
                debug_label="doc_1_enricher",
                schema=_Answer,
                options=call_kwargs.pop("options", {"max_tokens": 4000}),
                **call_kwargs,
            )
        except ValueError as e:
            result = e
    return result, sent


def _prompt(body: dict) -> str:
    return body["messages"][0]["content"]


@pytest.mark.unit
def test_anthropic_two_pass_is_one_schema_request(monkeypatch, tmp_path):
    result, sent = _run(
        monkeypatch,
        tmp_path,
        ProviderType.ANTHROPIC,
        [_anthropic_stream('{"name": "x"}')],
        two_pass=True,
    )
    assert result == _Answer(name="x")
    assert len(sent) == 1
    body = sent[0]
    assert "output_config" in body  # the schema
    assert _prompt(body).endswith(SINGLE_PASS_USER_SUFFIX)
    assert PASS1_USER_SUFFIX not in _prompt(body)
    assert PASS2_USER_SUFFIX not in _prompt(body)
    assert body["max_tokens"] == 16000


@pytest.mark.unit
def test_anthropic_keeps_a_higher_max_tokens(monkeypatch, tmp_path):
    _, sent = _run(
        monkeypatch,
        tmp_path,
        ProviderType.ANTHROPIC,
        [_anthropic_stream('{"name": "x"}')],
        two_pass=True,
        options={"max_tokens": 32000},
    )
    assert sent[0]["max_tokens"] == 32000


@pytest.mark.unit
def test_anthropic_refusal_raises_after_one_request(monkeypatch, tmp_path):
    result, sent = _run(
        monkeypatch,
        tmp_path,
        ProviderType.ANTHROPIC,
        [_anthropic_stream("", stop_reason="refusal")],
        two_pass=True,
    )
    assert isinstance(result, ValueError)
    assert "refus" in str(result)
    assert len(sent) == 1


@pytest.mark.unit
def test_anthropic_empty_answer_raises_after_one_request(monkeypatch, tmp_path):
    result, sent = _run(
        monkeypatch,
        tmp_path,
        ProviderType.ANTHROPIC,
        [_anthropic_stream("")],
        two_pass=True,
    )
    assert isinstance(result, ValueError)
    assert "Empty AI response" in str(result)
    assert len(sent) == 1


@pytest.mark.unit
def test_ollama_two_pass_still_sends_two_requests(monkeypatch, tmp_path):
    analysis = "The sender is the court. " * 20
    result, sent = _run(
        monkeypatch,
        tmp_path,
        ProviderType.OLLAMA,
        [_ollama_stream(analysis), _ollama_stream('{"name": "x"}')],
        two_pass=True,
    )
    assert result == _Answer(name="x")
    assert len(sent) == 2
    assert sent[0]["prompt"].endswith(PASS1_USER_SUFFIX)
    assert "format" not in sent[0]
    assert sent[1]["prompt"].endswith(PASS2_USER_SUFFIX)
    assert "format" in sent[1]


@pytest.mark.unit
def test_openai_compatible_two_pass_still_sends_two_requests(monkeypatch, tmp_path):
    analysis = "The sender is the court. " * 20
    result, sent = _run(
        monkeypatch,
        tmp_path,
        ProviderType.OPENAI,
        [_openai_stream(analysis), _openai_stream('{"name": "x"}')],
        two_pass=True,
    )
    assert result == _Answer(name="x")
    assert len(sent) == 2
    assert sent[0]["messages"][-1]["content"].endswith(PASS1_USER_SUFFIX)
    assert "response_format" not in sent[0]
    assert sent[1]["messages"][-1]["content"].endswith(PASS2_USER_SUFFIX)
    assert "response_format" in sent[1]
