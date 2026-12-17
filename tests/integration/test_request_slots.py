"""request_slots against a real Redis (the Lua script is what counts).

One throwaway Redis container per module; every test uses its own host name so
no test sees another's keys.
"""

import asyncio
import threading
import time
import uuid

import pytest
import redis
from testcontainers.core.container import DockerContainer
from testcontainers.core.waiting_utils import wait_for_logs

import app.services.request_slots as rs
from app.services.ai_config import host_key

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module", autouse=True)
def _redis():
    with DockerContainer("redis:8-alpine").with_exposed_ports(6379) as container:
        wait_for_logs(container, "Ready to accept connections")
        url = (
            f"redis://{container.get_container_host_ip()}:"
            f"{container.get_exposed_port(6379)}/0"
        )
        client = redis.Redis.from_url(url, decode_responses=True)
        previous = (rs._sync_client, rs._acquire_script)
        rs._sync_client, rs._acquire_script = client, None
        yield client
        rs._sync_client, rs._acquire_script = previous


@pytest.fixture
def host() -> str:
    return f"gpu-{uuid.uuid4().hex[:8]}"


class _Runner:
    """Run ``work`` in threads and record how many hold a slot at once."""

    def __init__(self, host: str, *, interactive: bool = False, hold: float = 0.15):
        self.host, self.interactive, self.hold = host, interactive, hold
        self.running = 0
        self.peak = 0
        self.started: list[float] = []
        self._lock = threading.Lock()

    def one(self, fail: bool = False) -> None:
        with rs.request_slot(self.host, interactive=self.interactive, timeout=20):
            with self._lock:
                self.running += 1
                self.peak = max(self.peak, self.running)
                self.started.append(time.monotonic())
            try:
                time.sleep(self.hold)
                if fail:
                    raise RuntimeError("request failed")
            finally:
                with self._lock:
                    self.running -= 1


def _start(fn, *args) -> threading.Thread:
    def target() -> None:
        try:
            fn(*args)
        except RuntimeError:
            pass

    t = threading.Thread(target=target)
    t.start()
    return t


def test_limit_four_runs_exactly_four_of_six(host):
    rs.set_limit(host, 4)
    runner = _Runner(host, hold=0.4)
    threads = [_start(runner.one) for _ in range(6)]
    for t in threads:
        t.join(20)
    assert runner.peak == 4
    first, rest = sorted(runner.started)[:4], sorted(runner.started)[4:]
    # The 5th and 6th start as soon as a request ends, not when all have.
    assert all(r - first[0] >= 0.35 for r in rest)
    assert all(r - first[0] < 0.9 for r in rest)
    assert rs.inflight_count(host) == 0


def test_failing_request_frees_its_slot(host):
    rs.set_limit(host, 1)
    runner = _Runner(host, hold=0.05)
    with pytest.raises(RuntimeError):
        runner.one(fail=True)
    assert rs.inflight_count(host) == 0
    with rs.request_slot(host, timeout=1):
        assert rs.inflight_count(host) == 1


def test_interactive_starts_at_full_limit_and_background_waits(host):
    rs.set_limit(host, 2)
    release = [threading.Event(), threading.Event(), threading.Event()]
    holding = [threading.Event(), threading.Event(), threading.Event()]

    def hold(i: int, interactive: bool) -> None:
        with rs.request_slot(host, interactive=interactive, timeout=20):
            holding[i].set()
            release[i].wait(20)

    bg = [_start(hold, 0, False), _start(hold, 1, False)]
    assert holding[0].wait(5) and holding[1].wait(5)  # limit is full
    t0 = time.monotonic()
    person = _start(hold, 2, True)
    assert holding[2].wait(5)
    assert time.monotonic() - t0 < 1  # never waited
    assert rs.inflight_count(host) == 3

    background_started = threading.Event()

    def background() -> None:
        with rs.request_slot(host, timeout=20):
            background_started.set()

    waiter = _start(background)
    release[0].set()  # count 2: still at the limit
    bg[0].join(5)
    assert not background_started.wait(0.6)
    release[2].set()  # count 1: below it now
    person.join(5)
    assert background_started.wait(5)
    release[1].set()
    waiter.join(5)
    bg[1].join(5)


def test_missing_limit_never_blocks_and_means_the_default(host):
    # No limit key was ever written for this host.
    with rs.request_slot(host, timeout=1) as first:
        assert first is not None
        with rs.request_slot(host, timeout=1) as second:
            assert second is not None
            with pytest.raises(TimeoutError):  # default is 2, not 0 and not unlimited
                with rs.request_slot(host, timeout=0.3):
                    pass


def test_endpoints_on_one_host_share_a_limit_also_with_other_ports(host):
    a = host_key(f"http://{host.upper()}:11434")
    b = host_key(f"https://{host}:8080/v1")
    assert a == b == host
    rs.set_limit(a, 1)
    with rs.request_slot(a, timeout=1):
        with pytest.raises(TimeoutError):
            with rs.request_slot(b, timeout=0.3):
                pass


def test_runs_on_at_the_same_address_gives_separate_limits(host):
    a = host_key(f"http://{host}:4000", "machine-a")
    b = host_key(f"http://{host}:4000", "machine-b")
    assert a != b
    rs.set_limit(a, 1)
    rs.set_limit(b, 1)
    with rs.request_slot(a, timeout=1):
        with rs.request_slot(b, timeout=1) as slot:
            assert slot is not None


def test_slot_outlives_its_expiry_while_the_request_runs(host, monkeypatch):
    monkeypatch.setattr(rs, "_SENTINEL_TTL_SECONDS", 3)  # heartbeat every second
    rs.set_limit(host, 1)
    with rs.request_slot(host, timeout=1):
        time.sleep(5)  # longer than the expiry
        with pytest.raises(TimeoutError):
            with rs.request_slot(host, timeout=0.3):
                pass
    with rs.request_slot(host, timeout=1):
        pass


def test_killed_holder_frees_its_slot_when_the_expiry_passes(host, monkeypatch):
    monkeypatch.setattr(rs, "_SENTINEL_TTL_SECONDS", 2)
    rs.set_limit(host, 1)
    # A process that died: a sentinel nobody refreshes.
    rs._get_client().set(rs._call_prefix(host) + "dead", "1", ex=2)
    with rs.request_slot(host, timeout=10):
        pass


def test_redis_down_lets_the_request_go_ahead(host, monkeypatch):
    broken = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
    monkeypatch.setattr(rs, "_sync_client", broken)
    monkeypatch.setattr(rs, "_acquire_script", None)
    with rs.request_slot(host, timeout=1) as slot:
        assert slot is None


def test_async_slot_is_given_back_when_the_task_is_cancelled(host):
    rs.set_limit(host, 1)

    async def scenario() -> None:
        entered = asyncio.Event()

        async def stream() -> None:
            async with rs.request_slot_async(host, interactive=True):
                entered.set()
                await asyncio.sleep(30)

        task = asyncio.create_task(stream())
        await asyncio.wait_for(entered.wait(), 5)
        assert rs.inflight_count(host) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert rs.inflight_count(host) == 0

    asyncio.run(scenario())


def test_async_background_waits_for_a_free_slot(host):
    rs.set_limit(host, 1)

    async def scenario() -> float:
        async def hold() -> None:
            async with rs.request_slot_async(host):
                await asyncio.sleep(0.4)

        first = asyncio.create_task(hold())
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        async with rs.request_slot_async(host, timeout=10):
            waited = time.monotonic() - t0
        await first
        return waited

    assert asyncio.run(scenario()) >= 0.25


# --- usage_snapshot: what runs and what waits, per host and role ----------------


def test_usage_splits_running_requests_by_role_on_one_shared_host(host):
    rs.set_limit(host, 4)
    with (
        rs.request_slot(host, role="chat", doc_ids=[1]),
        rs.request_slot(host, role="chat", doc_ids=[2], interactive=True),
        rs.request_slot(host, role="ocr", doc_ids=[3]),
        rs.request_slot(host, role="embed", doc_ids=[]),
    ):
        usage = rs.usage_snapshot()
    assert usage is not None
    assert usage["hosts"][host] == {"chat": 2, "ocr": 1, "embed": 1}
    assert usage["running"] == {1, 2, 3}
    assert rs.usage_snapshot()["hosts"].get(host) is None  # slots are given back


def test_usage_keeps_separate_hosts_apart_and_shows_more_than_the_limit(host):
    other = host + "-b"
    rs.set_limit(host, 1)
    with (
        rs.request_slot(host, role="chat", doc_ids=[1]),
        # A person waits for it: admitted above the limit, shown as it is.
        rs.request_slot(host, role="chat", doc_ids=[2], interactive=True),
        rs.request_slot(other, role="embed", doc_ids=[3]),
    ):
        hosts = rs.usage_snapshot()["hosts"]
    assert hosts[host] == {"chat": 2}
    assert hosts[other] == {"embed": 1}


def test_a_request_waiting_for_a_slot_names_its_document_until_it_runs(host):
    rs.set_limit(host, 1)
    entered = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with rs.request_slot(host, role="chat", doc_ids=[1]):
            entered.set()
            release.wait(10)

    first = _start(holder)
    assert entered.wait(5)

    def wait_for_it() -> None:
        with rs.request_slot(host, role="chat", doc_ids=[2], timeout=10):
            pass

    waiter = _start(wait_for_it)
    deadline = time.monotonic() + 5
    while 2 not in rs.usage_snapshot()["waiting"] and time.monotonic() < deadline:
        time.sleep(0.05)
    usage = rs.usage_snapshot()
    assert usage["waiting"] == {2}
    assert usage["running"] == {1}
    release.set()
    first.join(5)
    waiter.join(5)
    assert rs.usage_snapshot()["waiting"] == set()


def test_task_slot_counts_under_its_role(host):
    with rs.task_slot(host, role="verifier") as held:
        assert held
        assert rs.usage_snapshot()["hosts"][host] == {"verifier": 1}


def test_task_slot_records_the_documents_of_its_task(host):
    with rs.task_slot(host, role="embed", doc_ids=(7,)) as held:
        assert held
        with rs.request_slot(host, role="embed"):  # uses the held slot
            assert rs.usage_snapshot()["running"] == {7}
    assert rs.usage_snapshot()["running"] == set()


def test_usage_is_unknown_not_zero_when_redis_is_missing(host, monkeypatch):
    broken = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
    monkeypatch.setattr(rs, "_sync_client", broken)
    assert rs.usage_snapshot() is None


def test_gate_waiting_documents_are_listed_while_the_call_waits(host, monkeypatch):
    import app.services.model_gate as mg

    monkeypatch.setattr(mg, "_sync_client", rs._sync_client)
    monkeypatch.setattr(mg, "_acquire_script", None)
    from app.services.intelligence import ai_provenance

    entered = threading.Event()
    release = threading.Event()

    def ocr() -> None:
        with mg.model_gate("chandra", host=host):
            entered.set()
            release.wait(10)

    def chat() -> None:
        token = ai_provenance.push()
        try:
            ai_provenance.begin(7)
            with mg.model_gate("qwen", host=host, timeout=10):
                pass
        finally:
            ai_provenance.pop(token)

    holder = _start(ocr)
    assert entered.wait(5)
    waiter = _start(chat)
    deadline = time.monotonic() + 5
    while 7 not in (mg.waiting_documents() or set()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert mg.waiting_documents() == {7}
    release.set()
    holder.join(5)
    waiter.join(5)
    assert mg.waiting_documents() == set()
