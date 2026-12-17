"""AI_PRIORITY_HEADER: off by default, ``high`` only on requests a person waits
for, never on background calls, OCR pages or the verifier."""

import contextlib
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import BaseModel

import app.services.ai_provider as provider_mod
from app.models.database import Document
from app.models.enums import OriginatorType
from app.repositories.chat import ChatRepository
from app.services import auth_service
from app.services.ai_provider import (
    AIProvider,
    ProviderType,
    chat_provider,
    with_interactive_priority,
)
from app.services.chat.chat_service import stream_answer
from app.services.ingestion import slicer
from app.services.intelligence import _ai_call, verifier

_HEADER = "X-Turnstile-Priority"
_ROOT = Path(__file__).resolve().parents[2]


# --- the setting ------------------------------------------------------------


def _import_config(value: str | None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "AI_PRIORITY_HEADER"}
    if value is not None:
        env["AI_PRIORITY_HEADER"] = value
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "import app.config as c; print(repr(c.AI_PRIORITY_HEADER))"
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", code, str(_ROOT)],
        env=env,
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "''"), ("", "''"), (_HEADER, repr(_HEADER)), ("  X-Prio  ", "'X-Prio'")],
)
def test_the_setting_defaults_to_no_header(value, expected):
    result = _import_config(value)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    ["bad header", "X-Prio:", "Priority\nX-Evil", "Authorization", "content-type"],
)
def test_an_invalid_header_name_stops_startup_with_a_clear_message(value):
    result = _import_config(value)
    assert result.returncode != 0
    assert "AI_PRIORITY_HEADER" in result.stderr
    assert "name of an HTTP header" in result.stderr


# --- the helper -------------------------------------------------------------


@pytest.mark.unit
def test_without_the_setting_the_headers_are_returned_untouched(monkeypatch):
    monkeypatch.setattr(provider_mod, "AI_PRIORITY_HEADER", "")
    headers = {"Authorization": "Bearer k"}  # pragma: allowlist secret
    assert with_interactive_priority(headers, "http://turnstile:8080") is headers


@pytest.mark.unit
def test_with_the_setting_an_interactive_request_asks_for_high(monkeypatch):
    monkeypatch.setattr(provider_mod, "AI_PRIORITY_HEADER", _HEADER)
    headers = {"Authorization": "Bearer k"}  # pragma: allowlist secret
    out = with_interactive_priority(headers, "http://turnstile:8080")
    assert out == {**headers, _HEADER: "high"}
    assert _HEADER not in headers  # the caller's dict is not changed


@pytest.mark.unit
def test_an_external_endpoint_never_gets_the_header(monkeypatch):
    monkeypatch.setattr(provider_mod, "AI_PRIORITY_HEADER", _HEADER)
    out = with_interactive_priority({}, "https://api.openai.com")
    assert out == {}


# --- the two interactive call sites ------------------------------------------


class _Answer(BaseModel):
    ok: bool = True


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["", _HEADER])
async def test_the_slicing_review_asks_for_high_only_when_set(monkeypatch, setting):
    monkeypatch.setattr(provider_mod, "AI_PRIORITY_HEADER", setting)
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"response": '{"ok": true}'})

    async def get_params(**_k):
        return {
            "url": "http://turnstile:8080/api",
            "json": {"a": 1},
            "headers": {"x-base": "1"},
        }

    async def get_type():
        return slicer.ProviderType.OLLAMA

    @contextlib.asynccontextmanager
    async def _slot(*_a, **_k):
        yield

    with (
        patch.object(slicer, "request_slot_async", _slot),
        patch.object(slicer.chat_provider, "get_generate_params", get_params),
        patch.object(slicer.chat_provider, "get_type", get_type),
        patch.object(slicer.chat_provider, "base_url", "http://turnstile:8080"),
        patch.object(slicer.chat_provider, "host_name", ""),
    ):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await slicer._chat_json(
                client,
                model="m",
                system_prompt="s",
                prompt="p",
                schema=_Answer,
                max_tokens=10,
                num_ctx=10,
            )

    (req,) = seen
    if setting:
        assert req.headers[_HEADER] == "high"
    else:
        assert _HEADER.lower() not in req.headers
        assert req.headers["x-base"] == "1"
        assert req.content == b'{"a":1}'


async def _run_chat(db_session, sample_case, monkeypatch, base_url):
    doc = Document(
        title="Test Doc",
        content="Some content for the chat prompt.",
        case_id=sample_case.id,
        originator_type=OriginatorType.OPPOSING,
        sender="opposing@example.com",
    )
    db_session.add(doc)
    db_session.commit()
    db_session.refresh(doc)
    admin = auth_service.get_user_by_email(db_session, "admin@localhost")
    conv = ChatRepository(db_session).get_or_create(
        scope_type="document", scope_id=str(doc.id), user_id=admin.id
    )
    monkeypatch.setattr(chat_provider, "reload_from_db", lambda db: None)
    monkeypatch.setattr(chat_provider, "base_url", base_url)
    monkeypatch.setattr(chat_provider, "host_name", "")
    monkeypatch.setattr(
        chat_provider, "get_type", AsyncMock(return_value=ProviderType.LMSTUDIO)
    )
    monkeypatch.setattr(
        chat_provider,
        "get_generate_params",
        AsyncMock(
            return_value={
                "url": f"{base_url}/v1/chat/completions",
                "json": {"stream": True},
                "headers": {"Authorization": "Bearer k"},  # pragma: allowlist secret
            }
        ),
    )
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="data: [DONE]\n")

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    _ = [c async for c in stream_answer(conv, "hi", db_session)]
    return seen


@pytest.mark.unit
async def test_the_chat_stream_asks_for_high_when_set(
    db_session, sample_case, monkeypatch
):
    monkeypatch.setattr(provider_mod, "AI_PRIORITY_HEADER", _HEADER)
    (req,) = await _run_chat(
        db_session, sample_case, monkeypatch, "http://turnstile:8080"
    )
    assert req.headers[_HEADER] == "high"
    assert req.headers["authorization"] == "Bearer k"  # pragma: allowlist secret


@pytest.mark.unit
async def test_the_chat_stream_is_unchanged_without_the_setting(
    db_session, sample_case, monkeypatch
):
    monkeypatch.setattr(provider_mod, "AI_PRIORITY_HEADER", "")
    (req,) = await _run_chat(
        db_session, sample_case, monkeypatch, "http://turnstile:8080"
    )
    assert req.headers["authorization"] == "Bearer k"  # pragma: allowlist secret
    assert req.content == b'{"stream":true}'
    assert not any("priority" in name for name in req.headers)


# --- requests that must never carry it ---------------------------------------


@pytest.mark.unit
def test_a_background_pipeline_call_never_asks_for_priority(monkeypatch, tmp_path):
    monkeypatch.setattr(provider_mod, "AI_PRIORITY_HEADER", _HEADER)
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="data: [DONE]\n")

    real_client = httpx.Client

    @contextlib.contextmanager
    def _noop(*_a, **_k):
        yield

    with (
        patch.object(_ai_call, "request_slot", _noop),
        patch.object(_ai_call, "model_gate", _noop),
        patch.object(
            _ai_call.httpx,
            "Client",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        ),
        patch.object(_ai_call, "DATA_DIR", tmp_path),
    ):
        _ai_call._stream_response(
            params={
                "url": "http://turnstile:8080/v1/chat/completions",
                "json": {"stream": True},
                "headers": {"x-base": "1"},
            },
            ptype=ProviderType.LMSTUDIO,
            debug_label="doc:1:enrich",
            resolved_model="m",
            ingest_batch_id=None,
        )
    (req,) = seen
    assert _HEADER.lower() not in req.headers
    assert req.headers["x-base"] == "1"


@pytest.mark.unit
def test_the_verifier_never_gets_the_header_even_on_an_external_endpoint(monkeypatch):
    monkeypatch.setattr(provider_mod, "AI_PRIORITY_HEADER", _HEADER)
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="data: [DONE]\n")

    real_client = httpx.Client
    provider = AIProvider.for_endpoint(
        "verifier",
        base_url="https://api.example.com",
        provider="openai",
        api_key="k",  # pragma: allowlist secret
    )
    with patch.object(
        verifier.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    ):
        verifier._stream(
            provider,
            ProviderType.OPENAI,
            {
                "url": "https://api.example.com/v1/chat/completions",
                "json": {},
                "headers": {"Authorization": "Bearer k"},  # pragma: allowlist secret
            },
        )
    (req,) = seen
    assert not any("priority" in name for name in req.headers)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_building_request_params_never_adds_the_header(monkeypatch):
    """The header is added at the two interactive call sites only; the shared
    params (background calls, verifier, embeddings) stay as they were."""
    monkeypatch.setattr(provider_mod, "AI_PRIORITY_HEADER", _HEADER)
    provider = AIProvider.for_endpoint(
        "chat",
        base_url="http://turnstile:8080",
        provider="openai",
        api_key="k",  # pragma: allowlist secret
    )
    chat = await provider.get_generate_params(
        model="m", prompt="p", system_prompt="s", stream=True, options={}
    )
    embed = await provider.get_embedding_params("m", "text")
    assert set(chat["headers"]) == {"anthropic-version", "Authorization"}
    assert set(embed["headers"]) == {"anthropic-version", "Authorization"}
