"""A streamed answer that ends with an error, or whose connection breaks, is a
failure to retry, never a (partial) answer: pipeline calls and the chat stream."""

import contextlib
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.models.database import Document
from app.models.enums import OriginatorType
from app.repositories.chat import ChatRepository
from app.services import auth_service
from app.services.ai_provider import AiStreamError, ProviderType, chat_provider
from app.services.chat.chat_service import stream_answer
from app.services.intelligence import _ai_call

_TOKEN = 'data: {"choices":[{"delta":{"content":"Der Beklagte "}}]}'
_TOKEN_2 = 'data: {"choices":[{"delta":{"content":"hat bezahlt."}}]}'
_FINISH = 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'
# LM Studio: an error event, then the stream just ends (no [DONE]).
_ERROR_EVENT = ["event: error", 'data: {"error":{"message":"Model unloaded."}}']


def _sse(*lines: str) -> bytes:
    return ("\n".join(lines) + "\n").encode()


# --- the parser ------------------------------------------------------------


@pytest.mark.unit
def test_openai_error_event_raises_a_stream_error():
    assert (
        chat_provider.parse_stream_line("event: error", ProviderType.LMSTUDIO) is None
    )
    with pytest.raises(AiStreamError, match="Model unloaded"):
        chat_provider.parse_stream_line(_ERROR_EVENT[1], ProviderType.LMSTUDIO)


@pytest.mark.unit
def test_openai_error_event_with_a_plain_string_error_raises():
    with pytest.raises(AiStreamError, match="Model unloaded"):
        chat_provider.parse_stream_line(
            'data: {"error":"Model unloaded."}', ProviderType.OPENAI
        )


@pytest.mark.unit
def test_ollama_error_line_raises():
    with pytest.raises(AiStreamError, match="llama runner terminated"):
        chat_provider.parse_stream_line(
            '{"error":"llama runner terminated"}', ProviderType.OLLAMA
        )


@pytest.mark.unit
def test_anthropic_error_event_is_a_stream_error():
    with pytest.raises(AiStreamError, match="overloaded_error"):
        chat_provider.parse_stream_line(
            'data: {"type":"error","error":{"type":"overloaded_error","message":"x"}}',
            ProviderType.ANTHROPIC,
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("line", "ptype", "expected"),
    [
        (_TOKEN, ProviderType.LMSTUDIO, {"response": "Der Beklagte "}),
        ("data: [DONE]", ProviderType.LMSTUDIO, {"done": True}),
        ('data: {"error":null,"choices":[]}', ProviderType.LMSTUDIO, {"response": ""}),
        (
            '{"response":"x","done":false,"error":""}',
            ProviderType.OLLAMA,
            {"response": "x"},
        ),
    ],
)
def test_ordinary_lines_are_not_errors(line, ptype, expected):
    chunk = chat_provider.parse_stream_line(line, ptype)
    assert chunk is not None
    for key, value in expected.items():
        assert chunk[key] == value


# --- the pipeline call (_stream_response) -----------------------------------


class _Body(httpx.SyncByteStream):
    """A response body that yields ``chunks`` and then fails (or just ends)."""

    def __init__(self, chunks: list[bytes], fail: Exception | None = None):
        self._chunks = chunks
        self._fail = fail

    def __iter__(self):
        yield from self._chunks
        if self._fail is not None:
            raise self._fail


def _run_stream_response(body: _Body, tmp_path):
    def handler(request):
        return httpx.Response(200, stream=body)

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
        return _ai_call._stream_response(
            params={"url": "http://x/v1/chat/completions", "json": {}, "headers": {}},
            ptype=ProviderType.LMSTUDIO,
            debug_label="doc:1:enrich",
            resolved_model="m",
            ingest_batch_id=None,
        )


@pytest.mark.unit
def test_a_stream_that_ends_with_an_sse_error_raises_instead_of_returning_the_text(
    tmp_path,
):
    body = _Body([_sse(_TOKEN, *_ERROR_EVENT)])
    with pytest.raises(AiStreamError, match="Model unloaded"):
        _run_stream_response(body, tmp_path)


@pytest.mark.unit
def test_the_run_index_records_the_stream_error_in_one_line(tmp_path):
    body = _Body([_sse(_TOKEN, *_ERROR_EVENT)])
    with (
        patch.object(_ai_call, "record_run") as record,
        pytest.raises(AiStreamError),
    ):
        _run_stream_response(body, tmp_path)
    assert record.call_args.kwargs["status"] == "error"
    assert record.call_args.kwargs["error"] == "AI stream error: Model unloaded."


@pytest.mark.unit
@pytest.mark.parametrize(
    "failure",
    [
        httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body"
        ),
        httpx.ReadError("connection reset"),
    ],
)
def test_a_connection_that_breaks_mid_stream_raises(tmp_path, failure):
    body = _Body([_sse(_TOKEN)], fail=failure)
    with pytest.raises(type(failure)):
        _run_stream_response(body, tmp_path)


@pytest.mark.unit
def test_a_complete_stream_still_returns_its_text(tmp_path):
    body = _Body([_sse(_TOKEN, _TOKEN_2, _FINISH, "data: [DONE]")])
    text, _thinking, cut_off = _run_stream_response(body, tmp_path)
    assert text == "Der Beklagte hat bezahlt."
    assert cut_off is False


@pytest.mark.unit
def test_a_stream_with_a_finish_reason_but_no_done_is_not_an_error(tmp_path):
    """Not every provider sends [DONE]; a missing one alone is no failure."""
    body = _Body([_sse(_TOKEN, _TOKEN_2, _FINISH)])
    text, _thinking, _cut = _run_stream_response(body, tmp_path)
    assert text == "Der Beklagte hat bezahlt."


# --- the chat stream --------------------------------------------------------


async def _chat_tokens(db_session, sample_case, monkeypatch, lines: bytes, fail=None):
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
    monkeypatch.setattr(
        chat_provider, "get_type", AsyncMock(return_value=ProviderType.LMSTUDIO)
    )
    monkeypatch.setattr(
        chat_provider,
        "get_generate_params",
        AsyncMock(
            return_value={
                "url": "http://fake/v1/chat/completions",
                "json": {},
                "headers": {},
            }
        ),
    )

    class _AsyncBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield lines
            if fail is not None:
                raise fail

    def handler(request):
        return httpx.Response(200, stream=_AsyncBody())

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    tokens = [chunk async for chunk in stream_answer(conv, "hi", db_session)]
    return tokens, conv, ChatRepository(db_session)


@pytest.mark.unit
async def test_chat_stream_that_ends_with_an_error_shows_the_user_an_error(
    db_session, sample_case, monkeypatch
):
    tokens, _conv, _repo = await _chat_tokens(
        db_session, sample_case, monkeypatch, _sse(_TOKEN, *_ERROR_EVENT)
    )
    joined = "".join(tokens)
    assert "Der Beklagte" in joined  # what arrived before the error is shown …
    assert "Stream error" in joined  # … and so is the failure


@pytest.mark.unit
async def test_chat_stream_whose_connection_breaks_shows_the_user_an_error(
    db_session, sample_case, monkeypatch
):
    tokens, _conv, _repo = await _chat_tokens(
        db_session,
        sample_case,
        monkeypatch,
        _sse(_TOKEN),
        fail=httpx.RemoteProtocolError("incomplete chunked read"),
    )
    assert "Stream error" in "".join(tokens)


@pytest.mark.unit
async def test_a_chat_answer_cut_off_by_an_error_is_stored_with_the_notice(
    db_session, sample_case, monkeypatch
):
    """Reloading the conversation must not show the cut text as a full answer."""
    _tokens, conv, repo = await _chat_tokens(
        db_session, sample_case, monkeypatch, _sse(_TOKEN, *_ERROR_EVENT)
    )
    stored = [m for m in repo.messages(conv.id) if m.role == "assistant"]
    assert stored and "Stream error" in stored[-1].content


@pytest.mark.unit
async def test_a_complete_chat_answer_is_stored_without_a_notice(
    db_session, sample_case, monkeypatch
):
    tokens, conv, repo = await _chat_tokens(
        db_session,
        sample_case,
        monkeypatch,
        _sse(_TOKEN, _TOKEN_2, _FINISH, "data: [DONE]"),
    )
    assert "Stream error" not in "".join(tokens)
    stored = [m for m in repo.messages(conv.id) if m.role == "assistant"]
    assert stored[-1].content == "Der Beklagte hat bezahlt."
    assert json.dumps(tokens)  # tokens are SSE strings
