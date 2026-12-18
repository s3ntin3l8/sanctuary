"""Maintenance operations behind Settings → Data (danger zone)."""

import contextlib
import logging
import shutil
from pathlib import Path
from typing import cast

from sqlalchemy import text
from sqlalchemy.engine import CursorResult, Engine
from sqlalchemy.orm import Session

from app import config as cfg
from app.core.cache import cache
from app.core.safe_error import describe_exception
from app.models.database import Base, UserSettings
from app.models.enums import AuditEventType
from app.services import audit_service
from app.services.case_service import seed_triage_case
from app.services.storage_usage import SYSTEM_DIRS

logger = logging.getLogger(__name__)


# Tables preserved across a workspace clear: the account, its per-user prefs,
# global app/AI config (API keys, connected accounts, bootstrap_admin pin), the
# audit trail, and the Gmail header index (a mirror of the mailbox, not
# workspace data — wiping it would force a full re-index before re-importing).
# Everything else is workspace/domain data and is wiped.
_PRESERVED_TABLES = (
    "users",
    "user_settings",
    "app_settings",
    "audit_logs",
    "gmail_message_index",
    # Batches still held at Anthropic: the delete step needs their ids even
    # after the checks that sent them were wiped (ids only, no data).
    "verifier_batches",
)


def reset_ai_enrichment(db: Session) -> tuple[int, int]:
    """Clear every AI-derived field and all vectors. Returns (docs_reset, vectors_cleared)."""
    # embedding lives on the document_chunks row itself, so deleting the
    # chunk rows drops their vectors too.
    vectors_cleared = cast(
        CursorResult, db.execute(text("DELETE FROM document_chunks"))
    ).rowcount

    result = db.execute(
        text(
            "UPDATE documents SET "
            "ai_summary = NULL, ai_summary_created_at = NULL, "
            "ai_summary_approved_at = NULL, "
            "significance_tier = NULL, key_passages = NULL "
            "WHERE 1=1"
        )
    )
    docs_reset = cast(CursorResult, result).rowcount
    audit_service.record(db, AuditEventType.MAINTENANCE_RESET_AI_ENRICHMENT)
    db.commit()

    return docs_reset, vectors_cleared


def clear_all_data(db: Session) -> tuple[int, int]:
    """Wipe every domain table and file artifact. Returns (rows_deleted, disk_items)."""
    # Purge queued Celery tasks so in-flight jobs don't repopulate rows.
    try:
        from app.tasks.celery_app import TASK_QUEUES, celery_app  # noqa: PLC0415

        # purge() empties only the queues this process has declared, which is
        # the default one plus those it happened to route a task to.
        for name in TASK_QUEUES:
            celery_app.amqp.queues[name]
        celery_app.control.purge()
    except Exception as exc:
        logger.warning("Could not purge Celery queue: %s", describe_exception(exc))

    # Wipe all domain tables; skip _PRESERVED_TABLES. NOTE: "users" must stay
    # in _PRESERVED_TABLES — user_settings has an ondelete="CASCADE" FK to
    # users, so deleting users would cascade-delete user_settings regardless
    # of this skip list.
    rows_deleted = 0
    for table in reversed(Base.metadata.sorted_tables):
        if table.name in _PRESERVED_TABLES:
            continue
        rows_deleted += cast(CursorResult, db.execute(table.delete())).rowcount
    # Tracked Gmail failures point at mail whose bundles were just wiped; the
    # connection and watermark stay (re-importing is a deliberate action).
    for user_settings in db.query(UserSettings).all():
        data = user_settings.settings_json or {}
        if data.get("gmail_failed_message_ids"):
            user_settings.settings_json = {**data, "gmail_failed_message_ids": []}
    audit_service.record(db, AuditEventType.MAINTENANCE_CLEAR_ALL_DATA)
    db.commit()

    # Restore the _TRIAGE singleton — many ingest paths require this FK target.
    seed_triage_case(db)
    # seed_triage_case early-returns without committing when _TRIAGE already
    # exists (it doesn't here, since cases was just wiped, but don't rely on
    # that) — ensure the session's write transaction is closed before VACUUM,
    # which cannot run while any connection holds a write lock.
    db.commit()

    # Reclaim freed pages so the "DB size" stat actually shrinks — Postgres
    # doesn't return space to the OS on DELETE, and even a plain VACUUM only
    # marks it reusable rather than shrinking the relation files. VACUUM FULL
    # rewrites each table and does shrink them; safe to run here since every
    # table was just emptied. Use db.get_bind(), not the module-level `engine`
    # import: the test suite rebinds SessionLocal to a separate test engine
    # without touching app.config.engine, so a hardcoded `engine.connect()`
    # here would silently VACUUM the wrong database (or the real dev DB) under
    # test. VACUUM can't run inside a transaction block, hence AUTOCOMMIT.
    try:
        bind = db.get_bind()
        conn_cm = (
            bind.connect() if isinstance(bind, Engine) else contextlib.nullcontext(bind)
        )
        with conn_cm as conn:
            conn.execution_options(isolation_level="AUTOCOMMIT")
            conn.exec_driver_sql("VACUUM FULL")
    except Exception as exc:
        logger.warning(
            "VACUUM after clear-all-data failed: %s", describe_exception(exc)
        )

    # Wipe filesystem artifacts.
    # SYSTEM_DIRS (app.services.storage_usage) says which folders are not cases.
    # gmail_raw is the local copy of fetched Gmail mail: kept so a wipe can be
    # followed by an offline re-import; the Import page's "Clear cache" is the
    # deliberate way to delete it.
    disk_items = 0

    def _clear_dir_contents(path: Path) -> int:
        removed = 0
        if not path.exists():
            return removed
        for item in path.iterdir():
            try:
                shutil.rmtree(item) if item.is_dir() else item.unlink()
                removed += 1
            except Exception as exc:
                logger.warning("Could not remove %s: %s", item, describe_exception(exc))
        return removed

    # Per-case directories (anything in DATA_DIR that isn't a known system dir).
    for entry in cfg.DATA_DIR.iterdir():
        if entry.is_dir() and entry.name not in SYSTEM_DIRS:
            try:
                shutil.rmtree(entry)
                disk_items += 1
            except Exception as exc:
                logger.warning(
                    "Could not remove %s: %s", entry, describe_exception(exc)
                )

    # _TRIAGE upload artifacts (keep the dir itself).
    disk_items += _clear_dir_contents(cfg.DATA_DIR / "_TRIAGE")

    # Scan pipeline staging dirs (keep the dirs, clear contents).
    for scan_dir in (
        cfg.SCAN_INCOMING_DIR,
        cfg.SCAN_PROCESSING_DIR,
        cfg.SCAN_PROCESSED_DIR,
        cfg.SCAN_FAILED_DIR,
    ):
        disk_items += _clear_dir_contents(scan_dir)

    # AI debug logs (keep the dir, clear contents).
    disk_items += _clear_dir_contents(cfg.DATA_DIR / "ai_debug")

    cache.clear()

    return rows_deleted, disk_items
