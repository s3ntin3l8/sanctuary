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
import uuid
from collections.abc import Generator

import redis

from app.config import REDIS_URL
from app.core.safe_error import describe_exception
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)

LOCK_KEY = "sanctuary:verifier_batch:lock"
# Longer than a run takes (a few requests and the results of the ended batches),
# short enough that a killed worker does not block the next day.
LOCK_TTL_SECONDS = 20 * 60

_RELEASE_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""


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
    try:
        yield True
    finally:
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
