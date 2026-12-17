"""What a model server's error answer says about waiting and trying again.

One place for the rules the chat calls (``intelligence/_ai_call``) and the OCR
page calls (``ingestion/chandra_extractor``) share, so the two never disagree on
what is transient. A leaf module: it imports nothing from the app.
"""

from __future__ import annotations

import json
import re

import httpx

# LM Studio (directly, or behind a LiteLLM proxy that normalises the bodies to
# BadRequestError / MidStreamFallbackError) answers some operational-warmup
# conditions with a 4xx although they clear within seconds: the model is being
# loaded, was unloaded under a running request, or has not started loading.
TRANSIENT_BACKEND_MARKERS = (
    "Failed to load model",
    "Model has not started loading",
    "Model unloaded",
    "MidStreamFallbackError",
    "Lm_studioException",
)

# A queueing proxy says "try again in N seconds" with Retry-After on a 503. A
# long answer is not obeyed in full: past this the normal backoff is shorter
# than the server's wish and the wait would hold a worker for too long.
RETRY_AFTER_CAP_SECONDS = 60.0

# How much of an error body is looked at; a model server's error text is short.
_BODY_PEEK_CHARS = 2000

_RE_DELTA_SECONDS = re.compile(r"\d{1,6}")


def has_transient_backend_marker(text: str) -> bool:
    """True when ``text`` carries a marker of a model that is loading, unloading
    or restarting: worth a retry like a 5xx, unlike a genuine client error."""
    return any(m in text for m in TRANSIENT_BACKEND_MARKERS)


def response_error_text(response: httpx.Response) -> str:
    """The start of an already-read response's body, "" when it cannot be read
    (a streamed body that was never read, a body that is not text)."""
    try:
        return response.text[:_BODY_PEEK_CHARS]
    except Exception:  # noqa: BLE001 — ResponseNotRead, decoding errors
        return ""


def retry_after_seconds(response: httpx.Response) -> float | None:
    """The wait a 503 asks for, in seconds, capped at ``RETRY_AFTER_CAP_SECONDS``.

    None for any other status, a missing header, or a value that is not a plain
    count of seconds (an HTTP date is not obeyed; ``float()`` would also accept
    ``nan`` and ``inf``)."""
    if response.status_code != 503:
        return None
    value = response.headers.get("Retry-After")
    if value is None or not _RE_DELTA_SECONDS.fullmatch(value.strip()):
        return None
    return min(float(value.strip()), RETRY_AFTER_CAP_SECONDS)


def retry_wait_seconds(exc: BaseException, backoff: float) -> float:
    """How long to wait before the next attempt: the backoff, or the longer wait
    a 503's Retry-After asks for."""
    if isinstance(exc, httpx.HTTPStatusError):
        asked = retry_after_seconds(exc.response)
        if asked is not None:
            return max(backoff, asked)
    return backoff


# A queueing proxy answers 503 with this code when the model server behind it
# cannot be reached (switched off): to the caller the same situation as a
# connection error without the proxy.
BACKEND_UNAVAILABLE_CODE = "backend_unavailable"


def is_backend_unavailable_response(response: httpx.Response) -> bool:
    """True for a 503 whose OpenAI-style error body has the code
    ``backend_unavailable``."""
    if response.status_code != 503:
        return False
    try:
        error = json.loads(response_error_text(response)).get("error")
    except ValueError, AttributeError:
        return False
    return isinstance(error, dict) and error.get("code") == BACKEND_UNAVAILABLE_CODE


def is_backend_unavailable(exc: BaseException) -> bool:
    """True when the model server cannot be reached: a connection error, or a
    proxy's 503 ``backend_unavailable``."""
    if isinstance(exc, httpx.HTTPStatusError):
        return is_backend_unavailable_response(exc.response)
    return isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)
