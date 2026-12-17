"""Redis-backed request limit per model host, across all processes.

Every model host (``ai_config.host_key``) takes a number of requests at once.
A Celery process that reads or saves data, or waits for the GPU gate, does not
use its host, so the number of processes cannot keep a host full. This module
counts the *requests* instead: ``request_slot(host)`` is held directly around
one HTTP request to the host's model server, and at most ``limit`` of them run
on one host at any time. Roles that run on the same host (chat, OCR) share its
limit; hosts do not affect each other.

Design (mirrors ``app/services/model_gate.py``):
    - Every holder writes its own UUID sentinel key. A crashed process stops
      refreshing it, so its slot frees itself when the key expires.
    - The sentinel is refreshed by a heartbeat thread while the request runs:
      the read timeout applies per chunk, so a long stream can outlive any
      fixed expiry, and its slot would be handed out twice.
    - Count and admit are one Lua script (atomic): count the live sentinels of
      the host, write ours when the count is below the limit.
    - ``interactive=True`` is for a request a person waits for. It is counted
      but never waits (the script admits it at any count). Background requests
      wait until the count, interactive ones included, is below the limit
      again, so no capacity has to be kept free for people.
    - The limit is a plain Redis key per host, written at worker start and on
      save. A *missing* key is a normal outcome and never 0 (everything would
      wait forever): the script falls back to ``DEFAULT_HOST_LIMIT``.
    - Redis unreachable: warn at most once a minute and let the request go
      ahead, like ``model_gate``.

No deadlock with ``model_gate``: the slot is the innermost resource. A request
takes it right before its HTTP call and gives it back right after, and while
holding it waits for nothing. A background request may wait for a slot while
it holds a gate, but every slot is held by a request that is running and will
end, so the wait ends.

``task_slot(host)`` is the one exception to "only around the request": a task
on the ``remote`` queue takes a slot once, without waiting, before it starts
(a full host puts the task back instead of holding a process). While it runs,
the requests the task makes to that host (``request_slot(host)`` in the same
context) use that slot instead of taking another, so the task counts once.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import threading
import time
import uuid
from collections.abc import AsyncGenerator, Generator, Iterable, Mapping
from types import MappingProxyType
from urllib.parse import quote, unquote

import redis

from app.core.safe_error import describe_exception

logger = logging.getLogger(__name__)

_KEY_PREFIX = "sanctuary:request_slot:"

# The limit used when a host has no (readable) limit key. Kept equal to
# ai_config.DEFAULT_HOST_LIMIT by convention, not import: ai_config imports
# this module lazily and the default must stay readable without it.
DEFAULT_HOST_LIMIT = 2
# Pseudo host counting the ``remote`` tasks that wait for their slot in place
# (``app.tasks.host_routing``); its limit is published by
# ``ai_config.publish_host_limits``.
REMOTE_WAITERS_HOST = "remote-waiters"

# A sentinel lives this long without a heartbeat, which is how long a slot of
# a killed process stays taken. The heartbeat refreshes it every third of it.
_SENTINEL_TTL_SECONDS = 90
_HEARTBEAT_INTERVAL_DIVISOR = 3

# Bounded above the longest expected wait for a slot during a large batch.
_DEFAULT_ACQUIRE_TIMEOUT = 30 * 60.0

# A wait marker is rewritten on every poll (<= _BACKOFF_MAX); the TTL only
# matters when a waiter dies without cleaning up.
_WAIT_TTL_SECONDS = 30

_BACKOFF_INITIAL = 0.05
_BACKOFF_MAX = 2.0
_BACKOFF_GROWTH = 1.6

# Slots a ``task_slot`` holds in the running context, by host: the sentinel key.
_held: contextvars.ContextVar[Mapping[str, str]] = contextvars.ContextVar(
    "request_slot_held", default=MappingProxyType({})
)

_last_warn_at: float = 0.0
_WARN_INTERVAL = 60.0


def _maybe_warn(exc: Exception) -> None:
    global _last_warn_at
    now = time.monotonic()
    if now - _last_warn_at >= _WARN_INTERVAL:
        logger.warning(
            "request_slots: Redis unavailable (%s); proceeding without a limit",
            describe_exception(exc),
        )
        _last_warn_at = now


def _host_prefix(host: str) -> str:
    # Percent-encoded: no glob characters for SCAN MATCH, and ``:`` of a host
    # (IPv6) cannot be mistaken for the separator after it.
    return _KEY_PREFIX + quote(host, safe="") + ":"


def _call_prefix(host: str) -> str:
    return _host_prefix(host) + "call:"


def _wait_prefix(host: str) -> str:
    return _host_prefix(host) + "wait:"


def _limit_key(host: str) -> str:
    return _host_prefix(host) + "limit"


# KEYS[1] = this call's sentinel key, KEYS[2] = the host's limit key
# ARGV[1] = sentinel TTL, ARGV[2] = default limit, ARGV[3] = "1" if interactive,
# ARGV[4] = the host's sentinel key prefix, ARGV[5] = the sentinel's value
# ("<role>|<document ids>", see ``_value``)
# Returns 1 = admitted (sentinel written), 0 = at the limit.
_ACQUIRE_LUA = """
local sentinel_key = KEYS[1]
local ttl = tonumber(ARGV[1])
local limit = tonumber(redis.call("GET", KEYS[2])) or tonumber(ARGV[2])

if ARGV[3] ~= "1" then
    local count = 0
    local cursor = "0"
    repeat
        local result = redis.call("SCAN", cursor, "MATCH", ARGV[4] .. "*", "COUNT", 100)
        cursor = result[1]
        for _, key in ipairs(result[2]) do
            if key ~= sentinel_key then
                count = count + 1
            end
        end
    until cursor == "0"
    if count >= limit then
        return 0
    end
end

redis.call("SET", sentinel_key, ARGV[5], "EX", ttl)
return 1
"""

_sync_client: redis.Redis | None = None
_acquire_script: redis.commands.core.Script | None = None


def _get_client() -> redis.Redis:
    global _sync_client
    if _sync_client is None:
        from app.config import REDIS_URL

        _sync_client = redis.Redis.from_url(
            REDIS_URL,
            socket_timeout=1.0,
            socket_connect_timeout=1.0,
            decode_responses=True,
        )
    return _sync_client


def _get_acquire_script(client: redis.Redis) -> redis.commands.core.Script:
    global _acquire_script
    if _acquire_script is None:
        _acquire_script = client.register_script(_ACQUIRE_LUA)
    return _acquire_script


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


def set_limit(host: str, n: int) -> None:
    """Publish ``host``'s limit to Redis. Best-effort, like every operation here."""
    set_limits({host: n})


def set_limits(limits: dict[str, int]) -> None:
    try:
        client = _get_client()
        for host, n in limits.items():
            client.set(_limit_key(host), str(n))
    except (redis.RedisError, OSError) as exc:
        _maybe_warn(exc)


def inflight_count(host: str) -> int:
    """Requests running on ``host`` right now, across all processes (0 when
    Redis cannot be read)."""
    try:
        return sum(
            1
            for _ in _get_client().scan_iter(match=_call_prefix(host) + "*", count=100)
        )
    except (redis.RedisError, OSError) as exc:
        _maybe_warn(exc)
        return 0


def _value(role: str | None, doc_ids: frozenset[int]) -> str:
    return f"{role or ''}|{','.join(str(i) for i in sorted(doc_ids))}"


def _parse_value(value: str | bytes | None) -> tuple[str, set[int]]:
    text = value.decode() if isinstance(value, bytes) else (value or "")
    role, _, docs = text.partition("|")
    return role, {int(i) for i in docs.split(",") if i.isdigit()}


def _decode_host(key: str, prefix: str) -> str:
    return unquote(key[len(prefix) :].split(":", 1)[0])


def usage_snapshot() -> dict | None:
    """What runs and what waits on the model hosts right now, from Redis:
    ``{"hosts": {host: {role: running requests}}, "running": {document ids with
    a running request}, "waiting": {document ids waiting for a free slot}}``.
    A request with no known role counts under ``""``. None when Redis cannot
    be read: the numbers are unknown, not 0.
    """
    try:
        client = _get_client()
        calls = list(client.scan_iter(match=_KEY_PREFIX + "*:call:*", count=100))
        values = client.mget(calls) if calls else []
        waits = list(client.scan_iter(match=_KEY_PREFIX + "*:wait:*", count=100))
        wait_values = client.mget(waits) if waits else []
    except (redis.RedisError, OSError) as exc:
        _maybe_warn(exc)
        return None
    hosts: dict[str, dict[str, int]] = {}
    running: set[int] = set()
    for key, value in zip(calls, values, strict=False):
        if value is None:  # expired between SCAN and MGET
            continue
        role, docs = _parse_value(value)
        host = key[len(_KEY_PREFIX) :].split(":call:", 1)[0]
        roles = hosts.setdefault(unquote(host), {})
        roles[role] = roles.get(role, 0) + 1
        running |= docs
    waiting: set[int] = set()
    for value in wait_values:
        if value:
            waiting |= _parse_value(value)[1]
    return {"hosts": hosts, "running": running, "waiting": waiting}


# ---------------------------------------------------------------------------
# Acquire / hold / release
# ---------------------------------------------------------------------------


class _Hold:
    """One sentinel: try to take it, keep it alive, give it back."""

    def __init__(
        self,
        host: str,
        interactive: bool,
        role: str | None = None,
        doc_ids: frozenset[int] = frozenset(),
    ) -> None:
        self.host = host
        self.interactive = interactive
        self.role = role
        self.doc_ids = doc_ids
        self.key = _call_prefix(host) + uuid.uuid4().hex
        # Present while the request waits for a slot (read by usage_snapshot).
        self.wait_key = _wait_prefix(host) + uuid.uuid4().hex
        self._waiting = False
        self.held = False
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def try_acquire(self) -> bool:
        """True when admitted. Raises RedisError/OSError when Redis is down."""
        script = _get_acquire_script(_get_client())
        result = script(
            keys=[self.key, _limit_key(self.host)],
            args=[
                _SENTINEL_TTL_SECONDS,
                DEFAULT_HOST_LIMIT,
                "1" if self.interactive else "0",
                _call_prefix(self.host),
                _value(self.role, self.doc_ids),
            ],
        )
        if int(result) != 1:
            return False
        self.held = True
        self.clear_waiting()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._heartbeat,
            args=(self._stop, _SENTINEL_TTL_SECONDS / _HEARTBEAT_INTERVAL_DIVISOR),
            name="request-slot-heartbeat",
            daemon=True,
        )
        self._thread.start()
        return True

    def _heartbeat(self, stop: threading.Event, interval: float) -> None:
        while not stop.wait(interval):
            try:
                if not _get_client().expire(self.key, _SENTINEL_TTL_SECONDS):
                    logger.warning(
                        "request_slots: heartbeat found the slot on %s already "
                        "expired — it may have been given away mid-request",
                        self.host,
                    )
                    return
            except (redis.RedisError, OSError) as exc:
                _maybe_warn(exc)

    def mark_waiting(self) -> None:
        """Show that this request waits for a free slot (documents only)."""
        if not self.doc_ids:
            return
        self._waiting = True
        try:
            _get_client().set(
                self.wait_key,
                _value(self.role, self.doc_ids),
                ex=_WAIT_TTL_SECONDS,
            )
        except (redis.RedisError, OSError) as exc:
            _maybe_warn(exc)

    def clear_waiting(self) -> None:
        if not self._waiting:
            return
        self._waiting = False
        try:
            _get_client().delete(self.wait_key)
        except (redis.RedisError, OSError) as exc:
            _maybe_warn(exc)

    def release(self) -> None:
        self.clear_waiting()
        if self._stop is not None:
            self._stop.set()
        if not self.held:
            return
        self.held = False
        try:
            _get_client().delete(self.key)
        except (redis.RedisError, OSError) as exc:
            _maybe_warn(exc)


def _documents(doc_ids: Iterable[int] | None) -> frozenset[int]:
    """The documents a request is made for: the given ones, else those the
    running task started a stage on (``ai_provenance``)."""
    if doc_ids is not None:
        return frozenset(doc_ids)
    from app.services.intelligence import ai_provenance

    return frozenset(ai_provenance.current_doc_ids())


def _next_backoff(backoff: float) -> float:
    return min(backoff * _BACKOFF_GROWTH, _BACKOFF_MAX)


@contextlib.contextmanager
def task_slot(host: str, *, role: str | None = None) -> Generator[bool]:
    """Try once to take one of ``host``'s slots for the whole block.

    Yields True when it is held (or Redis cannot be read: no limit then), and
    ``request_slot(host)`` calls inside the block take no further slot; False
    when the host is full, with nothing taken and nothing waited for. For a
    task that must not wait in its process.
    """
    hold = _Hold(host, False, role)
    try:
        admitted = hold.try_acquire()
    except (redis.RedisError, OSError) as exc:
        _maybe_warn(exc)
        yield True
        return
    if not admitted:
        yield False
        return
    token = _held.set({**_held.get(), host: hold.key})
    try:
        yield True
    finally:
        _held.reset(token)
        hold.release()


@contextlib.contextmanager
def request_slot(
    host: str,
    *,
    role: str | None = None,
    doc_ids: Iterable[int] | None = None,
    interactive: bool = False,
    timeout: float = _DEFAULT_ACQUIRE_TIMEOUT,
    label: str | None = None,
) -> Generator[str | None]:
    """Hold one of ``host``'s request slots for the block.

    Wrap exactly the HTTP request to the model server, nothing else, and never
    while holding a database transaction (a background request may wait).

    Args:
        host: ``ai_config.host_key`` of the endpoint the request goes to.
        interactive: a person waits for this request: it is counted but never
            waits. Background requests wait until the count is below the
            limit again.
        timeout: Longest wait for a background request; TimeoutError after.
        label: Short text for the log.
        role: ``chat``, ``ocr``, ``embed`` or ``verifier``: what the request is
            for, so the host's running requests can be split by role.
        doc_ids: The documents the request is made for (default: those the
            running task started a stage on). While the request waits for a
            slot they show as waiting in the processing queue; while it runs
            they count as active.

    Yields the sentinel key, or ``None`` when Redis is unreachable (the
    request goes ahead without a limit).
    """
    held = _held.get().get(host)
    if held is not None:
        yield held
        return
    hold = _Hold(host, interactive, role, _documents(doc_ids))
    deadline = time.monotonic() + timeout
    backoff = _BACKOFF_INITIAL
    waited_since: float | None = None
    try:
        while True:
            try:
                admitted = hold.try_acquire()
            except (redis.RedisError, OSError) as exc:
                _maybe_warn(exc)
                yield None
                return
            if admitted:
                if waited_since is not None:
                    logger.info(
                        "request_slots: %s got a slot on %s after %.1fs",
                        label or "<unlabeled>",
                        host,
                        time.monotonic() - waited_since,
                    )
                yield hold.key
                return
            hold.mark_waiting()
            now = time.monotonic()
            if waited_since is None:
                waited_since = now
                logger.info(
                    "request_slots: %s waiting for a free slot on %s",
                    label or "<unlabeled>",
                    host,
                )
            if now >= deadline:
                raise TimeoutError(
                    f"request_slots: timed out after {timeout:.0f}s waiting for "
                    f"a slot on {host} (label={label or '<unlabeled>'})"
                )
            time.sleep(min(backoff, max(0.0, deadline - now)))
            backoff = _next_backoff(backoff)
    finally:
        hold.release()


async def _acquire_off_loop(hold: _Hold) -> bool:
    """``hold.try_acquire`` on a thread that a cancelled task cannot orphan:
    if the task is cancelled while the thread runs, the slot it may still take
    is given back as soon as the thread ends."""
    fut = asyncio.ensure_future(asyncio.to_thread(hold.try_acquire))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:

        def _give_back(done: asyncio.Future[bool]) -> None:
            if not done.cancelled():
                done.exception()  # retrieved: a Redis error here is not news
            hold.release()

        fut.add_done_callback(_give_back)
        raise


@contextlib.asynccontextmanager
async def request_slot_async(
    host: str,
    *,
    role: str | None = None,
    doc_ids: Iterable[int] | None = None,
    interactive: bool = False,
    timeout: float = _DEFAULT_ACQUIRE_TIMEOUT,
    label: str | None = None,
) -> AsyncGenerator[str | None]:
    """``request_slot`` for async code (the chat stream, the slicer's calls).

    The Redis calls run on a thread so they never block the event loop; the
    slot is given back when the block ends or the task is cancelled.
    """
    held = _held.get().get(host)
    if held is not None:
        yield held
        return
    hold = _Hold(host, interactive, role, _documents(doc_ids))
    deadline = time.monotonic() + timeout
    backoff = _BACKOFF_INITIAL
    waited = False
    try:
        while True:
            try:
                admitted = await _acquire_off_loop(hold)
            except (redis.RedisError, OSError) as exc:
                _maybe_warn(exc)
                yield None
                return
            if admitted:
                yield hold.key
                return
            await asyncio.to_thread(hold.mark_waiting)
            now = time.monotonic()
            if not waited:
                waited = True
                logger.info(
                    "request_slots: %s waiting for a free slot on %s",
                    label or "<unlabeled>",
                    host,
                )
            if now >= deadline:
                raise TimeoutError(
                    f"request_slots: timed out after {timeout:.0f}s waiting for "
                    f"a slot on {host} (label={label or '<unlabeled>'})"
                )
            await asyncio.sleep(min(backoff, max(0.0, deadline - now)))
            backoff = _next_backoff(backoff)
    finally:
        # Synchronous on purpose: a cancelled task must not be interrupted
        # again before its slot is back.
        hold.release()
