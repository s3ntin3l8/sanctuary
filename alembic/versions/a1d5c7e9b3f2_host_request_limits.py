"""one request limit per model host replaces the two worker-count settings

Revision ID: a1d5c7e9b3f2
Revises: c8e4a1f7d2b9
Create Date: 2026-12-17 09:00:00.000000

Data-only migration; rows without the old keys get the old defaults. ``workers.ocr_concurrency`` (default 4) already meant
requests, so the OCR host takes it; ``workers.ai_concurrency`` (default 2)
counted processes, and the chat host takes it when that is a different host
(the same host keeps the OCR value). Both old keys go. Limits already stored
per host are kept. The host keys are worked out as ``ai_config.host_key`` does
(copied here: a migration must not change when the app does).
"""

from collections.abc import Sequence
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a1d5c7e9b3f2"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "c8e4a1f7d2b9"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_DEFAULT_AI = 2
_OLD_DEFAULT_OCR = 4
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def _host_key(base_url: str, host_name: str) -> str:
    if host_name.strip():
        return host_name.strip().lower()
    url = base_url.strip()
    if "://" not in url:
        url = "//" + url
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        host = ""
    return "localhost" if host in _LOOPBACK or not host else host


def _active_host(ai: dict, active_key: str, env_url: str) -> str:
    instances = [i for i in ai.get("instances") or [] if isinstance(i, dict)]
    inst = next((i for i in instances if i.get("id") == ai.get(active_key)), None)
    if inst is None and instances:
        inst = instances[0]
    inst = inst or {}
    return _host_key(
        str(inst.get("base_url") or env_url), str(inst.get("host_name") or "")
    )


def _valid(value: object, default: int) -> int:
    ok = isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 16
    return value if ok else default  # type: ignore[return-value]


def _migrate(data: dict, env_url: str) -> dict | None:
    # A row without the old keys ran on the old defaults (OCR 4, AI 2), so it
    # gets the same first limits instead of the new default of 2.
    workers = data.get("workers")
    if not isinstance(workers, dict):
        workers = {}
    ai = dict(data.get("ai") or {})
    limits = dict(ai.get("host_limits") or {})
    chat_host = _active_host(ai, "active_chat_id", env_url)
    ocr_host = _active_host(ai, "active_ocr_id", env_url)
    limits.setdefault(
        ocr_host, _valid(workers.get("ocr_concurrency"), _OLD_DEFAULT_OCR)
    )
    if chat_host != ocr_host:
        limits.setdefault(
            chat_host, _valid(workers.get("ai_concurrency"), _OLD_DEFAULT_AI)
        )
    ai["host_limits"] = limits
    rest = {
        k: v
        for k, v in workers.items()
        if k not in ("ai_concurrency", "ocr_concurrency")
    }
    new = {**data, "ai": ai}
    if rest:
        new["workers"] = rest
    else:
        new.pop("workers", None)
    return None if new == data else new


def upgrade() -> None:
    from app.config import AI_BASE_URL

    bind = op.get_bind()
    table = sa.table(
        "app_settings",
        sa.column("id", sa.Integer),
        sa.column("settings_json", postgresql.JSONB(astext_type=sa.Text())),
    )
    for row_id, data in bind.execute(
        sa.select(table.c.id, table.c.settings_json)
    ).fetchall():
        if not isinstance(data, dict):
            continue
        updated = _migrate(data, AI_BASE_URL)
        if updated is not None:
            bind.execute(
                table.update().where(table.c.id == row_id).values(settings_json=updated)
            )


def downgrade() -> None:
    # The old counts cannot be told from the per-host limits; the defaults
    # apply again after a downgrade and the limits stay in place.
    pass
