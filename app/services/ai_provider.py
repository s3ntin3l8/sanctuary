import copy
import ipaddress
import json
import logging
from enum import StrEnum
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import httpx

from app.config import AI_API_KEY, AI_BASE_URL, AI_PRIORITY_HEADER, AI_PROVIDER
from app.core.safe_error import describe_exception
from app.services.transient_errors import is_backend_unavailable_response

if TYPE_CHECKING:
    from app.services.ai_config import ChatConfig, EmbedConfig, OcrConfig

logger = logging.getLogger(__name__)


def normalize_base_url(url: str) -> str:
    """Canonical endpoint root: no whitespace, no trailing slash, no `/v1`.

    Every call site appends its own `/v1/...` (or `/api/...` for Ollama), but
    hosted providers document their base URL *with* `/v1`
    (`https://api.openai.com/v1`). Stripping it here keeps both spellings working.
    Only a *trailing* `/v1` goes: gateway paths like `/api/v1/…` stay intact.
    An empty or blank input yields `""`.
    """
    url = url.strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[: -len("/v1")].rstrip("/")
    return url


_LOCAL_SUFFIXES = (".local", ".lan", ".internal", ".home", ".home.arpa")


def is_external_endpoint(base_url: str) -> bool:
    """True if base_url points at the public internet (warn about data egress).

    Trusted (no warning): loopback, RFC1918/ULA private ranges, link-local, and
    ``*.local``-style names and single-label hostnames (``docker-01``, ``ollama``:
    Docker/LAN short names) — i.e. this machine and the user's own LAN. Anything
    that resolves to a public IP or a public DNS name is treated as external.
    """
    host = (urlparse(base_url).hostname or "").lower()
    if not host or host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        # A dotted non-local hostname (public DNS like api.openai.com) is
        # external; a dotless one can only resolve on the local network.
        return "." in host


class AiStreamError(RuntimeError):
    """The model server ended a streamed answer with an error event (a model
    unloaded mid-stream, an overloaded API) instead of finishing it.

    The text received so far is not an answer. It is transient: the same
    request is worth sending again, like a 5xx before the first token."""


PROXY_BACKEND_UNAVAILABLE_TEXT = (
    "The proxy answers, but the model server behind it cannot be reached."
)


class ProxyBackendUnavailable(RuntimeError):
    """A queueing proxy answered, but the model server behind it is off (503
    ``backend_unavailable``). A RuntimeError like every "no endpoint
    responded" failure of ``detect_provider``, so callers that handle that
    handle this the same way; nothing is detected, so nothing is cached."""


def with_interactive_priority(headers: dict[str, str], base_url: str) -> dict[str, str]:
    """``headers`` plus the priority header, for a request a person waits for.

    Only when ``AI_PRIORITY_HEADER`` names one and the endpoint is not external;
    otherwise ``headers`` itself, so nothing changes without the setting. Callers
    are the interactive requests (chat stream, slicing review) only: background
    calls, OCR and the verifier never go through here.
    """
    if not AI_PRIORITY_HEADER or is_external_endpoint(base_url):
        return headers
    return {**headers, AI_PRIORITY_HEADER: "high"}


def openai_compat_headers(api_key: str | None) -> dict[str, str]:
    """Headers for the OpenAI-shaped `/v1/...` surface of any hosted or local server.

    `anthropic-version` is required by Anthropic's API (`/v1/models` answers a
    Bearer request with 400 without it, which made detection call the endpoint
    unreachable) and ignored by every other server.
    """
    headers = {"anthropic-version": _ANTHROPIC_VERSION}
    if api_key and api_key != "not-needed":  # pragma: allowlist secret
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


# Claude 5 models need an explicit output cap; stages that set none get this.
ANTHROPIC_DEFAULT_MAX_TOKENS = 8192
_ANTHROPIC_VERSION = "2023-06-01"
_NO_ANTHROPIC_EMBEDDINGS = (
    "Anthropic has no embeddings API — keep the Embeddings role on a local endpoint."
)


def anthropic_headers(api_key: str | None) -> dict[str, str]:
    """Headers for Anthropic's native Messages API (`x-api-key`, not Bearer)."""
    headers = {"anthropic-version": _ANTHROPIC_VERSION}
    if api_key and api_key != "not-needed":  # pragma: allowlist secret
        headers["x-api-key"] = api_key
    return headers


def models_request(ptype: ProviderType, base_url: str, api_key: str | None):
    """`(url, headers)` of the model-list call for a provider type."""
    if ptype == ProviderType.OLLAMA:
        return f"{base_url}/api/tags", {}
    if ptype == ProviderType.ANTHROPIC:
        # Anthropic paginates (default 20); ask for everything in one page.
        return f"{base_url}/v1/models?limit=1000", anthropic_headers(api_key)
    return f"{base_url}/v1/models", openai_compat_headers(api_key)


def models_in(ptype: ProviderType, data: dict) -> list[str]:
    """Model ids out of a model-list response body."""
    if ptype == ProviderType.OLLAMA:
        return [m["name"] for m in data.get("models", [])]
    return [m["id"] for m in data.get("data", [])]


def sanitize_provider_error(exc: Exception, provider_url: str = "") -> str:
    """Translate provider-side exceptions into actionable user-facing messages.

    Examples:
        ConnectError on :11434 → "Ollama is not running on localhost:11434…"
        HTTPStatusError(401)  → "Authentication failed — check the API key."
        TimeoutException      → "Provider is taking too long to respond…"

    Falls through to `Unexpected error: <ExcClass>` so unknown failures still
    surface a non-leaky message; the raw traceback stays in the server log
    (callers should log before calling this).
    """
    if isinstance(exc, ConnectionRefusedError | httpx.ConnectError):
        if "11434" in provider_url:
            return (
                "Ollama is not running on localhost:11434. "
                "Start it with `ollama serve`."
            )
        if "1234" in provider_url:
            return (
                "LM Studio's local server isn't reachable. "
                "Start the server in LM Studio's Developer tab."
            )
        target = provider_url or "the configured URL"
        return f"Cannot reach provider at {target}."
    if isinstance(exc, httpx.TimeoutException):
        return (
            "Provider is taking too long to respond. "
            "The model may be loading or overloaded."
        )
    if isinstance(exc, httpx.HTTPStatusError):
        s = exc.response.status_code
        if s == 401:
            return "Authentication failed — check the API key."
        if s == 403:
            return "Provider denied access — check key permissions."
        if s == 404:
            return "Model not found on the provider."
        if s == 429:
            return "Rate limited by the provider — wait and retry."
        if s >= 500:
            return f"Provider returned HTTP {s}. May be transient."
        return f"Provider returned HTTP {s}."
    if isinstance(exc, json.JSONDecodeError):
        return "Provider returned non-JSON response — the URL is likely wrong."
    if isinstance(exc, RuntimeError):
        # detect_provider / get_embedding_params_for raise RuntimeError when no
        # endpoint responded on /v1/models or /api/tags — i.e. unreachable.
        return (
            "Endpoint not reachable — check the URL and that the AI server is running."
        )
    return f"Unexpected error: {type(exc).__name__}"


def _make_openai_strict(schema: dict) -> dict:
    """Rewrite a Pydantic-emitted JSON schema to satisfy OpenAI strict mode.

    OpenAI structured-output strict mode requires:
    - Every property of every object listed in `required`.
    - `additionalProperties: false` on every object.

    Pydantic v2 emits optional fields with `default` and an `anyOf [<type>, null]`
    union — which already encodes nullability the way OpenAI wants — but leaves
    them out of `required` and skips `additionalProperties`. We add both,
    walking through `$defs` and nested `properties` as well. The `default` key
    is dropped because OpenAI rejects it under strict mode.

    LMStudio / vLLM / llama.cpp accept the rewrite too — it's a strict superset
    of what they require. Caller passes the result to the OpenAI-compat branch
    so all four backends get the same grammar-enforced shape.
    """
    rewritten = copy.deepcopy(schema)

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                node["required"] = list(node["properties"].keys())
                node["additionalProperties"] = False
            node.pop("default", None)
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for v in node:
                _walk(v)

    _walk(rewritten)
    return rewritten


def _is_free_form_object(node: object) -> bool:
    return (
        isinstance(node, dict)
        and node.get("type") == "object"
        and "properties" not in node
    )


def _make_anthropic_strict(schema: dict) -> dict:
    """`_make_openai_strict` plus: drop free-form object fields.

    Anthropic's structured outputs reject `additionalProperties: true`, which is
    what a bare `dict` field emits (e.g. `_CostDelta.allocation`). Such a field
    cannot be expressed, so it is left out of the schema; the Pydantic model
    defaults it to None.
    """
    pruned = copy.deepcopy(schema)

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                for key in [
                    k
                    for k, v in props.items()
                    if _is_free_form_object(v)
                    or (
                        isinstance(v, dict)
                        and any(_is_free_form_object(o) for o in v.get("anyOf", []))
                    )
                ]:
                    del props[key]
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for v in node:
                _walk(v)

    _walk(pruned)
    return _make_openai_strict(pruned)


class ProviderType(StrEnum):
    OLLAMA = "ollama"
    LMSTUDIO = "lmstudio"
    OPENAI = "openai"
    LLAMACPP = "llamacpp"
    ANTHROPIC = "anthropic"


async def detect_provider(base_url: str, api_key: str | None = None) -> ProviderType:
    """Detect the AI provider by probing endpoints and checking content.

    Ollama is probed first via `/api/tags` (see below); everything else falls
    through to the OpenAI-shaped `/v1/models`.

    LM Studio and llama.cpp's `llama-server` both expose `/v1/models` in the
    OpenAI list shape; llama.cpp distinguishes itself with `owned_by="llamacpp"`
    on each entry (server-models.cpp:1184). The split matters because
    llama.cpp's `response_format` shape is sibling-`schema`, not nested.

    `api_key` lets us probe auth-protected OpenAI-compatible servers (LiteLLM,
    OpenAI, hosted gateways). When unset and we hit a 401 on `/v1/models`, we
    still classify as LMSTUDIO — the server exists and speaks the OpenAI
    surface; auth will be supplied at request time.
    """
    headers = openai_compat_headers(api_key)
    proxy_down = False
    async with httpx.AsyncClient(timeout=5.0) as client:
        # Ollama first: it also serves an OpenAI-compatible /v1/models, so
        # probing that first would label every Ollama server "lmstudio".
        # /api/tags with a `models` list is Ollama-only (others 404 here).
        try:
            resp = await client.get(f"{base_url}/api/tags", headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and "models" in data:
                    return ProviderType.OLLAMA
        except Exception as e:
            logger.debug(f"Ollama probe failed at {base_url}: {describe_exception(e)}")

        try:
            resp = await client.get(f"{base_url}/v1/models", headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and (
                    data.get("object") == "list" or "data" in data
                ):
                    entries = data.get("data") or []
                    # Anthropic entries are `{"type": "model", ...}`; OpenAI-shaped
                    # ones carry `"object": "model"`.
                    if any(
                        isinstance(e, dict) and e.get("type") == "model"
                        for e in entries
                    ):
                        return ProviderType.ANTHROPIC
                    if any(
                        isinstance(e, dict) and e.get("owned_by") == "llamacpp"
                        for e in entries
                    ):
                        return ProviderType.LLAMACPP
                    return ProviderType.LMSTUDIO
            # 401/403: server exists, just needs auth. Anthropic answers in its
            # own `{"type": "error", ...}` envelope; anything else is treated as
            # OpenAI-compatible.
            if resp.status_code in (401, 403):
                try:
                    body = resp.json()
                except Exception:
                    body = None
                if isinstance(body, dict) and body.get("type") == "error":
                    return ProviderType.ANTHROPIC
                return ProviderType.LMSTUDIO
            proxy_down = is_backend_unavailable_response(resp)
        except Exception as e:
            logger.debug(f"OpenAI probe failed at {base_url}: {describe_exception(e)}")

    if proxy_down:
        raise ProxyBackendUnavailable(PROXY_BACKEND_UNAVAILABLE_TEXT)
    raise RuntimeError(
        f"AI provider unreachable: no endpoint responded at {base_url} "
        "(tried /v1/models for LM Studio / llama.cpp and /api/tags for Ollama "
        "— check that your AI server is running)"
    )


def _stream_error_text(error: object) -> str:
    """One line out of the `error` of a stream's error event: a string (LM
    Studio) or an object with `message` (OpenAI shape)."""
    if isinstance(error, dict):
        error = error.get("message") or error.get("type") or error
    return f"AI stream error: {error}"[:300]


class AIProvider:
    def __init__(self, role: str = "chat"):
        self._role = role
        self.base_url = normalize_base_url(AI_BASE_URL)
        self.provider = AI_PROVIDER
        self.api_key = AI_API_KEY
        self.host_name = ""  # "Runs on" of the active instance, if set
        self._detected_type: ProviderType | None = None
        self._user_context: str = ""

    @property
    def host(self) -> str:
        """The host key of this endpoint: the key of its request limit."""
        from app.services.ai_config import host_key

        return host_key(self.base_url, self.host_name)

    @classmethod
    def for_endpoint(
        cls, role: str, *, base_url: str, provider: str, api_key: str
    ) -> AIProvider:
        """A provider bound to one endpoint, independent of the role singletons
        (no user-context preamble, never reloaded from the database)."""
        inst = cls(role=role)
        inst.base_url = normalize_base_url(base_url)
        inst.provider = provider
        inst.api_key = api_key
        return inst

    def reload_from_db(self, db) -> None:
        """Refresh connection config from the active instance for this role."""
        cfg: ChatConfig | EmbedConfig | OcrConfig
        if self._role == "chat":
            from app.services.ai_config import get_chat_config

            cfg = get_chat_config(db)
            self._user_context = cfg.user_context
        elif self._role == "embed":
            from app.services.ai_config import get_embed_config

            cfg = get_embed_config(db)
        elif self._role == "ocr":
            from app.services.ai_config import get_ocr_config

            cfg = get_ocr_config(db)
        else:
            raise ValueError(f"Unknown role {self._role!r}")

        changed = (
            cfg.base_url != self.base_url
            or cfg.provider != self.provider
            or cfg.api_key != self.api_key
        )
        self.base_url = cfg.base_url
        self.provider = cfg.provider
        self.api_key = cfg.api_key
        self.host_name = cfg.host_name
        if changed:
            self._detected_type = None

    async def get_type(self) -> ProviderType:
        if self.provider != "auto":
            return ProviderType(self.provider)
        if not self._detected_type:
            self._detected_type = await detect_provider(self.base_url, self.api_key)
            logger.info(f"Auto-detected AI provider: {self._detected_type}")
        return self._detected_type

    async def get_generate_params(
        self,
        model: str,
        prompt: str,
        system_prompt: str | None = None,
        stream: bool = True,
        options: dict | None = None,
    ) -> dict:
        """Get provider-specific request parameters for text generation."""
        # User-context preamble (e.g. "I'm Björn fighting for custody…") is
        # prepended to the system prompt by default, which is what case-level
        # synthesis (case brief) needs. Per-doc stages opt out via
        # `_include_user_context=False` because the preamble leaks the case
        # narrative into individual document summaries — e.g. an ICBC bank
        # certificate ended up with `required_action="File as supporting
        # evidence in custody proceedings"` because the preamble framed
        # everything as a custody case. The per-doc prompts get the party
        # identities they need from the explicit "Known Party Identity" block
        # in the user prompt, not from this preamble.
        include_user_context = (
            options.get("_include_user_context", True) if options else True
        )
        ctx = self._user_context
        if ctx and include_user_context:
            system_prompt = f"{ctx}\n\n{system_prompt}" if system_prompt else ctx

        ptype = await self.get_type()

        # Meta flags set by call_json_ai. Both are translated below into
        # provider-specific fields and stripped from forwarded options so they
        # don't leak as unknown keys to the server.
        #   _enable_thinking         — Qwen thinking-disable
        #   _response_schema         — JSON schema for grammar-constrained output
        #   _schema_name             — human-readable name for the OpenAI strict-mode envelope
        #   _include_user_context    — handled above; stripped before forwarding
        #   _cache_system            — Anthropic only: cache the system prompt
        enable_thinking = options.get("_enable_thinking", True) if options else True
        response_schema = options.get("_response_schema") if options else None
        schema_name = options.get("_schema_name", "response") if options else "response"

        if ptype == ProviderType.ANTHROPIC:
            # Native Messages API. Claude 5 rejects temperature/top_p, and the
            # rest of the sampler/template knobs are local-model concepts, so
            # none are sent. `max_tokens` is required.
            max_tokens = options.get("max_tokens") if options else None
            if (
                not isinstance(max_tokens, int)
                or isinstance(max_tokens, bool)
                or max_tokens <= 0
            ):
                max_tokens = ANTHROPIC_DEFAULT_MAX_TOKENS
            a_body: dict = {
                "model": model,
                "max_tokens": max_tokens,
                "stream": stream,
                "messages": [{"role": "user", "content": prompt}],
            }
            if system_prompt:
                if options and options.get("_cache_system"):
                    # One text block with a cache breakpoint: the fixed
                    # instructions of a stage are read from the cache by the
                    # next call within five minutes. The user prompt (the
                    # document) differs every call and gets no marker.
                    a_body["system"] = [
                        {
                            "type": "text",
                            "text": system_prompt,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ]
                else:
                    a_body["system"] = system_prompt
            # Whitespace-only stop sequences are a 400.
            stops = [x for x in (options or {}).get("stop") or [] if x.strip()]
            if stops:
                a_body["stop_sequences"] = stops
            if response_schema is not None:
                a_body["output_config"] = {
                    "format": {
                        "type": "json_schema",
                        "schema": _make_anthropic_strict(response_schema),
                    }
                }
            return {
                "url": f"{self.base_url}/v1/messages",
                "json": a_body,
                "headers": anthropic_headers(self.api_key),
            }

        if ptype == ProviderType.OLLAMA:
            full_prompt = f"{system_prompt}\n\n{prompt}" if system_prompt else prompt
            ollama_options = {
                k: v for k, v in (options or {}).items() if not k.startswith("_")
            }
            body: dict = {
                "model": model,
                "prompt": full_prompt,
                "stream": stream,
                "options": ollama_options,
            }
            if not enable_thinking:
                body["think"] = False
            if response_schema is not None:
                # Ollama: schema dict goes directly into top-level `format`.
                body["format"] = response_schema
            return {
                "url": f"{self.base_url}/api/generate",
                "json": body,
                "headers": {},
            }
        else:
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})

            payload: dict = {
                "model": model,
                "messages": messages,
                "stream": stream,
                "temperature": options.get("temperature", 0.1) if options else 0.1,
            }
            max_tokens = options.get("max_tokens") if options else None
            if (
                isinstance(max_tokens, int)
                and not isinstance(max_tokens, bool)
                and max_tokens > 0
            ):
                # LM Studio's "-1 = unlimited" is rejected by hosted APIs, so
                # an unset cap is simply omitted.
                payload["max_tokens"] = max_tokens
            # Hosted OpenAI-compatible APIs 400 on sampler/template fields they
            # don't know; local servers (vLLM, LM Studio, llama.cpp) use them.
            local = not is_external_endpoint(self.base_url)
            if stream:
                # Many OpenAI-compatible gateways (LiteLLM, vLLM) require this
                # to send the final usage chunk at the end of the stream.
                payload["stream_options"] = {"include_usage": True}

            if options:
                # Forward Qwen sampling params that LMStudio / OpenAI-compat accept.
                for key in (
                    "top_p",
                    "top_k",
                    "min_p",
                    "presence_penalty",
                    "frequency_penalty",
                ):
                    if key in ("top_k", "min_p") and not local:
                        continue
                    if key in options:
                        payload[key] = options[key]
                if options.get("stop"):
                    payload["stop"] = options["stop"]
            if not enable_thinking and local:
                # Qwen3.5 vLLM convention — top-level chat_template_kwargs is the
                # *disable* flag, so it is only sent when thinking is off, and
                # only to local servers (hosted APIs reject unknown fields).
                payload["chat_template_kwargs"] = {"enable_thinking": False}
            if response_schema is not None:
                if ptype == ProviderType.LLAMACPP:
                    # llama.cpp: schema is a sibling of `type`, no `name`,
                    # no `strict` (server-models.cpp + chat.cpp parsing).
                    payload["response_format"] = {
                        "type": "json_schema",
                        "schema": response_schema,
                    }
                else:
                    # OpenAI / LM Studio / vLLM: canonical nested envelope with
                    # strict-mode-compatible rewrite. Pydantic v2's default
                    # schema leaves optionals out of `required` and skips
                    # `additionalProperties: false`, both of which OpenAI strict
                    # mode requires; _make_openai_strict adds them recursively.
                    # LM Studio / vLLM accept the rewrite too — it's a superset
                    # of what they require — so all four OpenAI-compat backends
                    # get the same grammar-enforced shape.
                    payload["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {
                            "name": schema_name,
                            "schema": _make_openai_strict(response_schema),
                            "strict": True,
                        },
                    }

            return {
                "url": f"{self.base_url}/v1/chat/completions",
                "json": payload,
                "headers": openai_compat_headers(self.api_key),
            }

    async def get_embedding_params(self, model: str, prompt: str) -> dict:
        """Get provider-specific request parameters for embeddings."""
        ptype = await self.get_type()

        if ptype == ProviderType.ANTHROPIC:
            raise RuntimeError(_NO_ANTHROPIC_EMBEDDINGS)
        if ptype == ProviderType.OLLAMA:
            return {
                "url": f"{self.base_url}/api/embeddings",
                "json": {"model": model, "prompt": prompt},
                "headers": {},
            }
        else:
            return {
                "url": f"{self.base_url}/v1/embeddings",
                "json": {"model": model, "input": prompt},
                "headers": openai_compat_headers(self.api_key),
            }

    async def probe_health(self, config: dict | None = None) -> dict:
        """Check if an AI provider endpoint is reachable.

        Pass config dict with base_url/provider/api_key to probe a specific instance
        without mutating this provider's state.
        """
        if config:
            base_url = normalize_base_url(config.get("base_url", self.base_url))
            provider = config.get("provider", self.provider)
            api_key = config.get("api_key", self.api_key)
            try:
                ptype = (
                    ProviderType(provider)
                    if provider != "auto"
                    else await detect_provider(base_url, api_key)
                )
            except ProxyBackendUnavailable:
                return {
                    "ok": False,
                    "provider": "unknown",
                    "detail": PROXY_BACKEND_UNAVAILABLE_TEXT,
                }
            except Exception as e:
                logger.debug(
                    f"probe_health: detect_provider failed at {base_url}: {describe_exception(e)}"
                )
                return {
                    "ok": False,
                    "provider": "unknown",
                    "detail": sanitize_provider_error(e, base_url),
                }
        else:
            base_url = self.base_url
            api_key = self.api_key
            ptype = await self.get_type()

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                url, headers = models_request(ptype, base_url, api_key)
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    count = len(models_in(ptype, resp.json()))
                    return {
                        "ok": True,
                        "provider": str(ptype),
                        "detail": f"{count} models available",
                    }
            if is_backend_unavailable_response(resp):
                # A queueing proxy that is up while the model server behind it
                # is not: say so, as a connection error would.
                return {
                    "ok": False,
                    "provider": str(ptype),
                    "detail": PROXY_BACKEND_UNAVAILABLE_TEXT,
                }
            return {
                "ok": False,
                "provider": str(ptype),
                "detail": f"HTTP {resp.status_code}",
            }
        except Exception as e:
            logger.debug(
                f"probe_health: {base_url} {ptype} failed: {describe_exception(e)}"
            )
            return {
                "ok": False,
                "provider": str(ptype),
                "detail": sanitize_provider_error(e, base_url),
            }

    @staticmethod
    def _parse_anthropic_line(line: str) -> dict | None:
        """One SSE line of the Messages stream, in the shared chunk shape.

        Usage arrives in two events (input tokens at `message_start`, the final
        output count at `message_delta`); each is emitted as a partial dict and
        the consumer merges them.
        """
        line = line.strip()
        if not line.startswith("data:"):  # `event:` lines repeat the data's type
            return None
        try:
            ev = json.loads(line[len("data:") :].strip())
        except json.JSONDecodeError:
            return None
        kind = ev.get("type")
        if kind == "content_block_delta":
            delta = ev.get("delta") or {}
            return {
                "response": delta.get("text") or "",
                "thinking": delta.get("thinking") or "",
                "done": False,
            }
        if kind == "message_start":
            usage = (ev.get("message") or {}).get("usage") or {}
            # `input_tokens` leaves the cached tokens out; the whole prompt is
            # the three counts together.
            fresh = usage.get("input_tokens") or 0
            cache_read = usage.get("cache_read_input_tokens") or 0
            cache_write = usage.get("cache_creation_input_tokens") or 0
            return {
                "response": "",
                "thinking": "",
                "done": False,
                "usage": {
                    "prompt_tokens": fresh + cache_read + cache_write,
                    "completion_tokens": usage.get("output_tokens", 0),
                    "cache_read_tokens": cache_read,
                    "cache_write_tokens": cache_write,
                },
            }
        if kind == "message_delta":
            usage = ev.get("usage") or {}
            delta = ev.get("delta") or {}
            stop_reason = delta.get("stop_reason")
            result = {
                "response": "",
                "thinking": "",
                "done": False,
                "usage": {"completion_tokens": usage.get("output_tokens", 0)},
                "stop_reason": stop_reason,
            }
            if stop_reason == "refusal":
                details = delta.get("stop_details") or ev.get("stop_details") or {}
                category = (
                    details.get("category") if isinstance(details, dict) else None
                )
                if category:
                    result["refusal_category"] = str(category)[:40]
            return result
        if kind == "message_stop":
            return {"done": True}
        if kind == "error":
            err = ev.get("error") or {}
            raise AiStreamError(
                f"Anthropic stream error: {err.get('type', 'error')}: "
                f"{err.get('message', '')}"[:300]
            )
        return None  # ping, content_block_start/stop

    def parse_stream_line(self, line: str, ptype: ProviderType) -> dict | None:
        """Parse a single line from a streaming response."""
        if not line:
            return None

        if ptype == ProviderType.ANTHROPIC:
            return self._parse_anthropic_line(line)

        if ptype == ProviderType.OLLAMA:
            try:
                data = json.loads(line)
                if isinstance(data, dict) and data.get("error"):
                    # Ollama reports a failure after the first token as a line
                    # `{"error": "..."}` and then ends the stream.
                    raise AiStreamError(_stream_error_text(data["error"]))
                result = {
                    "response": data.get("response", ""),
                    "thinking": data.get("thinking", ""),
                    "done": data.get("done", False),
                }
                if data.get("done_reason"):
                    result["stop_reason"] = data["done_reason"]
                # Ollama token usage
                if "prompt_eval_count" in data or "eval_count" in data:
                    result["usage"] = {
                        "prompt_tokens": data.get("prompt_eval_count", 0),
                        "completion_tokens": data.get("eval_count", 0),
                        "total_tokens": data.get("prompt_eval_count", 0)
                        + data.get("eval_count", 0),
                    }
                return result
            except json.JSONDecodeError:
                return None
        else:
            line = line.strip()
            if line.startswith("data:"):
                data_str = line[len("data:") :].strip()
                if data_str == "[DONE]":
                    return {"done": True}
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    return None
                if isinstance(chunk, dict) and chunk.get("error"):
                    # `event: error` + `data: {"error": ...}`, then no [DONE]
                    # (LM Studio, OpenAI-compatible proxies): the answer so far
                    # is cut off, not complete.
                    raise AiStreamError(_stream_error_text(chunk["error"]))
                # OpenAI-compatible token usage (usually in final chunk)
                usage = chunk.get("usage")
                if isinstance(usage, dict):
                    cached = (usage.get("prompt_tokens_details") or {}).get(
                        "cached_tokens"
                    )
                    if cached is not None:
                        # `prompt_tokens` already is the whole prompt here.
                        usage = {**usage, "cache_read_tokens": cached}

                choices = chunk.get("choices", [])
                if not choices:
                    return {
                        "response": "",
                        "thinking": "",
                        "done": False,
                        "usage": usage,
                    }

                delta = choices[0].get("delta", {})
                content = delta.get("content") or ""
                thinking = (
                    delta.get("reasoning_content") or delta.get("reasoning") or ""
                )

                result = {
                    "response": content,
                    "thinking": thinking,
                    "done": False,
                    "usage": usage,
                }
                if choices[0].get("finish_reason"):
                    result["stop_reason"] = choices[0]["finish_reason"]
                return result
        return None


# Role-specific singletons: chat_provider for generation, embed_provider for
# embeddings, ocr_provider for image-to-markdown extraction (Chandra-class).
chat_provider = AIProvider(role="chat")
embed_provider = AIProvider(role="embed")
ocr_provider = AIProvider(role="ocr")


async def get_embedding_params_for(config: dict, model: str, prompt: str) -> dict:
    """Build embedding request params from a config dict without touching singletons.

    Raises RuntimeError if the provider endpoint is unreachable.
    """
    base_url = normalize_base_url(config.get("base_url", ""))
    api_key = config.get("api_key", "not-needed")
    provider = config.get("provider", "auto")

    ptype = (
        await detect_provider(base_url, api_key)
        if provider == "auto"
        else ProviderType(provider)
    )

    if ptype == ProviderType.ANTHROPIC:
        raise RuntimeError(_NO_ANTHROPIC_EMBEDDINGS)
    if ptype == ProviderType.OLLAMA:
        return {
            "url": f"{base_url}/api/embeddings",
            "json": {"model": model, "prompt": prompt},
            "headers": {},
        }
    else:
        return {
            "url": f"{base_url}/v1/embeddings",
            "json": {"model": model, "input": prompt},
            "headers": openai_compat_headers(api_key),
        }
