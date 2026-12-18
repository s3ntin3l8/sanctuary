import logging
import os
from contextvars import Token
from logging.handlers import RotatingFileHandler
from pathlib import Path

from celery import Celery
from celery.signals import (
    after_setup_logger,
    after_setup_task_logger,
    task_postrun,
    task_prerun,
    worker_init,
    worker_process_init,
)
from kombu.utils.scheduling import priority_cycle


def _suppress_httpx_noise(logger, **kwargs):
    log_level_str = os.getenv("LOG_LEVEL", "INFO").upper()
    if log_level_str != "DEBUG":
        logging.getLogger("httpx").setLevel(logging.WARNING)


def _setup_worker_logging(logger, loglevel, **kwargs):
    from app.core.log_formatter import LocalTimeFormatter

    fmt = LocalTimeFormatter("%(asctime)s | [%(levelname)s] %(name)s: %(message)s")
    root = logging.getLogger()

    # Re-format handlers Celery already installed (e.g. its hijacked StreamHandler).
    for h in root.handlers:
        h.setFormatter(fmt)

    if os.getenv("SANCTUARY_LOG_FILE", "1") == "0":
        return
    # Guard against duplicate registration (beat scheduler fires this signal too).
    if any(
        isinstance(h, RotatingFileHandler)
        and getattr(h, "baseFilename", "").endswith("celery.log")
        for h in root.handlers
    ):
        return
    log_dir = Path("scratch")
    log_dir.mkdir(exist_ok=True)
    fh = RotatingFileHandler(
        log_dir / "celery.log",
        maxBytes=10 * 1024 * 1024,  # 10 MB
        backupCount=5,
    )
    fh.setLevel(loglevel)
    fh.setFormatter(fmt)
    root.addHandler(fh)


class _SanitizeTaskFailure(logging.Filter):
    """Celery prints a failed task's exception into the message itself: "Task x
    raised unexpected: %(exc)s" and "Task x retry: %(exc)s" (``celery.app.trace``,
    a dict argument; the retry line has no ``exc_info``) and "Task handler raised
    error: %r" (``celery.worker.request``, a tuple). Swap that text for
    ``describe_exception`` so a failed parse does not print the model answer."""

    def filter(self, record: logging.LogRecord) -> bool:
        from app.core.safe_error import describe_exception, sanitize_error_text

        def clean(value: object, fallback: BaseException | None = None) -> object:
            # celery hands over the exception, its ExceptionInfo, or a rendered str
            exc = value if isinstance(value, BaseException) else None
            exc = exc or getattr(value, "exception", None) or fallback
            if isinstance(exc, BaseException):
                return describe_exception(exc)
            return sanitize_error_text(value) if isinstance(value, str) else value

        exc_info = record.exc_info[1] if record.exc_info else None
        args = record.args
        if isinstance(args, dict) and "exc" in args:
            record.args = {**args, "exc": clean(args["exc"], exc_info)}
        elif isinstance(args, tuple) and record.name == "celery.worker.request":
            record.args = tuple(clean(a) for a in args)
        return True


for _name in ("celery.app.trace", "celery.worker.request"):
    logging.getLogger(_name).addFilter(_SanitizeTaskFailure())
after_setup_logger.connect(_suppress_httpx_noise)
after_setup_logger.connect(_setup_worker_logging)
after_setup_task_logger.connect(_suppress_httpx_noise)

from app.config import (
    CELERY_BROKER_VISIBILITY_TIMEOUT,
    CELERY_TASK_SOFT_TIME_LIMIT,
    CELERY_TASK_TIME_LIMIT,
    REDIS_URL,
    SCAN_POLL_INTERVAL_SECONDS,
)

celery_app = Celery(
    "sanctuary",
    broker=REDIS_URL,
    backend=REDIS_URL,
    include=[
        "app.tasks.document_processing",
        "app.tasks.gmail_sync",
        "app.tasks.analyze_batch",
        "app.tasks.enrich_document",
        "app.tasks.detect_relationships",
        "app.tasks.extract_claims",
        "app.tasks.extract_entities",
        "app.tasks.generate_embedding",
        "app.tasks.claim_dedup",
        "app.tasks.thread_open_scan",
        "app.tasks.scan_ingest",
        "app.tasks.prepare_slicing",
        "app.tasks.generate_case_brief",
        "app.tasks.generate_home_briefing",
        "app.tasks.maintenance",
        "app.tasks.verify",
        "app.tasks.verify_batch",
    ],
)

MAINTENANCE_QUEUE = "maintenance"
# Short housekeeping that must keep ticking while LLM/OCR work is backed up:
# DB-only, or (the verifier's batch tick) a few requests to the batch API that
# wait for no model and take no gate or slot. Tasks that call a model
# (claim-embedding retry), do real ingest work (Gmail sync, scan-folder tick)
# or take a model_gate stay on their own queues.
MAINTENANCE_TASKS = (
    "app.tasks.maintenance.recover_pipeline_task",
    "app.tasks.maintenance.prune_ai_debug_logs_task",
    "app.tasks.maintenance.reseal_stored_secrets_task",
    "app.tasks.thread_open_scan.thread_open_scan_task",
    "app.tasks.verify_batch.verify_batch_tick_task",
)

# Work a person is waiting for (the split review polls until its task is done).
# No worker of its own: the ingest and ai workers both consume it first, so
# whichever has a free slot next takes the job.
INTERACTIVE_QUEUE = "interactive"
INTERACTIVE_TASKS = (
    "app.tasks.prepare_slicing.prepare_document_slicing_task",
    "app.tasks.prepare_slicing.prepare_slicing_task",
)

# Tasks whose model runs on another host than the chat model's (embeddings, the
# verifier) go to `remote`, so they never hold an `ai` process that should feed
# the chat model while they wait for their own host. No worker of its own: the
# ingest worker takes it, ahead of `ingest` (few of these tasks run at once and
# OCR must not hold up a host that is free). The queue each task runs on is
# decided when it is sent (`route_by_host`) and checked again when it starts
# (app/tasks/host_routing.py).
REMOTE_QUEUE = "remote"
# The role whose host decides (`ai_config.queue_for_host_role`), by task name.
HOST_ROUTED_TASKS = {
    "app.tasks.generate_embedding.generate_embedding_task": "embed",
    "app.tasks.generate_embedding.reindex_all_embeddings_task": "embed",
    "app.tasks.verify.verify_document_task": "verifier",
    "app.tasks.verify.verify_case_task": "verifier",
    "app.tasks.verify.verify_case_brief_task": "verifier",
}

# Every task queue, the one a worker takes from first at the front. The -Q lists
# (Makefile, docker/, the compose examples) are written in the same order.
TASK_QUEUES = (INTERACTIVE_QUEUE, REMOTE_QUEUE, MAINTENANCE_QUEUE, "ingest", "ai")


def route_by_host(name, args, kwargs, options, task=None, **_kwargs):
    """Celery route function: ``ai`` or ``remote`` for a host-routed task.

    Runs in the process that sends the task. When the settings cannot be read
    the task goes to ``ai``, where it makes its own checks.
    """
    if name not in HOST_ROUTED_TASKS:
        return None
    from app.tasks.host_routing import queue_for_task

    return {"queue": queue_for_task(name) or "ai"}


# After this many jobs in a row from the front queue, a worker asks for its own
# queues once before it looks at `interactive` again. `interactive` is also fed
# without a person (a scan folder drop queues one split prep per multi-page
# PDF), so strict order alone could keep `ingest` and `ai` empty-handed.
INTERACTIVE_STREAK_MAX = 5


class QueuePriorityCycle(priority_cycle):
    """A worker asks Redis for its queues in ``TASK_QUEUES`` order.

    kombu's own "priority" strategy does not keep the -Q order: the Redis
    transport hands the queue names over as a set, so their order changes with
    each process's hash seed. Queues outside ``TASK_QUEUES`` follow in name
    order. The order is strict except that after ``INTERACTIVE_STREAK_MAX``
    jobs in a row from ``interactive`` the next ask puts it last once.
    """

    streak = 0

    def rotate(self, last_used):
        self.streak = self.streak + 1 if last_used == INTERACTIVE_QUEUE else 0

    def consume(self, n):
        def rank(queue: str) -> tuple[int, str]:
            if queue in TASK_QUEUES:
                return (TASK_QUEUES.index(queue), queue)
            return (len(TASK_QUEUES), queue)

        ordered = sorted(self.items, key=rank)
        if self.streak >= INTERACTIVE_STREAK_MAX and INTERACTIVE_QUEUE in ordered:
            ordered.remove(INTERACTIVE_QUEUE)
            ordered.append(INTERACTIVE_QUEUE)
        return ordered[:n]


celery_app.conf.beat_schedule = {
    "sync-gmail-every-5-minutes": {
        "task": "app.tasks.gmail_sync.sync_gmail_incremental",
        "schedule": 300.0,
    },
    "close-threads-every-15-minutes": {
        "task": "app.tasks.thread_open_scan.thread_open_scan_task",
        "schedule": 900.0,
    },
    "scan-folder-polling": {
        "task": "app.tasks.scan_ingest.scan_folder_tick_task",
        "schedule": SCAN_POLL_INTERVAL_SECONDS,
    },
    "prune-ai-debug-logs-daily": {
        "task": "app.tasks.maintenance.prune_ai_debug_logs_task",
        "schedule": 86400.0,  # daily
    },
    "reseal-stored-secrets-daily": {
        "task": "app.tasks.maintenance.reseal_stored_secrets_task",
        "schedule": 86400.0,  # daily; a no-op once everything is on the current key
    },
    "recover-pipeline": {
        "task": "app.tasks.maintenance.recover_pipeline_task",
        "schedule": 300.0,  # every 5 minutes — orphaned RUNNING stages reset within 5 min max
    },
    "verifier-batch-every-5-minutes": {
        "task": "app.tasks.verify_batch.verify_batch_tick_task",
        "schedule": 300.0,  # submits what waits, collects what ended, deletes it
    },
    "retry-failed-claim-embeddings": {
        "task": "app.tasks.maintenance.retry_failed_claim_embeddings_task",
        "schedule": 1800.0,  # every 30 minutes — slow enough to spread load,
        # fast enough that recovery from a 30-min embedding-backend outage
        # completes within ~1 hour.
    },
}

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_time_limit=CELERY_TASK_TIME_LIMIT,
    # Raises SoftTimeLimitExceeded inside the task so it gets a chance to
    # mark its own pipeline stage failed and return cleanly, rather than
    # running uncontrolled until the hard kill below (which gives the task
    # no chance to clean up at all — acks_late + reject_on_worker_lost then
    # redelivers it to another worker, but the DB-visible stage stays stuck
    # at RUNNING until the 30-min orphan sweep notices).
    task_soft_time_limit=CELERY_TASK_SOFT_TIME_LIMIT,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # Redis visibility_timeout must exceed task_time_limit — see
    # app/config.py's assertion for why. Without this, kombu's Redis
    # transport defaults to a 3600s visibility_timeout regardless of
    # task_time_limit, so the two silently drifted out of the safe
    # relationship if either was ever tuned independently.
    broker_transport_options={
        "visibility_timeout": CELERY_BROKER_VISIBILITY_TIMEOUT,
        # Strict order between queues (the default is round robin), except that
        # after INTERACTIVE_STREAK_MAX jobs in a row from `interactive` it is
        # asked last once (see QueuePriorityCycle).
        "queue_order_strategy": QueuePriorityCycle,
    },
    task_always_eager=os.getenv("CELERY_TASK_ALWAYS_EAGER", "false").lower() == "true",
    # Propagate exceptions from eagerly-executed tasks so cascade failures are
    # visible in logs rather than silently captured in EagerResult. Has no effect
    # when task_always_eager is False.
    task_eager_propagates=os.getenv("CELERY_TASK_ALWAYS_EAGER", "false").lower()
    == "true",
    # Queue split: heavy Docling/Tesseract OCR is pinned to the `ingest`
    # queue (concurrency UI-controlled: the OCR host's request limit, see
    # worker_control.pool_sizes; app/services/request_slots.py limits the
    # requests themselves), everything else (LLM calls, embeddings, light I/O)
    # lands on `ai` (concurrency UI-controlled: the chat host's request limit
    # plus 2 processes, booted from the stored values by the entrypoint and
    # `make run`). The periodic recovery sweep and
    # other short DB-only housekeeping run on `maintenance`, on a worker of
    # their own: the sweep is what catches a worker stuck on a long model_gate
    # wait, so it must never queue behind one (#144). `interactive` is consumed
    # by the ingest and ai workers ahead of their own queue (see above), so a
    # split someone is waiting for does not sit behind queued analyses. `remote`
    # (see above) is consumed by the ingest worker too.
    task_default_queue="ai",
    task_routes=[
        route_by_host,
        {
            "app.tasks.document_processing.process_document_task": {"queue": "ingest"},
            **{name: {"queue": MAINTENANCE_QUEUE} for name in MAINTENANCE_TASKS},
            **{name: {"queue": INTERACTIVE_QUEUE} for name in INTERACTIVE_TASKS},
        },
    ],
)


# Tokens of the AI provenance scope each running task pushed, by task id.
_provenance_tokens: dict[str, Token] = {}


@task_prerun.connect
def _push_ai_provenance(task_id=None, **_kwargs) -> None:
    """Every task runs in an empty AI provenance scope, so a stage is never
    credited with the model of a call another task made."""
    from app.services.intelligence import ai_provenance

    _provenance_tokens[str(task_id)] = ai_provenance.push()


@task_postrun.connect
def _pop_ai_provenance(task_id=None, **_kwargs) -> None:
    """Give an enclosing task (an eager dispatch runs inside it) its scope back."""
    from app.services.intelligence import ai_provenance

    token = _provenance_tokens.pop(str(task_id), None)
    if token is not None:
        try:
            ai_provenance.pop(token)
        except ValueError:
            # Created in another context (a signal fired outside the task's
            # own); nothing to restore there.
            pass


@worker_init.connect
def _require_encryption_key(**_kwargs) -> None:
    """A worker without a usable SECRETS_ENCRYPTION_KEY would write mail in the
    clear (or fail on every credential), so it refuses to start."""
    from app.core.secrets import require_key

    require_key()


@worker_process_init.connect
def _dispose_inherited_db_connections(**_kwargs) -> None:
    """Give every prefork child its own DB connections.

    The parent imports app.config (and may touch the engine at boot), so its
    pooled psycopg sockets are inherited across fork(). Two children talking
    over the same socket corrupt each other's protocol state — seen as
    "can't change 'autocommit' now: INTRANS" and "server closed the connection
    unexpectedly" a second apart in different children. ``close=False`` drops
    the pool without closing sockets the parent still owns.
    """
    from app.config import engine

    engine.dispose(close=False)
