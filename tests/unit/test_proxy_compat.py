"""Provider detection, Test connection and the health check against a queueing
proxy in front of the model server: it answers 404 to everything except
``/v1/models``, ``/v1/chat/completions`` and ``/v1/embeddings`` and 401 to a
request without its key (OpenAI-style error bodies)."""

from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.services import ai_settings_service
from app.services.ai_provider import AIProvider, ProviderType, detect_provider

_REAL_ASYNC_CLIENT = httpx.AsyncClient
_BASE = "http://turnstile:8080"
_KEY = "app-key"  # pragma: allowlist secret


def _error(status, code, message):
    return httpx.Response(
        status, json={"error": {"message": message, "type": code, "code": code}}
    )


class _Proxy:
    """A stand-in for the proxy: strict about paths and the key."""

    def __init__(self):
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path not in {
            "/v1/models",
            "/v1/chat/completions",
            "/v1/embeddings",
        }:
            return _error(404, "not_found", "unknown endpoint")
        if request.headers.get("authorization") != f"Bearer {_KEY}":
            return _error(401, "invalid_api_key", "missing or wrong key")
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {"id": "qwen-chat", "object": "model", "owned_by": "x"},
                        {"id": "nomic-embed", "object": "model", "owned_by": "x"},
                    ],
                },
            )
        if request.url.path == "/v1/embeddings":
            return httpx.Response(
                200, json={"data": [{"embedding": [0.1, 0.2, 0.3], "index": 0}]}
            )
        return httpx.Response(200, json={"choices": []})


@pytest.fixture
def proxy(monkeypatch):
    fake = _Proxy()
    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(fake), **kw),
    )
    return fake


@pytest.mark.unit
async def test_detection_with_the_key_finds_an_openai_compatible_server(proxy):
    assert await detect_provider(_BASE, _KEY) == ProviderType.LMSTUDIO
    # The Ollama probe's 404 is the only stray request.
    assert set(proxy.paths) <= {"/api/tags", "/v1/models"}


@pytest.mark.unit
async def test_detection_without_the_key_still_sees_the_server_behind_the_401(proxy):
    assert await detect_provider(_BASE, None) == ProviderType.LMSTUDIO


@pytest.mark.unit
@pytest.mark.parametrize("provider", ["auto", "openai"])
async def test_test_connection_reports_the_models(proxy, provider):
    out = await AIProvider().probe_health(
        {"base_url": _BASE, "provider": provider, "api_key": _KEY}
    )
    assert out["ok"] is True
    assert out["detail"] == "2 models available"
    assert set(proxy.paths) <= {"/api/tags", "/v1/models"}


@pytest.mark.unit
async def test_test_connection_with_a_wrong_key_says_so_not_unreachable(proxy):
    out = await AIProvider().probe_health(
        {
            "base_url": _BASE,
            "provider": "auto",
            "api_key": "wrong",  # pragma: allowlist secret
        }
    )
    assert out["ok"] is False
    assert out["detail"] == "HTTP 401"


@pytest.mark.unit
async def test_model_discovery_lists_what_the_proxy_offers(proxy):
    models = await ai_settings_service.fetch_models(
        {"base_url": _BASE, "provider": "auto", "api_key": _KEY}
    )
    assert models["chat"] == ["qwen-chat"]
    assert models["embed"] == ["nomic-embed"]


@pytest.mark.unit
async def test_the_embedding_probe_uses_the_v1_embeddings_path(proxy):
    dim, err = await ai_settings_service.probe_embed_dim(
        {
            "base_url": _BASE,
            "provider": "auto",
            "api_key": _KEY,
            "embed_model": "nomic-embed",
        }
    )
    assert (dim, err) == (3, None)
    assert "/v1/embeddings" in proxy.paths


@pytest.mark.unit
def test_the_dashboard_health_signal_treats_a_401_as_reachable_and_a_503_as_down():
    from app.services import signals

    cfg = MagicMock(base_url=_BASE, provider="auto")

    def run(status):
        with (
            patch("app.services.ai_config.get_chat_config", return_value=cfg),
            patch("requests.get", return_value=MagicMock(status_code=status)) as get,
        ):
            out = signals._get_system_health_signals(MagicMock())
        assert get.call_args.args[0] == f"{_BASE}/v1/models"
        return out

    assert run(401) == []  # the proxy answers, it only wants the key
    assert [s["id"] for s in run(503)] == ["ai-provider-offline"]


@pytest.mark.unit
async def test_test_connection_says_when_the_model_server_behind_the_proxy_is_off(
    monkeypatch,
):
    def handler(request):
        if request.url.path == "/v1/models":
            return httpx.Response(
                503,
                headers={"Retry-After": "5"},
                json={
                    "error": {
                        "message": "model server unreachable",
                        "type": "server_error",
                        "code": "backend_unavailable",
                    }
                },
            )
        return _error(404, "not_found", "unknown endpoint")

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    out = await AIProvider().probe_health(
        {"base_url": _BASE, "provider": "openai", "api_key": _KEY}
    )
    assert out["ok"] is False
    assert "model server behind it" in out["detail"]


@pytest.mark.unit
async def test_test_connection_still_reports_other_503s_by_status(monkeypatch):
    def handler(request):
        return httpx.Response(503, json={"error": {"code": "overloaded"}})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    out = await AIProvider().probe_health(
        {"base_url": _BASE, "provider": "openai", "api_key": _KEY}
    )
    assert out == {"ok": False, "provider": "openai", "detail": "HTTP 503"}


def _proxy_503(code):
    return httpx.Response(
        503,
        headers={"Retry-After": "5"},
        json={"error": {"message": "m", "type": "server_error", "code": code}},
    )


def _serve(monkeypatch, models_answer):
    def handler(request):
        if request.url.path == "/v1/models":
            return models_answer
        return _error(404, "not_found", "unknown endpoint")

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw),
    )


@pytest.mark.unit
async def test_detection_names_a_proxy_whose_model_server_is_off(monkeypatch):
    from app.services.ai_provider import ProxyBackendUnavailable

    _serve(monkeypatch, _proxy_503("backend_unavailable"))
    with pytest.raises(ProxyBackendUnavailable, match="model server behind it"):
        await detect_provider(_BASE, _KEY)


@pytest.mark.unit
async def test_other_503s_stay_the_generic_unreachable_error(monkeypatch):
    from app.services.ai_provider import ProxyBackendUnavailable

    _serve(monkeypatch, _proxy_503("overloaded"))
    with pytest.raises(RuntimeError, match="unreachable") as info:
        await detect_provider(_BASE, _KEY)
    assert not isinstance(info.value, ProxyBackendUnavailable)


@pytest.mark.unit
async def test_a_proxy_that_is_down_is_not_cached_as_a_provider(monkeypatch):
    """get_type must keep detecting once the model server is back."""
    _serve(monkeypatch, _proxy_503("backend_unavailable"))
    provider = AIProvider.for_endpoint(
        "chat", base_url=_BASE, provider="auto", api_key=_KEY
    )
    with pytest.raises(RuntimeError):
        await provider.get_type()
    assert provider._detected_type is None
    _serve(
        monkeypatch,
        httpx.Response(200, json={"object": "list", "data": [{"id": "m"}]}),
    )
    assert await provider.get_type() == ProviderType.LMSTUDIO


@pytest.mark.unit
async def test_model_discovery_behind_a_down_proxy_is_empty_not_an_error(monkeypatch):
    _serve(monkeypatch, _proxy_503("backend_unavailable"))
    models = await ai_settings_service.fetch_models(
        {"base_url": _BASE, "provider": "auto", "api_key": _KEY}
    )
    assert models == {"chat": [], "embed": [], "ocr": []}


@pytest.mark.unit
async def test_test_connection_with_auto_names_the_down_model_server(monkeypatch):
    _serve(monkeypatch, _proxy_503("backend_unavailable"))
    out = await AIProvider().probe_health(
        {"base_url": _BASE, "provider": "auto", "api_key": _KEY}
    )
    assert out == {
        "ok": False,
        "provider": "unknown",
        "detail": "The proxy answers, but the model server behind it cannot be reached.",
    }
