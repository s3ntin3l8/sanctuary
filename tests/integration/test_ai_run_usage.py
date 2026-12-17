"""runs.jsonl records cached tokens, refusals and egress of a model call.

The HTTP layer is mocked (recorded Anthropic stream lines); the rows are read
back from ``runs.jsonl``.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from tests.integration.test_verifier import (
    BASE,
    MODEL,
    _configure,
    _doc,
    _runs,
)

from app.config import AI_EMBED_DIM
from app.services import ai_config
from app.services.embeddings import generate_embedding
from app.services.intelligence import verifier
from app.services.intelligence._ai_call import call_json_ai

pytestmark = pytest.mark.integration

SECRET = "sk-ant-usage-test-0123456789"  # pragma: allowlist secret


def _stream(text: str, *, usage: dict, delta: dict, event: dict | None = None) -> str:
    events = [
        {"type": "message_start", "message": {"usage": usage}},
        {"type": "content_block_delta", "delta": {"text": text}},
        {
            "type": "message_delta",
            "delta": delta,
            "usage": {"output_tokens": 42},
            **(event or {}),
        },
        {"type": "message_stop"},
    ]
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events)


CACHED_USAGE = {
    "input_tokens": 20,
    "cache_read_input_tokens": 300,
    "cache_creation_input_tokens": 80,
    "output_tokens": 1,
}


@pytest.fixture
def anthropic(monkeypatch):
    """Mocked Anthropic endpoint; ``body`` is the /v1/messages stream."""
    state = {"body": "", "requests": []}

    def handle(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"type": "model", "id": MODEL}]})
        return httpx.Response(200, content=state["body"].encode())

    with (
        patch.object(httpx.HTTPTransport, "handle_request", lambda _t, r: handle(r)),
        patch.object(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            AsyncMock(side_effect=lambda r: handle(r)),
        ),
    ):
        yield state


def _set_chat(db, base_url: str) -> None:
    ai_config.save_instance(
        db,
        {
            "id": "inst_chat",
            "label": "Chat",
            "base_url": base_url,
            "provider": "anthropic",
            "api_key": SECRET,
            "summary_model": MODEL,
        },
    )
    ai_config.set_active(db, "chat", "inst_chat")


def _chat_call(db) -> dict:
    return call_json_ai(
        system_prompt="s",
        user_prompt="u",
        options={"max_tokens": 100},
        debug_label="doc_1_usage",
        db=db,
    )


def test_chat_stage_records_cached_tokens_and_whole_prompt(
    db_session, anthropic, isolate_data_dir
):
    _set_chat(db_session, BASE)
    anthropic["body"] = _stream(
        '{"a": 1}', usage=CACHED_USAGE, delta={"stop_reason": "end_turn"}
    )
    assert _chat_call(db_session) == {"a": 1}

    run = _runs(isolate_data_dir)[-1]
    assert run["prompt_tokens"] == 400  # 20 + 300 + 80
    assert run["cache_read_tokens"] == 300
    assert run["cache_write_tokens"] == 80
    assert run["completion_tokens"] == 42
    assert run["stop_reason"] == "end_turn"
    assert run["refusal_category"] is None
    assert run["status"] == "ok"
    assert run["external"] is True


def test_chat_stage_refusal_is_an_error_with_its_category(
    db_session, anthropic, isolate_data_dir
):
    _set_chat(db_session, BASE)
    anthropic["body"] = _stream(
        "",
        usage={"input_tokens": 10, "output_tokens": 1},
        delta={"stop_reason": "refusal", "stop_details": {"category": "cyber"}},
    )
    with pytest.raises(ValueError):
        _chat_call(db_session)

    run = _runs(isolate_data_dir)[-1]
    assert run["stop_reason"] == "refusal"
    assert run["refusal_category"] == "cyber"
    assert run["status"] == "error"
    assert run["error"] == "refused (cyber)"
    assert run["prompt_tokens"] == 10


def test_refusal_category_at_event_level(db_session, anthropic, isolate_data_dir):
    _set_chat(db_session, BASE)
    anthropic["body"] = _stream(
        "",
        usage={"input_tokens": 10, "output_tokens": 1},
        delta={"stop_reason": "refusal"},
        event={"stop_details": {"category": "bio"}},
    )
    with pytest.raises(ValueError):
        _chat_call(db_session)
    assert _runs(isolate_data_dir)[-1]["refusal_category"] == "bio"


@pytest.mark.parametrize(
    ("base_url", "external"),
    [("https://api.anthropic.com", True), ("http://192.168.1.20:4000", False)],
)
def test_chat_stage_external_follows_the_base_url(
    db_session, anthropic, isolate_data_dir, base_url, external
):
    _set_chat(db_session, base_url)
    anthropic["body"] = _stream(
        '{"a": 1}', usage=CACHED_USAGE, delta={"stop_reason": "end_turn"}
    )
    _chat_call(db_session)
    assert _runs(isolate_data_dir)[-1]["external"] is external


def test_verifier_records_cached_tokens(
    db_session, sample_case, anthropic, isolate_data_dir
):
    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    anthropic["body"] = _stream(
        json.dumps({"findings": []}),
        usage=CACHED_USAGE,
        delta={"stop_reason": "end_turn"},
    )
    verifier.verify_document(db_session, doc.id)

    run = [r for r in _runs(isolate_data_dir) if r["stage"] == "verifier"][-1]
    assert run["prompt_tokens"] == 400
    assert run["cache_read_tokens"] == 300
    assert run["cache_write_tokens"] == 80
    assert run["stop_reason"] == "end_turn"
    assert run["status"] == "ok"
    assert run["external"] is True


def test_verifier_refusal_is_an_error(
    db_session, sample_case, anthropic, isolate_data_dir
):
    _configure(db_session)
    doc = _doc(db_session, sample_case.id)
    anthropic["body"] = _stream(
        "",
        usage={"input_tokens": 10, "output_tokens": 1},
        delta={"stop_reason": "refusal", "stop_details": {"category": "cyber"}},
    )
    verifier.verify_document(db_session, doc.id)

    run = [r for r in _runs(isolate_data_dir) if r["stage"] == "verifier"][-1]
    assert run["stop_reason"] == "refusal"
    assert run["refusal_category"] == "cyber"
    assert run["status"] == "error"
    assert run["error"] == "refused (cyber)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "external"),
    [("https://embed.example.com", True), ("http://10.0.0.5:11434", False)],
)
async def test_embedding_call_external_follows_the_base_url(
    db_session, sample_document, isolate_data_dir, base_url, external
):
    ai_config.save_instance(
        db_session,
        {
            "id": "inst_embed",
            "label": "Embed",
            "base_url": base_url,
            "provider": "ollama",
            "embed_model": "nomic-embed-text",
        },
    )
    ai_config.set_active(db_session, "embed", "inst_embed")
    resp = MagicMock()
    resp.json.return_value = {"embedding": [0.1] * AI_EMBED_DIM}
    resp.raise_for_status = MagicMock()
    with (
        patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=resp),
        patch("app.config.SessionLocal", lambda: db_session),
    ):
        await generate_embedding(sample_document.id)

    run = [r for r in _runs(isolate_data_dir) if r["stage"] == "embed"][-1]
    assert run["external"] is external


def _system_blocks(requests) -> list:
    messages = [r for r in requests if r.url.path == "/v1/messages"]
    return [json.loads(r.content)["system"] for r in messages]


def test_chat_stage_system_block_is_cached_and_identical_across_calls(
    db_session, anthropic, isolate_data_dir
):
    _set_chat(db_session, BASE)
    anthropic["body"] = _stream(
        '{"a": 1}', usage=CACHED_USAGE, delta={"stop_reason": "end_turn"}
    )
    for label, user in (("doc_1_cache", "document one"), ("doc_2_cache", "doc two")):
        call_json_ai(
            system_prompt="Fixed instructions of the stage",
            user_prompt=user,
            options={"max_tokens": 100},
            debug_label=label,
            db=db_session,
        )

    blocks = _system_blocks(anthropic["requests"])
    assert len(blocks) == 2
    assert blocks[0] == [
        {
            "type": "text",
            "text": "Fixed instructions of the stage",
            "cache_control": {"type": "ephemeral"},
        }
    ]
    assert json.dumps(blocks[0]) == json.dumps(blocks[1])
    bodies = [
        json.loads(r.content)
        for r in anthropic["requests"]
        if r.url.path == "/v1/messages"
    ]
    # The user prompt differs per call and carries no cache marker.
    assert bodies[0]["messages"][0]["content"].startswith("document one")
    assert bodies[1]["messages"][0]["content"].startswith("doc two")
    assert "cache_control" not in json.dumps([b["messages"] for b in bodies])
    run = _runs(isolate_data_dir)[-1]
    assert run["cache_read_tokens"] == 300


def test_verifier_system_block_is_cached_and_identical_across_documents(
    db_session, sample_case, anthropic
):
    _configure(db_session)
    first = _doc(db_session, sample_case.id)
    second = _doc(db_session, sample_case.id)
    anthropic["body"] = _stream(
        json.dumps({"findings": []}),
        usage=CACHED_USAGE,
        delta={"stop_reason": "end_turn"},
    )
    verifier.verify_document(db_session, first.id)
    verifier.verify_document(db_session, second.id)

    blocks = _system_blocks(anthropic["requests"])
    assert len(blocks) == 2
    assert blocks[0][0]["cache_control"] == {"type": "ephemeral"}
    assert json.dumps(blocks[0]) == json.dumps(blocks[1])
