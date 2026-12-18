"""Beat task of the verifier's batch mode: submit what waits, collect what ended.

One run at a time (a Redis lock, like the other periodic tasks; Redis down
degrades open, because every row is claimed in the database before a request
and a second run takes other rows). Everything else is in
``app/services/intelligence/verifier_batch.py``. It never raises: one failing
batch or row leaves the others to the next run.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import uuid
from collections.abc import Generator

import redis

from app.config import REDIS_URL
from app.core.safe_error import describe_exception
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)

LOCK_KEY = "sanctuary:verifier_batch:lock"
# A run renews the lock every LOCK_RENEW_SECONDS while it works, however long it
# takes (it is not bounded: every waiting row, every ended batch), so a second
# beat never overlaps it; the TTL only has to outlive a missed renewal, and a
# killed worker frees the lock within it.
LOCK_TTL_SECONDS = 5 * 60
LOCK_RENEW_SECONDS = 60

_RELEASE_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""


_RENEW_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("EXPIRE", KEYS[1], ARGV[2])
else
    return 0
end
"""


def _keep_alive(client: redis.Redis, token: str, stop: threading.Event) -> None:
    renew = client.register_script(_RENEW_LUA)
    while not stop.wait(LOCK_RENEW_SECONDS):
        try:
            if not renew(keys=[LOCK_KEY], args=[token, LOCK_TTL_SECONDS]):
                logger.warning("verifier batch: the run no longer holds its lock")
        except (redis.RedisError, OSError) as exc:
            logger.warning(
                "verifier batch: could not renew the lock (%s)", describe_exception(exc)
            )


@contextlib.contextmanager
def _run_lock() -> Generator[bool]:
    """True when this run holds the lock (or Redis cannot be asked), False when
    another run does."""
    token = uuid.uuid4().hex
    client = redis.Redis.from_url(
        REDIS_URL, socket_timeout=1.0, socket_connect_timeout=1.0, decode_responses=True
    )
    try:
        held = bool(client.set(LOCK_KEY, token, nx=True, ex=LOCK_TTL_SECONDS))
    except (redis.RedisError, OSError) as exc:
        logger.warning(
            "verifier batch: Redis unavailable (%s); running without the lock",
            describe_exception(exc),
        )
        yield True
        return
    if not held:
        yield False
        return
    stop = threading.Event()
    keeper = threading.Thread(
        target=_keep_alive, args=(client, token, stop), daemon=True
    )
    keeper.start()
    try:
        yield True
    finally:
        stop.set()
        keeper.join(timeout=5)
        try:
            client.register_script(_RELEASE_LUA)(keys=[LOCK_KEY], args=[token])
        except redis.RedisError, OSError:
            pass  # the TTL ends it


@celery_app.task(name="app.tasks.verify_batch.verify_batch_tick_task")
def verify_batch_tick_task() -> dict:
    from app.dependencies import get_db_session
    from app.services.intelligence import verifier_batch

    with _run_lock() as go:
        if not go:
            return {"status": "locked"}
        db = get_db_session()
        try:
            return {"status": "done", **verifier_batch.run(db)}
        except Exception as exc:
            db.rollback()
            logger.error("verifier batch run failed: %s", describe_exception(exc))
            return {"status": "failed"}
        finally:
            db.close()
