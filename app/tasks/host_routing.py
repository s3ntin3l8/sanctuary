"""Which queue the embedding and verifier tasks run on, and what they do on it.

A task of these kinds makes requests to its own host (the embedding or the
verifier endpoint). Where that host is the chat host, the task runs on the
``ai`` queue and waits for a request slot in place like the chat tasks: the
host's limit is shared and the ``ai`` processes are sized for it. Where it is
another host, the task runs on ``remote`` (consumed by the ingest worker) so
it never holds an ``ai`` process that should feed the chat model.

* ``queue_for_task`` is the one decision, read from the settings. The Celery
  route function (``celery_app.route_by_host``) uses it when a task is sent.
* ``moved_to_right_queue``: the setup can change while a task waits. A task
  that starts on the wrong queue for the current settings is sent to the right
  one, with its arguments and its put-back time, and does nothing else (no
  retry, so it is not a failed attempt).
* ``admitted``: on ``remote`` a task takes its host's slot once, before it
  marks anything started. A full host puts the task back with a short delay
  instead of holding a process; after ``PUT_BACK_LIMIT_SECONDS`` of being put
  back it runs and waits for its requests in place, so a busy host cannot starve
  it; at most ``INGEST_WORKER_EXTRA_PROCESSES`` tasks do that at once (the rest
  stay put back with a growing, jittered delay), so OCR keeps its processes. The put-back is a new message with the same arguments (never
  ``Task.retry``, which counts as an attempt), and nothing about the document
  or its markers changes.
"""

from __future__ import annotations

import contextlib
import logging
import random
import time
from collections.abc import Generator
from typing import Any

from app.core.safe_error import describe_exception
from app.services.request_slots import REMOTE_WAITERS_HOST, task_slot
from app.tasks.celery_app import HOST_ROUTED_TASKS, REMOTE_QUEUE

logger = logging.getLogger(__name__)

# Keyword argument a put-back task carries: when it was first put back.
PUT_BACK_KEY = "put_back_since"
# How long a put-back task waits before it asks again. The worker holds it until
# then without taking a process (Celery raises the prefetch for a delayed task).
PUT_BACK_DELAY_SECONDS = 15
# After this long of being put back a task waits for its slot in place.
PUT_BACK_LIMIT_SECONDS = 5 * 60
# The delay grows with the time spent put back (a quarter of it) up to this, and
# is jittered, so a backlog of waiting tasks does not all come back at once.
PUT_BACK_DELAY_MAX_SECONDS = 60
# Pseudo host that counts the tasks waiting in place on ``remote``; its limit is
# ``INGEST_WORKER_EXTRA_PROCESSES`` (``ai_config.publish_host_limits``), so OCR
# always keeps its own processes however many tasks are overdue.
_WAITERS_HOST = REMOTE_WAITERS_HOST

_QUEUES = ("ai", REMOTE_QUEUE)


def queue_for_task(name: str) -> str | None:
    """``ai`` or ``remote`` for a host-routed task under the current settings,
    or None when the settings cannot be read."""
    from app.dependencies import get_db_session
    from app.services.ai_config import queue_for_host_role

    try:
        db = get_db_session()
        try:
            return queue_for_host_role(db, HOST_ROUTED_TASKS[name])
        finally:
            db.close()
    except Exception as exc:
        logger.warning(
            "host_routing: cannot read the AI settings (%s); %s goes to ai",
            describe_exception(exc),
            name,
        )
        return None


def host_for_task(name: str) -> str | None:
    """The host the task's requests go to, None when there is none to
    count against (no verifier chosen, settings unreadable)."""
    from app.dependencies import get_db_session
    from app.services.ai_config import embed_host, verifier_host

    try:
        db = get_db_session()
        try:
            if HOST_ROUTED_TASKS[name] == "embed":
                return embed_host(db)
            return verifier_host(db)
        finally:
            db.close()
    except Exception as exc:
        logger.warning(
            "host_routing: cannot read the AI settings (%s) for %s",
            describe_exception(exc),
            name,
        )
        return None


def _current_queue(task: Any) -> str | None:
    """The queue the running message came from (None when called directly or
    eagerly: nothing to check then)."""
    delivery = getattr(task.request, "delivery_info", None) or {}
    queue = delivery.get("routing_key")
    return queue if queue in _QUEUES else None


def put_back_delay(since: float | None, now: float) -> int:
    """Seconds until a put-back task asks again: 15 s at first, growing to
    ``PUT_BACK_DELAY_MAX_SECONDS``, jittered by up to a quarter."""
    elapsed = 0.0 if since is None else max(0.0, now - since)
    base = min(PUT_BACK_DELAY_MAX_SECONDS, PUT_BACK_DELAY_SECONDS + elapsed / 4)
    return min(
        PUT_BACK_DELAY_MAX_SECONDS, max(1, round(base * random.uniform(0.75, 1.25)))
    )


def _kwargs(since: float | None) -> dict[str, float]:
    return {} if since is None else {PUT_BACK_KEY: since}


def moved_to_right_queue(task: Any, args: tuple, since: float | None) -> bool:
    """Send the task to the queue the settings ask for now and return True when
    it started on another one. The task must then return without doing
    anything."""
    current = _current_queue(task)
    if current is None:
        return False
    wanted = queue_for_task(task.name)
    if wanted is None or wanted == current:
        return False
    task.apply_async(args=args, kwargs=_kwargs(since), queue=wanted)
    logger.info("%s: sent from %s to %s (settings changed)", task.name, current, wanted)
    return True


@contextlib.contextmanager
def admitted(
    task: Any,
    host: str | None,
    args: tuple,
    since: float | None,
    *,
    hold: bool = True,
    doc_ids: tuple[int, ...] = (),
) -> Generator[bool]:
    """Take the host's slot for the whole task when it runs on ``remote``.

    Yields True when the task should run. The slot is then held for the block
    (requests to the host inside it take none of their own); with ``hold=False``
    it only checks that the host has room now and gives the slot back at once,
    for a long job that must not occupy a slot between its requests (each
    request then takes its own). On ``ai``, with no
    host to count against, or after ``PUT_BACK_LIMIT_SECONDS``, it yields True
    with nothing held: the requests wait for their slot in place.

    ``doc_ids`` are the documents the task works on: its running request shows
    them as active in the processing queue.

    Yields False when the host is full: the task was put back and must return
    without doing anything.
    """
    if host is None or _current_queue(task) != REMOTE_QUEUE:
        yield True
        return
    with contextlib.ExitStack() as stack:
        if not stack.enter_context(
            task_slot(host, role=HOST_ROUTED_TASKS.get(task.name), doc_ids=doc_ids)
        ):
            now = time.time()
            # Overdue: wait in place, but only as many tasks at once as the
            # ingest worker has processes beyond the OCR host's limit; the
            # others keep being put back.
            if (
                since is not None
                and now - since >= PUT_BACK_LIMIT_SECONDS
                and stack.enter_context(task_slot(_WAITERS_HOST))
            ):
                yield True
                return
            delay = put_back_delay(since, now)
            task.apply_async(
                args=args,
                kwargs=_kwargs(since if since is not None else now),
                queue=REMOTE_QUEUE,
                countdown=delay,
            )
            logger.info("%s: %s is full, put back for %ds", task.name, host, delay)
            yield False
            return
        if not hold:
            stack.close()
        yield True
