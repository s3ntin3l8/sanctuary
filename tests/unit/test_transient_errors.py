"""The shared rules for a model server's transient errors."""

import json

import httpx
import pytest

from app.services.intelligence._ai_call import is_transient_backend_error
from app.services.transient_errors import (
    RETRY_AFTER_CAP_SECONDS,
    has_transient_backend_marker,
    response_error_text,
    retry_after_seconds,
    retry_wait_seconds,
)


def _response(status, headers=None, text=""):
    return httpx.Response(
        status,
        headers=headers,
        text=text,
        request=httpx.Request("POST", "http://x/v1/chat/completions"),
    )


def _status_error(response):
    return httpx.HTTPStatusError("boom", request=response.request, response=response)


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        '{"error":"Model unloaded."}',
        "Failed to load model",
        "Model has not started loading",
        "MidStreamFallbackError: x",
        "Lm_studioException - y",
    ],
)
def test_the_markers_are_recognised(text):
    assert has_transient_backend_marker(text) is True


@pytest.mark.unit
@pytest.mark.parametrize("text", ["", "bad request", '{"error":"context length"}'])
def test_ordinary_error_text_has_no_marker(text):
    assert has_transient_backend_marker(text) is False


@pytest.mark.unit
def test_the_chat_side_uses_the_same_rule():
    exc = _status_error(_response(400))
    exc.args = ("HTTP 400 Model unloaded.",)
    assert is_transient_backend_error(exc) is True


@pytest.mark.unit
def test_response_error_text_reads_the_loaded_body_and_survives_a_missing_one():
    assert response_error_text(_response(400, text="Model unloaded.")) == (
        "Model unloaded."
    )
    streamed = httpx.Response(
        400,
        stream=httpx.ByteStream(b"never read"),
        request=httpx.Request("POST", "http://x"),
    )
    assert response_error_text(streamed) == ""  # ResponseNotRead is not raised


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "header", "expected"),
    [
        (503, "7", 7.0),
        (503, " 7 ", 7.0),
        (503, "0", 0.0),
        (503, "60", 60.0),
        (503, "61", RETRY_AFTER_CAP_SECONDS),
        (503, "100000", RETRY_AFTER_CAP_SECONDS),
        (503, None, None),
        (503, "", None),
        (503, "nan", None),
        (503, "inf", None),
        (503, "-5", None),
        (503, "1.5", None),
        (503, "1e3", None),
        (503, "Wed, 21 Oct 2026 07:28:00 GMT", None),
        (429, "30", None),  # only a 503 is the proxy's "come back later"
        (500, "30", None),
        (200, "30", None),
    ],
)
def test_retry_after_is_a_capped_count_of_seconds_on_a_503_only(
    status, header, expected
):
    headers = {} if header is None else {"Retry-After": header}
    assert retry_after_seconds(_response(status, headers)) == expected


@pytest.mark.unit
def test_the_wait_is_the_longer_of_backoff_and_retry_after():
    asked = _status_error(_response(503, {"Retry-After": "20"}))
    assert retry_wait_seconds(asked, 2.0) == 20.0
    assert retry_wait_seconds(asked, 30.0) == 30.0
    assert retry_wait_seconds(_status_error(_response(503)), 4.0) == 4.0
    assert retry_wait_seconds(httpx.ConnectError("refused"), 4.0) == 4.0


def _proxy_503(code):
    return _response(
        503,
        {"Retry-After": "5"},
        text=json.dumps({"error": {"message": "m", "code": code}}),
    )


@pytest.mark.unit
def test_a_proxy_503_backend_unavailable_counts_as_an_unreachable_server():
    from app.services.transient_errors import (
        is_backend_unavailable,
        is_backend_unavailable_response,
    )

    assert is_backend_unavailable_response(_proxy_503("backend_unavailable"))
    assert is_backend_unavailable(_status_error(_proxy_503("backend_unavailable")))
    assert is_backend_unavailable(httpx.ConnectError("refused"))
    assert is_backend_unavailable(httpx.ConnectTimeout("slow"))


@pytest.mark.unit
@pytest.mark.parametrize(
    "response",
    [
        _proxy_503("model_lost"),
        _proxy_503("overloaded"),
        _response(502, text='{"error":{"code":"backend_unavailable"}}'),
        _response(503, text="<html>nope</html>"),
        _response(503, text='{"error":"backend_unavailable"}'),
        _response(503, text="[1]"),
        _response(503),
    ],
)
def test_other_503s_are_not_an_unreachable_server(response):
    from app.services.transient_errors import (
        is_backend_unavailable,
        is_backend_unavailable_response,
    )

    assert not is_backend_unavailable_response(response)
    assert not is_backend_unavailable(_status_error(response))
