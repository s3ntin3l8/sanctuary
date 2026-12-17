"""Live Celery worker pool control — resize workers without a restart.

Uses Celery's remote-control API (the same pidbox bus already used by
maintenance_service's `control.purge()`). `--without-gossip/mingle/heartbeat`
do not disable remote control, so this works against the trimmed workers.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# Worker node-name prefixes (compose/Makefile run `-n ai@%h` / `-n ingest@%h`).
_AI_NODE_PREFIX = "ai@"
_INGEST_NODE_PREFIX = "ingest@"


def _resize_nodes(target: int, node_prefix: str) -> dict:
    """Resize every live worker whose node name starts with `node_prefix`.

    Returns {"live": bool, "nodes": [{"node", "from", "to"}, ...]}.
    `live` is False when no matching worker answered the control ping
    (stats() is None/empty) — the caller persists the value regardless; it
    applies at the worker's next boot via the entrypoint.
    """
    from app.tasks.celery_app import celery_app

    insp = celery_app.control.inspect(timeout=1.5)
    stats = insp.stats() if insp is not None else None
    if not stats:
        return {"live": False, "nodes": []}

    applied: list[dict] = []
    for node, node_stats in stats.items():
        if not node.startswith(node_prefix):
            continue
        current = (node_stats.get("pool") or {}).get("max-concurrency")
        if not isinstance(current, int):
            logger.warning("worker_control: no max-concurrency for %s", node)
            continue
        delta = target - current
        if delta > 0:
            celery_app.control.pool_grow(delta, destination=[node])
        elif delta < 0:
            celery_app.control.pool_shrink(-delta, destination=[node])
        applied.append({"node": node, "from": current, "to": target})
        logger.info("worker_control: resized %s pool %d -> %d", node, current, target)

    return {"live": bool(applied), "nodes": applied}


def pool_sizes(db) -> dict[str, int]:
    """Process count of each worker: the one place that computes them.

    ``ai``: the chat host's limit plus ``AI_WORKER_EXTRA_PROCESSES``, so tasks
    that are reading or saving data do not leave a request slot empty.
    ``ingest``: the OCR host's limit plus ``INGEST_WORKER_EXTRA_PROCESSES``:
    it also takes the ``remote`` queue (embeddings and verifier on a host the
    chat model does not use), whose tasks leave the OCR processes alone.
    """
    from app.services.ai_config import (
        AI_WORKER_EXTRA_PROCESSES,
        INGEST_WORKER_EXTRA_PROCESSES,
        chat_host,
        get_host_limit,
        ocr_host_limit,
    )

    return {
        "ai": get_host_limit(db, chat_host(db)) + AI_WORKER_EXTRA_PROCESSES,
        "ingest": ocr_host_limit(db) + INGEST_WORKER_EXTRA_PROCESSES,
    }


def apply_pool_sizes(db) -> dict:
    """Resize every live worker to its current size (after a limit, an active
    endpoint or a "Runs on" changed). Returns ``{"ai": …, "ingest": …}`` with
    the result of ``_resize_nodes`` for each."""
    sizes = pool_sizes(db)
    return {
        "ai": _resize_nodes(sizes["ai"], _AI_NODE_PREFIX),
        "ingest": _resize_nodes(sizes["ingest"], _INGEST_NODE_PREFIX),
    }
