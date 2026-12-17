"""Unit tests for extract_with_chandra's concurrency wiring.

Focus: the OCR-concurrency changes — `max_workers` no longer a hardcoded
constant but a caller-supplied value, and each page acquires the global
`request_slots.request_slot()` limit around its HTTP call (nested inside the
existing per-document `model_gate("chandra")` hold). The HTTP call itself,
Redis, and PDF rendering are all mocked — this is not an integration test.
"""

import contextlib
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest

from app.services.ai_config import OcrConfig
from app.services.ingestion.chandra_extractor import (
    DEFAULT_PAGE_WORKERS,
    extract_with_chandra,
)

_OCR_CFG = OcrConfig(
    id="ocr-1",
    label="test",
    base_url="http://ocr.local",
    provider="openai",
    api_key="not-needed",  # pragma: allowlist secret
    ocr_model="chandra-ocr-2",
)


@contextlib.contextmanager
def _fake_gate(*_args, **_kwargs):
    yield "sentinel"


def _patch_render(page_count: int, rendered: list | None = None):
    """Patch page counting + lazy rendering for a ``page_count``-page document."""
    pngs = [f"page-{i}".encode() for i in range(page_count)]

    def _gen(*_a, **_k):
        for png in pngs:
            if rendered is not None:
                rendered.append(png)
            yield png

    stack = contextlib.ExitStack()
    stack.enter_context(
        patch(
            "app.services.ingestion.chandra_extractor._page_count",
            return_value=page_count,
        )
    )
    stack.enter_context(
        patch(
            "app.services.ingestion.chandra_extractor._render_pages",
            side_effect=_gen,
        )
    )
    return stack


def _patch_common(page_count: int):
    """Patch rendering + HTTP + both gates; return (render_mock, ocr_page_mock, slot_mock)."""
    render = _patch_render(page_count)
    ocr_page = patch(
        "app.services.ingestion.chandra_extractor._ocr_one_page",
        return_value="<p>hi</p>",
    )
    gate = patch(
        "app.services.ingestion.chandra_extractor.model_gate", side_effect=_fake_gate
    )
    slot_mock = MagicMock(side_effect=_fake_gate)
    slot = patch("app.services.ingestion.chandra_extractor.request_slot", slot_mock)
    return render, ocr_page, gate, slot, slot_mock


@pytest.mark.unit
def test_default_max_workers_is_four():
    """DEFAULT_PAGE_WORKERS now matches the OCR-concurrency setting's default."""
    assert DEFAULT_PAGE_WORKERS == 4


@pytest.mark.unit
def test_ocr_slot_acquired_once_per_page():
    render, ocr_page, gate, slot, slot_mock = _patch_common(page_count=3)
    with render, ocr_page, gate, slot:
        result = extract_with_chandra("doc.pdf", ocr_config=_OCR_CFG, max_workers=8)
    assert slot_mock.call_count == 3
    assert result["metadata"]["pages"] == 3
    assert result["metadata"]["page_failures"] == []


@pytest.mark.unit
def test_max_workers_param_overrides_default():
    """A caller-supplied max_workers (e.g. from ai_config.ocr_host_limit) is honored,
    not silently clamped back to DEFAULT_PAGE_WORKERS."""
    render, ocr_page, gate, slot, slot_mock = _patch_common(page_count=2)
    with (
        render,
        ocr_page,
        gate,
        slot,
        patch(
            "app.services.ingestion.chandra_extractor.ThreadPoolExecutor",
            wraps=ThreadPoolExecutor,
        ) as pool_cls,
    ):
        result = extract_with_chandra("doc.pdf", ocr_config=_OCR_CFG, max_workers=2)
    pool_cls.assert_called_once_with(max_workers=2)
    assert result["metadata"]["page_failures"] == []


@pytest.mark.unit
def test_workers_capped_at_page_count_even_with_higher_setting():
    """A 1-page doc with OCR concurrency=4 still only spins up 1 thread —
    the page-level global slot semaphore (not this pool) is what lets other
    documents fill the remaining 3 slots."""
    render, ocr_page, gate, slot, slot_mock = _patch_common(page_count=1)
    with (
        render,
        ocr_page,
        gate,
        slot,
        patch(
            "app.services.ingestion.chandra_extractor.ThreadPoolExecutor",
            wraps=ThreadPoolExecutor,
        ) as pool_cls,
    ):
        extract_with_chandra("doc.pdf", ocr_config=_OCR_CFG, max_workers=4)
    pool_cls.assert_called_once_with(max_workers=1)


@pytest.mark.unit
def test_model_gate_held_once_for_whole_document_not_per_page():
    render, ocr_page, gate, slot, slot_mock = _patch_common(page_count=5)
    with render, ocr_page, gate as gate_mock, slot:
        extract_with_chandra("doc.pdf", ocr_config=_OCR_CFG, max_workers=8)
    gate_mock.assert_called_once_with(
        "chandra", host="ocr.local", label="chandra-extract:doc.pdf"
    )


@pytest.mark.unit
def test_document_deadline_returns_partial_result_for_pages_still_in_flight():
    """PR3b: a many-page document has no overall wall-clock cap otherwise —
    each page's own httpx timeout only bounds that one page. A document_
    deadline that elapses while some pages are still in flight must return
    the pages that did complete plus a failure marker for the rest, rather
    than blocking until every page is done -- verified here by elapsed wall
    time, not just by the result's contents (a `pool.shutdown(wait=True)`
    regression would still produce the same result, just slowly)."""
    import threading
    import time

    page_count = 3
    slow_page_block_seconds = 5.0
    release = threading.Event()
    pngs = [f"page-{i}".encode() for i in range(page_count)]
    slow_png = pngs[-1]

    def _one_slow_page(png_bytes, *, url, headers, model, timeout):
        if png_bytes == slow_png:
            # Blocks well past document_deadline below, simulating a page
            # call still in flight when the document-level budget runs out;
            # the other two pages return immediately.
            release.wait(timeout=slow_page_block_seconds)
            return "<p>late</p>"
        return "<p>fast</p>"

    with (
        _patch_render(page_count),
        patch(
            "app.services.ingestion.chandra_extractor._ocr_one_page",
            side_effect=_one_slow_page,
        ),
        patch(
            "app.services.ingestion.chandra_extractor.model_gate",
            side_effect=_fake_gate,
        ),
        patch(
            "app.services.ingestion.chandra_extractor.request_slot",
            side_effect=_fake_gate,
        ),
    ):
        started = time.perf_counter()
        try:
            result = extract_with_chandra(
                "doc.pdf",
                ocr_config=_OCR_CFG,
                max_workers=page_count,
                document_deadline=1.0,
            )
        finally:
            elapsed = time.perf_counter() - started
            release.set()

    # Must return once its own document_deadline passes, not once the slow
    # page's block eventually clears -- the whole point of not doing a
    # blocking pool.shutdown(wait=True).
    assert elapsed < slow_page_block_seconds / 2
    assert result["metadata"]["pages"] == page_count
    assert result["metadata"]["page_failures"] == [page_count]
    assert "document deadline exceeded" in result["content"]
    assert result["content"].count("fast") == page_count - 1


@pytest.mark.unit
def test_only_a_bounded_window_of_pages_is_rendered_ahead_of_ocr():
    """The point of #141: a 40-page scan must not have 40 PNGs in memory. With
    2 workers, page N+2 is not rendered until an earlier page's OCR finished."""
    import threading

    rendered: list[bytes] = []
    gate_open = threading.Event()
    started = threading.Semaphore(0)

    def _blocked_page(png_bytes, *, url, headers, model, timeout):
        started.release()
        gate_open.wait(timeout=10)
        return "<p>x</p>"

    result: dict = {}

    def _run():
        with (
            _patch_render(8, rendered),
            patch(
                "app.services.ingestion.chandra_extractor._ocr_one_page",
                side_effect=_blocked_page,
            ),
            patch(
                "app.services.ingestion.chandra_extractor.model_gate",
                side_effect=_fake_gate,
            ),
            patch(
                "app.services.ingestion.chandra_extractor.request_slot",
                side_effect=_fake_gate,
            ),
        ):
            result["r"] = extract_with_chandra(
                "doc.pdf", ocr_config=_OCR_CFG, max_workers=2
            )

    t = threading.Thread(target=_run)
    t.start()
    assert started.acquire(timeout=10) and started.acquire(timeout=10)
    # Two pages are mid-OCR (blocked); the producer must be waiting, not racing ahead.
    import time

    time.sleep(0.5)
    assert len(rendered) == 2, f"rendered {len(rendered)} pages ahead of OCR"

    gate_open.set()
    t.join(timeout=20)
    assert len(rendered) == 8
    assert result["r"]["metadata"]["pages"] == 8
    assert result["r"]["metadata"]["page_failures"] == []
    assert [c["meta"]["page"] for c in result["r"]["chunks"]] == list(range(1, 9))


@pytest.mark.unit
def test_pages_not_started_before_the_deadline_are_reported_incomplete():
    import threading

    release = threading.Event()

    def _slow(png_bytes, *, url, headers, model, timeout):
        release.wait(timeout=5)
        return "<p>late</p>"

    try:
        with (
            _patch_render(6),
            patch(
                "app.services.ingestion.chandra_extractor._ocr_one_page",
                side_effect=_slow,
            ),
            patch(
                "app.services.ingestion.chandra_extractor.model_gate",
                side_effect=_fake_gate,
            ),
            patch(
                "app.services.ingestion.chandra_extractor.request_slot",
                side_effect=_fake_gate,
            ),
            pytest.raises(Exception, match="All 6 pages failed"),
        ):
            extract_with_chandra(
                "doc.pdf", ocr_config=_OCR_CFG, max_workers=2, document_deadline=0.5
            )
    finally:
        release.set()


@pytest.mark.unit
def test_render_pages_streams_real_pdf_pages_and_closes_handles(tmp_path):
    import pypdfium2 as pdfium

    from app.services.ingestion.chandra_extractor import _page_count, _render_pages

    doc = pdfium.PdfDocument.new()
    for _ in range(3):
        doc.new_page(100, 100)
    path = tmp_path / "three.pdf"
    doc.save(str(path))
    doc.close()

    assert _page_count(str(path)) == 3
    gen = _render_pages(str(path), dpi=50)
    first = next(gen)
    assert first.startswith(b"\x89PNG")
    gen.close()  # stopping early must not leak the PDF handle or raise

    assert len(list(_render_pages(str(path), dpi=50))) == 3


@pytest.mark.unit
def test_pages_the_second_ocr_cannot_corroborate_are_flagged():
    render, ocr_page, gate, slot, _ = _patch_common(page_count=2)
    readings = iter(["hi", "nothing alike at all in this reading"])
    with (
        render,
        gate,
        slot,
        patch(
            "app.services.ingestion.chandra_extractor._ocr_one_page",
            side_effect=[
                "<p>hi</p>",
                "<p>Wohnplatz Schultgasse Sicherung Wärmeanwendungen Muniba</p>",
            ],
        ),
        patch(
            "app.services.ingestion.ocr_crosscheck.second_opinion",
            side_effect=lambda _png: next(readings),
        ),
        patch("app.services.ingestion.chandra_extractor.ThreadPoolExecutor") as pool,
    ):
        pool.return_value.submit.side_effect = lambda fn, arg: _done(fn(arg))
        result = extract_with_chandra("doc.pdf", ocr_config=_OCR_CFG, max_workers=1)
    chunks = result["chunks"]
    assert "crosscheck" in chunks[0]["meta"] and "crosscheck" in chunks[1]["meta"]
    assert result["metadata"]["ocr_unverified_pages"] == [2]
    assert result["metadata"]["ocr_crosscheck_unavailable"] is False
    assert "wohnplatz" in chunks[1]["meta"]["crosscheck"]["unsupported"]


@pytest.mark.unit
def test_a_failed_second_ocr_never_fails_extraction():
    render, ocr_page, gate, slot, _ = _patch_common(page_count=2)
    with (
        render,
        ocr_page,
        gate,
        slot,
        patch(
            "app.services.ingestion.ocr_crosscheck.second_opinion", return_value=None
        ),
    ):
        result = extract_with_chandra("doc.pdf", ocr_config=_OCR_CFG, max_workers=2)
    assert result["metadata"]["ocr_unverified_pages"] == []
    # "not checked" is distinguishable from "all clear"
    assert result["metadata"]["ocr_crosscheck_unavailable"] is True
    assert all("crosscheck" not in c["meta"] for c in result["chunks"])
    assert result["metadata"]["page_failures"] == []


@pytest.mark.unit
def test_a_failed_page_placeholder_carries_no_exception_text():
    render, _, gate, slot, _ = _patch_common(page_count=2)
    with (
        render,
        gate,
        slot,
        patch(
            "app.services.ingestion.chandra_extractor._ocr_one_page",
            side_effect=[ValueError("SENTINEL --> injected"), "<p>hi</p>"],
        ),
        patch(
            "app.services.ingestion.ocr_crosscheck.second_opinion", return_value=None
        ),
        patch("app.services.ingestion.chandra_extractor.ThreadPoolExecutor") as pool,
    ):
        pool.return_value.submit.side_effect = lambda fn, arg: _done(fn(arg))
        result = extract_with_chandra("doc.pdf", ocr_config=_OCR_CFG, max_workers=1)
    assert "SENTINEL" not in result["content"]
    assert "injected" not in result["content"]
    chunks = result["chunks"]
    assert chunks[0]["text"] == "<!-- chandra page 1 failed: ValueError -->"
    assert chunks[0]["meta"]["failed"] is True
    assert result["metadata"]["page_failures"] == [1]


@pytest.mark.unit
def test_thinking_monologue_is_sanitized_from_ocr_output():
    from app.services.ingestion.chandra_extractor import (
        _html_to_markdown,
        _sanitize_ocr_text,
    )

    raw_chatter = (
        "<think>Looking at the document...</think>\n"
        "The user wants me to extract the text from the document. I see two main blocks of text: a paragraph about returning after a hearing and a closing with friendly regards, followed by a signature block identifying Andreas Funk as a lawyer.\n\n"
        "<p>Nach Auskunftserteilung kommen wir unaufgefordert auf die Angelegenheit zurück und verbleiben</p>\n"
        "<p>I will return after the hearing.</p>\n"
        "<p>mit freundlichen kollegialen Grüßen</p>\n"
        "<p>Andreas Funk<br>Rechtsanwalt</p>"
    )
    cleaned = _sanitize_ocr_text(raw_chatter)
    assert "<think>" not in cleaned
    assert "The user wants me to extract" not in cleaned
    assert "Nach Auskunftserteilung" in cleaned
    assert "I will return after the hearing." in cleaned

    md = _html_to_markdown(raw_chatter)
    assert "The user wants me to extract" not in md
    assert "Nach Auskunftserteilung kommen wir unaufgefordert" in md
    assert "I will return after the hearing." in md
    assert "Andreas Funk" in md


def _done(value):
    from concurrent.futures import Future

    fut: Future = Future()
    fut.set_result(value)
    return fut


# ---------------------------------------------------------------------------
# Page retries (stubbed HTTP transport)
# ---------------------------------------------------------------------------

_OK_BODY = {"choices": [{"message": {"content": "<p>page text</p>"}}]}


def _run_with_transport(handler, *, page_count=1, backoff=0.01, **kwargs):
    """Run extract_with_chandra against an httpx.MockTransport ``handler``."""
    import httpx

    real_client = httpx.Client

    def _client(**kw):
        return real_client(transport=httpx.MockTransport(handler), **kw)

    with (
        _patch_render(page_count),
        patch("httpx.Client", side_effect=_client),
        patch(
            "app.services.ingestion.chandra_extractor.model_gate",
            side_effect=_fake_gate,
        ),
        patch(
            "app.services.ingestion.chandra_extractor.request_slot",
            side_effect=_fake_gate,
        ),
        patch(
            "app.services.ingestion.chandra_extractor."
            "CHANDRA_PAGE_RETRY_BACKOFF_SECONDS",
            backoff,
        ),
        patch(
            "app.services.ingestion.ocr_crosscheck.second_opinion", return_value=None
        ),
    ):
        kwargs.setdefault("ocr_config", _OCR_CFG)
        return extract_with_chandra("doc.pdf", max_workers=1, **kwargs)


@pytest.mark.unit
def test_a_page_that_fails_once_with_503_is_retried_and_succeeds():
    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json=_OK_BODY)

    result = _run_with_transport(handler)
    assert len(calls) == 2
    assert result["metadata"]["page_failures"] == []
    assert "page text" in result["content"]


@pytest.mark.unit
def test_a_connection_error_is_retried():
    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json=_OK_BODY)

    result = _run_with_transport(handler)
    assert len(calls) == 2
    assert result["metadata"]["page_failures"] == []


@pytest.mark.unit
def test_a_400_is_tried_once():
    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        # Page 1 is rejected; page 2 is fine, so the document survives.
        return (
            httpx.Response(400)
            if len(calls) == 1
            else httpx.Response(200, json=_OK_BODY)
        )

    result = _run_with_transport(handler, page_count=2)
    assert len(calls) == 2  # one try for the 400, one for page 2
    assert result["metadata"]["page_failures"] == [1]


@pytest.mark.unit
def test_a_page_that_keeps_failing_is_listed_after_the_retries():
    import httpx

    from app.config import CHANDRA_PAGE_RETRIES

    # Page 1 fails on every attempt, then page 2 succeeds (call order).
    state = {"n": 0}

    def ordered(request):
        state["n"] += 1
        if state["n"] <= 1 + CHANDRA_PAGE_RETRIES:
            return httpx.Response(429)
        return httpx.Response(200, json=_OK_BODY)

    result = _run_with_transport(ordered, page_count=2)
    assert state["n"] == 1 + CHANDRA_PAGE_RETRIES + 1
    assert result["metadata"]["page_failures"] == [1]


@pytest.mark.unit
def test_the_document_deadline_stops_retries():
    import time

    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    started = time.perf_counter()
    with (
        patch("app.services.ingestion.chandra_extractor.CHANDRA_PAGE_RETRIES", 50),
        pytest.raises(Exception, match="failed OCR"),
    ):
        # A 30 s backoff: only the document deadline can end the loop in time.
        _run_with_transport(handler, backoff=30.0, document_deadline=0.3)
    assert time.perf_counter() - started < 5
    assert len(calls) == 1


@pytest.mark.unit
def test_ocr_slot_is_released_while_waiting_to_retry():
    import httpx

    events: list[str] = []

    @contextlib.contextmanager
    def _slot(*_a, **_k):
        events.append("acquire")
        try:
            yield
        finally:
            events.append("release")

    def handler(request):
        events.append("call")
        if events.count("call") == 1:
            return httpx.Response(503)
        return httpx.Response(200, json=_OK_BODY)

    import app.services.ingestion.chandra_extractor as mod

    real_client = httpx.Client
    with (
        _patch_render(1),
        patch(
            "httpx.Client",
            side_effect=lambda **kw: real_client(
                transport=httpx.MockTransport(handler), **kw
            ),
        ),
        patch.object(mod, "model_gate", side_effect=_fake_gate),
        patch.object(mod, "request_slot", side_effect=_slot),
        patch.object(mod, "CHANDRA_PAGE_RETRY_BACKOFF_SECONDS", 0.01),
        patch(
            "app.services.ingestion.ocr_crosscheck.second_opinion", return_value=None
        ),
    ):
        extract_with_chandra("doc.pdf", ocr_config=_OCR_CFG, max_workers=1)
    assert events[:5] == ["acquire", "call", "release", "acquire", "call"]


@pytest.mark.unit
def test_the_status_code_is_logged(caplog):
    import httpx

    def handler(request):
        return httpx.Response(400)

    with caplog.at_level("WARNING"), pytest.raises(Exception, match="failed OCR"):
        _run_with_transport(handler)
    assert any("HTTP status 400" in r.getMessage() for r in caplog.records)


@pytest.mark.unit
def test_a_failure_after_the_http_call_is_logged(caplog):
    import httpx

    def handler(request):
        return httpx.Response(200, json=_OK_BODY)

    with (
        caplog.at_level("WARNING"),
        patch(
            "app.services.ingestion.chandra_extractor._html_to_markdown",
            side_effect=RecursionError("deep"),
        ),
        pytest.raises(Exception, match="failed OCR"),
    ):
        _run_with_transport(handler)
    assert any(
        "chandra OCR failed on page 1" in r.getMessage()
        and "RecursionError" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.unit
def test_a_failure_after_a_retried_http_call_is_logged(caplog):
    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json=_OK_BODY)

    with (
        caplog.at_level("WARNING"),
        patch(
            "app.services.ingestion.chandra_extractor._html_to_markdown",
            side_effect=RecursionError("deep"),
        ),
        pytest.raises(Exception, match="failed OCR"),
    ):
        _run_with_transport(handler)
    assert len(calls) == 2
    assert any(
        "RecursionError" in r.getMessage() and "retrying" not in r.getMessage()
        for r in caplog.records
    )


# ---------------------------------------------------------------------------
# A model server that swaps models or queues requests
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "body",
    [
        '{"error":"Model unloaded."}',
        '{"error":"Failed to load model \\"chandra-ocr-2\\""}',
        '{"error":{"message":"Model has not started loading","type":"x"}}',
    ],
)
def test_a_400_that_says_the_model_was_unloaded_is_retried(body):
    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(400, text=body)
        return httpx.Response(200, json=_OK_BODY)

    result = _run_with_transport(handler)
    assert len(calls) == 2
    assert result["metadata"]["page_failures"] == []
    assert "page text" in result["content"]


@pytest.mark.unit
@pytest.mark.parametrize("status", [400, 401, 404, 413])
def test_other_4xx_with_an_ordinary_body_stay_final(status):
    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(status, json={"error": {"message": "bad request"}})
        return httpx.Response(200, json=_OK_BODY)

    result = _run_with_transport(handler, page_count=2)
    assert len(calls) == 2  # one try for the 4xx, one for page 2
    assert result["metadata"]["page_failures"] == [1]


class _RecordingEvent:
    """threading.Event stand-in: records how long each wait was asked for."""

    waits: list[float | None] = []

    def __init__(self):
        self._set = False

    def is_set(self):
        return self._set

    def set(self):
        self._set = True

    def wait(self, timeout=None):
        _RecordingEvent.waits.append(timeout)
        return False


def _recorded_waits(handler, *, backoff=2.0, **kwargs):
    import threading
    import types

    import app.services.ingestion.chandra_extractor as mod

    _RecordingEvent.waits = []
    fake_threading = types.SimpleNamespace(
        Event=_RecordingEvent, BoundedSemaphore=threading.BoundedSemaphore
    )
    with patch.object(mod, "threading", fake_threading):
        result = _run_with_transport(handler, backoff=backoff, **kwargs)
    return result, list(_RecordingEvent.waits)


def _flaky(first):
    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return first
        return httpx.Response(200, json=_OK_BODY)

    return handler


@pytest.mark.unit
def test_a_503_with_retry_after_is_waited_out_at_least_that_long():
    import httpx

    result, waits = _recorded_waits(
        _flaky(httpx.Response(503, headers={"Retry-After": "17"}))
    )
    assert waits == [17.0]  # longer than the 2 s backoff
    assert result["metadata"]["page_failures"] == []


@pytest.mark.unit
def test_retry_after_never_shortens_the_backoff():
    import httpx

    _, waits = _recorded_waits(
        _flaky(httpx.Response(503, headers={"Retry-After": "1"})), backoff=2.0
    )
    assert waits == [2.0]


@pytest.mark.unit
def test_a_long_retry_after_is_capped_at_sixty_seconds():
    import httpx

    _, waits = _recorded_waits(
        _flaky(httpx.Response(503, headers={"Retry-After": "900"}))
    )
    assert waits == [60.0]


@pytest.mark.unit
@pytest.mark.parametrize(
    "response_kwargs",
    [
        {"status_code": 503},  # no header: the backoff as before
        {"status_code": 503, "headers": {"Retry-After": "soon"}},
        {"status_code": 503, "headers": {"Retry-After": "nan"}},
        {
            "status_code": 503,
            "headers": {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"},
        },
        {"status_code": 429, "headers": {"Retry-After": "30"}},  # 503 only
        {"status_code": 500, "headers": {"Retry-After": "30"}},
    ],
)
def test_without_a_numeric_503_retry_after_the_backoff_is_unchanged(response_kwargs):
    import httpx

    _, waits = _recorded_waits(_flaky(httpx.Response(**response_kwargs)))
    assert waits == [2.0]


@pytest.mark.unit
def test_the_second_retry_still_doubles_the_backoff():
    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) <= 2:
            return httpx.Response(503)
        return httpx.Response(200, json=_OK_BODY)

    _, waits = _recorded_waits(handler)
    assert waits == [2.0, 4.0]


@pytest.mark.unit
def test_the_document_deadline_ends_a_retry_after_wait():
    import time

    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503, headers={"Retry-After": "60"})

    started = time.perf_counter()
    with pytest.raises(Exception, match="failed OCR"):
        _run_with_transport(handler, backoff=0.01, document_deadline=0.3)
    assert time.perf_counter() - started < 5
    assert len(calls) == 1


@pytest.mark.unit
def test_no_request_slot_is_held_during_a_retry_after_wait():
    import httpx

    held = {"now": False}
    held_during_wait: list[bool] = []

    @contextlib.contextmanager
    def _slot(*_a, **_k):
        held["now"] = True
        try:
            yield
        finally:
            held["now"] = False

    import threading
    import types

    import app.services.ingestion.chandra_extractor as mod

    class _Event(_RecordingEvent):
        def wait(self, timeout=None):
            held_during_wait.append(held["now"])
            return False

    fake_threading = types.SimpleNamespace(
        Event=_Event, BoundedSemaphore=threading.BoundedSemaphore
    )
    real_client = httpx.Client
    handler = _flaky(httpx.Response(503, headers={"Retry-After": "5"}))
    with (
        _patch_render(1),
        patch(
            "httpx.Client",
            side_effect=lambda **kw: real_client(
                transport=httpx.MockTransport(handler), **kw
            ),
        ),
        patch.object(mod, "threading", fake_threading),
        patch.object(mod, "model_gate", side_effect=_fake_gate),
        patch.object(mod, "request_slot", side_effect=_slot),
        patch(
            "app.services.ingestion.ocr_crosscheck.second_opinion", return_value=None
        ),
    ):
        extract_with_chandra("doc.pdf", ocr_config=_OCR_CFG, max_workers=1)
    assert held_during_wait == [False]


@pytest.mark.unit
@pytest.mark.parametrize("priority_header", ["", "X-Turnstile-Priority"])
def test_ocr_requests_are_byte_for_byte_what_they_were_and_never_ask_for_priority(
    monkeypatch, priority_header
):
    import json

    import httpx

    import app.services.ai_provider as provider_mod

    monkeypatch.setattr(provider_mod, "AI_PRIORITY_HEADER", priority_header)
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=_OK_BODY)

    cfg = OcrConfig(
        id="ocr-1",
        label="test",
        base_url="http://ocr.local",
        provider="openai",
        api_key="test-key",  # pragma: allowlist secret
        ocr_model="chandra-ocr-2",
    )
    _run_with_transport(handler, ocr_config=cfg)
    (req,) = seen
    assert str(req.url) == "http://ocr.local/v1/chat/completions"
    assert dict(req.headers) == {
        "host": "ocr.local",
        "accept": "*/*",
        "accept-encoding": dict(req.headers)["accept-encoding"],
        "connection": "keep-alive",
        "user-agent": dict(req.headers)["user-agent"],
        "content-length": str(len(req.content)),
        "content-type": "application/json",
        "authorization": "Bearer test-key",  # pragma: allowlist secret
    }
    body = json.loads(req.content)
    assert sorted(body) == [
        "chat_template_kwargs",
        "enable_thinking",
        "max_tokens",
        "messages",
        "model",
        "stream",
        "temperature",
        "top_p",
    ]
