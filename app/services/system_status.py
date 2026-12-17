"""Worker and broker health for the processing-queue status strip.

Everything here degrades to ``None`` instead of raising: the queue popover must
keep working when Redis or the workers are down — that is when it is most needed.
"""

from __future__ import annotations

import logging
import time

import redis
from sqlalchemy.orm import Session

from app.config import REDIS_URL
from app.core.safe_error import describe_exception
from app.services import ai_config, model_gate, request_slots
from app.services.model_gate import gate_snapshot
from app.tasks.celery_app import TASK_QUEUES

logger = logging.getLogger(__name__)

# Celery inspect blocks for its timeout, and the queue popover polls every few
# seconds, so worker liveness is remembered for a while.
_WORKER_CACHE_SECONDS = 30.0
# Node names are `<queue>@<host>` (see the Makefile / compose worker commands).
# Not every queue has a worker named after it: `interactive` is served by the
# ingest and ai workers, `remote` by the ingest worker.
WORKER_QUEUES = ("ingest", "ai", "maintenance")

_worker_cache: tuple[float, list[dict] | None] | None = None


def _inspect_workers() -> list[dict] | None:
    from app.tasks.celery_app import celery_app

    try:
        stats = celery_app.control.inspect(timeout=1.0).stats()
    except Exception as exc:  # broker down, kombu errors, socket errors
        logger.warning(
            "system_status: worker inspect failed (%s)", describe_exception(exc)
        )
        return None
    stats = stats or {}
    workers = []
    for queue in WORKER_QUEUES:
        nodes = [n for n in stats if n.startswith(f"{queue}@")]
        concurrency = sum(
            (stats[n].get("pool") or {}).get("max-concurrency") or 0 for n in nodes
        )
        workers.append({"name": queue, "up": bool(nodes), "concurrency": concurrency})
    return workers


def worker_status() -> list[dict] | None:
    """Liveness of the ingest/ai/maintenance workers, cached for 30 s."""
    global _worker_cache
    now = time.monotonic()
    if _worker_cache and now - _worker_cache[0] < _WORKER_CACHE_SECONDS:
        return _worker_cache[1]
    result = _inspect_workers()
    _worker_cache = (now, result)
    return result


def queue_depth() -> dict[str, int] | None:
    """Tasks waiting in each broker queue (Redis list length)."""
    try:
        client = redis.Redis.from_url(
            REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.5
        )
        try:
            return {name: int(client.llen(name)) for name in TASK_QUEUES}
        finally:
            client.close()
    except (redis.RedisError, OSError) as exc:
        logger.warning(
            "system_status: queue depth unavailable (%s)", describe_exception(exc)
        )
        return None


_SNAPSHOT_CACHE_SECONDS = 3.0
_snapshot_cache: tuple[float, dict] | None = None


def system_snapshot(db: Session) -> dict:
    """Workers, backlog, GPU gate and the model hosts' use; reused for a few
    seconds across polls. The host names are in it: the caller leaves them out
    for anyone who is not an admin."""
    global _snapshot_cache
    now = time.monotonic()
    if _snapshot_cache and now - _snapshot_cache[0] < _SNAPSHOT_CACHE_SECONDS:
        return _snapshot_cache[1]
    snapshot = _build_snapshot(db)
    _snapshot_cache = (now, snapshot)
    return snapshot


def _host_use(
    db: Session, depth: dict[str, int] | None, gate: dict | None
) -> list | None:
    """One entry per model host in use: roles, running requests (in total and
    per role; None when Redis cannot be read), limit, and for the chat host why
    it is not full although chat work waits. None when the settings cannot be
    read."""
    try:
        hosts = ai_config.hosts_in_use(db)
    except Exception as exc:  # unreadable settings must not take the strip down
        logger.warning("system_status: hosts unavailable (%s)", describe_exception(exc))
        return None
    usage = request_slots.usage_snapshot()
    entries = []
    for h in hosts:
        running = by_role = None
        if usage is not None:
            counts = usage["hosts"].get(h["host"], {})
            running = sum(counts.values())
            by_role = {r: counts.get(r, 0) for r in h["roles"]}
        entries.append(
            {
                "host": h["host"],
                "roles": h["roles"],
                "running": running,
                "by_role": by_role,
                "limit": h["limit"],
                "note": _chat_wait_reason(h, running, depth, gate),
            }
        )
    return entries


def _chat_wait_reason(
    host: dict, running: int | None, depth: dict[str, int] | None, gate: dict | None
) -> str | None:
    """ "waiting for OCR" while the chat host has free slots although chat work
    waits, and OCR holds its GPU gate or the ``ingest`` queue still has tasks."""
    if "chat" not in host["roles"] or "ocr" not in host["roles"] or running is None:
        return None
    if running >= host["limit"]:
        return None
    on_host = ((gate or {}).get("hosts") or {}).get(
        model_gate.host_segment(host["host"])
    )
    gate_waiting = (on_host or {}).get("waiting", 0)
    if not gate_waiting and not (depth or {}).get("ai"):
        return None
    ocr_holds = "chandra" in (on_host or {}).get("holders", [])
    if ocr_holds or (depth or {}).get("ingest"):
        return "waiting for OCR"
    return None


def _build_snapshot(db: Session) -> dict:
    depth = queue_depth()
    gate = gate_snapshot()
    return {
        # Without the broker there is nobody to ask, and Celery's inspect would
        # sit in connection retries; report "unknown" straight away instead.
        "workers": worker_status() if depth is not None else None,
        "queue_depth": depth,
        "gpu_gate": gate,
        "hosts": _host_use(db, depth, gate),
    }
