"""Unit tests for model_gate — acquire/release, degrade-open, and the
heartbeat added in PR3a of the 2026-09-27 ingestion audit.

Mirrors the mocking style of the former OCR slot tests: the Redis client and the
registered Lua script are mocked, so these assert the Python wrapper's
control flow, not the Lua script's own atomicity (that needs a live Redis,
exercised manually — see the OCR-concurrency plan's end-to-end step).
"""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest
import redis

import app.services.model_gate as model_gate_module
from app.services.model_gate import model_gate


@pytest.fixture(autouse=True)
def _reset_singletons():
    """model_gate caches the client/script as module globals; isolate tests."""
    model_gate_module._sync_client = None
    model_gate_module._acquire_script = None
    yield
    model_gate_module._sync_client = None
    model_gate_module._acquire_script = None


def _mock_client(script_results=None, script_side_effect=None):
    client = MagicMock()
    script = MagicMock()
    if script_side_effect is not None:
        script.side_effect = script_side_effect
    else:
        script.side_effect = iter(script_results or [1])
    client.register_script.return_value = script
    return client, script


@pytest.mark.unit
def test_model_gate_acquires_and_releases():
    client, _ = _mock_client(script_results=[1])
    with patch.object(model_gate_module, "_get_client", return_value=client):
        with model_gate("chandra", label="doc:1") as token:
            assert token is not None
            client.delete.assert_not_called()
    client.delete.assert_called_once_with(token)


@pytest.mark.unit
def test_model_gate_rejects_unknown_family():
    with pytest.raises(ValueError, match="unknown family"):
        with model_gate("not-a-real-family"):
            pass


@pytest.mark.unit
def test_model_gate_degrades_open_when_redis_unavailable():
    # redis-py's register_script() is a pure Python-side wrapper with no I/O
    # (the actual EVALSHA happens on the returned Script object's own call),
    # so the realistic failure point is the script call itself, not
    # registration.
    client, _ = _mock_client(
        script_side_effect=redis.ConnectionError("simulated outage")
    )
    with patch.object(model_gate_module, "_get_client", return_value=client):
        with model_gate("chandra", label="doc:1") as token:
            assert token is None  # degraded — no gating, but the call proceeds


@pytest.mark.unit
def test_model_gate_times_out_when_blocked_the_whole_wait():
    # Every acquire attempt returns 0 (blocked by an incompatible family).
    # "chandra" (not "qwen") sidesteps the ingest-queue-defer bias, which is
    # unrelated to what this test exercises.
    client, _ = _mock_client(script_side_effect=lambda **kwargs: 0)
    with patch.object(model_gate_module, "_get_client", return_value=client):
        with pytest.raises(TimeoutError):
            with model_gate("chandra", timeout=0.05, label="doc:1"):
                pass


@pytest.mark.unit
def test_model_gate_starts_and_stops_a_heartbeat_thread():
    """New in PR3a: while the gate is held, a background thread must be
    refreshing the sentinel's TTL — and must stop once the with-block exits,
    not leak a running thread."""
    client, _ = _mock_client(script_results=[1])
    with patch.object(model_gate_module, "_get_client", return_value=client):
        threads_during: list[str] = []
        with model_gate("chandra", label="doc:1"):
            threads_during = [
                t.name
                for t in threading.enumerate()
                if "model_gate-heartbeat" in t.name
            ]
        # Give the daemon thread's join() a moment in case of scheduling lag.
        time.sleep(0.05)
        threads_after = [
            t.name for t in threading.enumerate() if "model_gate-heartbeat" in t.name
        ]

    assert any("chandra" in name for name in threads_during)
    assert threads_after == []


@pytest.mark.unit
def test_model_gate_heartbeat_refreshes_ttl_before_expiry():
    """The heartbeat must call EXPIRE on its own sentinel key at an interval
    short enough that at least one refresh lands well before the sentinel's
    TTL would otherwise lapse."""
    client, _ = _mock_client(script_results=[1])
    with (
        patch.object(model_gate_module, "_get_client", return_value=client),
        patch.object(model_gate_module, "_SENTINEL_TTL_SECONDS", 0.09),
        patch.object(model_gate_module, "_HEARTBEAT_INTERVAL_DIVISOR", 3),
    ):
        with model_gate("chandra", label="doc:1") as token:
            # Interval is TTL/3 ≈ 0.03s — sleeping well past two intervals
            # should see at least one EXPIRE call on our own sentinel.
            time.sleep(0.1)
            client.expire.assert_any_call(token, 0.09)


@pytest.mark.unit
def test_model_gate_heartbeat_logs_and_stops_if_sentinel_already_lapsed(caplog):
    """If EXPIRE reports the key no longer exists (returns falsy), the
    sentinel already lapsed — log it and stop refreshing rather than loop
    forever against a key that isn't coming back."""
    client, _ = _mock_client(script_results=[1])
    client.expire.return_value = 0
    with (
        patch.object(model_gate_module, "_get_client", return_value=client),
        patch.object(model_gate_module, "_SENTINEL_TTL_SECONDS", 0.03),
        patch.object(model_gate_module, "_HEARTBEAT_INTERVAL_DIVISOR", 3),
        caplog.at_level("WARNING"),
    ):
        with model_gate("chandra", label="doc:1"):
            time.sleep(0.05)

    assert any("already expired" in rec.message for rec in caplog.records)


@pytest.mark.unit
def test_model_gate_passes_wait_marker_and_fairness_args_to_the_script():
    client, script = _mock_client(script_results=[1])
    client.llen.return_value = 0  # qwen consults the ingest queue first
    with (
        patch.object(model_gate_module, "_get_client", return_value=client),
        patch.object(model_gate_module, "_ocr_shares_host", return_value=True),
    ):
        with model_gate("qwen", label="doc:1") as token:
            pass
    kwargs = script.call_args.kwargs
    sentinel_key, wait_key, call_prefix, wait_prefix = kwargs["keys"]
    assert sentinel_key == token
    assert sentinel_key.startswith(call_prefix)
    assert wait_key.startswith(wait_prefix)
    assert wait_prefix.startswith(model_gate_module._WAIT_KEY_PREFIX)
    assert wait_key.rsplit(":", 1)[1] == sentinel_key.rsplit(":", 1)[1]
    assert kwargs["args"][:4] == [
        "qwen",
        model_gate_module._SENTINEL_TTL_SECONDS,
        model_gate_module._FAIRNESS_AFTER_SECONDS,
        model_gate_module._WAIT_KEY_TTL_SECONDS,
    ]


@pytest.mark.unit
def test_model_gate_drops_its_wait_marker_when_it_gives_up():
    """A timed-out waiter must not keep holding off other acquirers until the
    marker's TTL lapses."""
    client, script = _mock_client(script_side_effect=lambda **kwargs: 0)
    with patch.object(model_gate_module, "_get_client", return_value=client):
        with pytest.raises(TimeoutError):
            with model_gate("chandra", timeout=0.05, label="doc:1"):
                pass
    wait_key = script.call_args.kwargs["keys"][1]
    deleted = [c.args[0] for c in client.delete.call_args_list]
    assert wait_key in deleted
    assert len(deleted) == 2  # the wait marker and the processing-queue marker


@pytest.mark.unit
def test_a_call_that_acquired_the_gate_no_longer_counts_as_waiting():
    """The processing-queue marker goes when the gate is taken, not when the
    call ends, so a running chat call is never a waiter."""
    client, _ = _mock_client(script_results=[0, 1])
    with (
        patch.object(model_gate_module, "_get_client", return_value=client),
        patch.object(model_gate_module, "_ocr_shares_host", return_value=False),
    ):
        with model_gate("qwen", timeout=5, label="doc:1") as token:
            assert token is not None
            deleted = [c.args[0] for c in client.delete.call_args_list]
            assert any(
                k.startswith(model_gate_module._WAIT_DOCS_PREFIX) for k in deleted
            )


@pytest.mark.unit
def test_qwen_without_ingest_deferral_ignores_pending_ingest_tasks():
    client, script = _mock_client(script_results=[1])
    client.llen.return_value = 5
    with patch.object(model_gate_module, "_get_client", return_value=client):
        with model_gate("qwen", defer_to_ingest=False, timeout=0.05) as token:
            assert token is not None
    client.llen.assert_not_called()
    script.assert_called_once()


@pytest.mark.unit
def test_qwen_defers_to_pending_ingest_tasks_by_default():
    client, script = _mock_client(script_results=[1])
    client.llen.return_value = 5
    with (
        patch.object(model_gate_module, "_get_client", return_value=client),
        patch.object(model_gate_module, "_ocr_shares_host", return_value=True),
    ):
        with pytest.raises(model_gate_module.ModelGateTimeout):
            with model_gate("qwen", timeout=0.05):
                pass
    script.assert_not_called()


@pytest.mark.unit
def test_qwen_without_ingest_deferral_still_waits_for_a_running_chandra_call():
    # The script reports 0 while the other family is in flight, then 1.
    client, script = _mock_client(script_results=[0, 0, 1])
    client.llen.return_value = 5
    with patch.object(model_gate_module, "_get_client", return_value=client):
        with model_gate("qwen", defer_to_ingest=False, timeout=5):
            assert script.call_count == 3
    assert "chandra" not in script.call_args.kwargs["args"][4:]


@pytest.mark.unit
def test_qwen_does_not_wait_for_the_ingest_queue_when_ocr_is_on_another_host():
    client, script = _mock_client(script_results=[1])
    client.llen.return_value = 5
    with (
        patch.object(model_gate_module, "_get_client", return_value=client),
        patch.object(model_gate_module, "_ocr_shares_host", return_value=False),
    ):
        with model_gate("qwen", host="chat-box", timeout=0.05) as token:
            assert token is not None
    client.llen.assert_not_called()
    script.assert_called_once()


@pytest.mark.unit
def test_keys_are_per_host():
    client, script = _mock_client(script_results=[1, 1])
    with patch.object(model_gate_module, "_get_client", return_value=client):
        with model_gate("chandra", host="Ocr-Box"):
            pass
        with model_gate("embed", host="chat:box*"):
            pass
    first, second = (c.kwargs["keys"] for c in script.call_args_list)
    assert first[2] == model_gate_module._CALL_KEY_PREFIX + "ocr-box:"
    assert second[2] == model_gate_module._CALL_KEY_PREFIX + "chat_box_:"


@pytest.mark.unit
def test_verifier_family_excludes_chandra_and_qwen_but_not_embed():
    c = model_gate_module.COMPATIBILITY
    assert c["verifier"] == frozenset({"verifier", "embed"})
    assert "verifier" not in c["chandra"] and "verifier" not in c["qwen"]
    assert "verifier" in c["embed"]


@pytest.mark.unit
def test_gate_snapshot_reports_holders_and_waiters_per_host():
    client = MagicMock()
    p, w = model_gate_module._CALL_KEY_PREFIX, model_gate_module._WAIT_KEY_PREFIX
    d = model_gate_module._WAIT_DOCS_PREFIX
    client.scan_iter.side_effect = [
        iter([p + "a:1", p + "b:2"]),
        iter([w + "a:3"]),
        iter([d + "b:qwen:4", d + "a:chandra:3"]),
    ]
    client.mget.return_value = ["chandra", "qwen"]
    with patch.object(model_gate_module, "_get_client", return_value=client):
        snap = model_gate_module.gate_snapshot()
    assert snap == {
        "holders": ["chandra", "qwen"],
        "waiting": 1,
        "hosts": {
            "a": {"holders": ["chandra"], "waiting": 1, "chat_waiting": 0},
            "b": {"holders": ["qwen"], "waiting": 0, "chat_waiting": 1},
        },
    }


@pytest.mark.unit
@pytest.mark.parametrize("host", ["fd00::5", "rack1:gpu", "gpu-box", None])
def test_ocr_shares_host_compares_keys_without_reparsing(host):
    """The host passed in is already an ``ai_config.host_key``: a key with a
    colon (IPv6, "Runs on") must match itself, not be parsed a second time."""
    ocr = host or "localhost"
    for ocr_key, expected in ((ocr, True), ("other", False)):
        with (
            patch("app.dependencies.get_db_session", return_value=MagicMock()),
            patch(
                "app.services.user_settings_service.get_extraction_engine",
                return_value="chandra",
            ),
            patch("app.services.ai_config.ocr_host", return_value=ocr_key),
        ):
            assert model_gate_module._ocr_shares_host(host) is expected
