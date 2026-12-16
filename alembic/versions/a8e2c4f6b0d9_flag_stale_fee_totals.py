"""flag stored cost totals for recomputation after the fee table correction

Revision ID: a8e2c4f6b0d9
Revises: b7d3f1a9c5e2
Create Date: 2026-12-16 09:00:00.000000

Data-only migration. It only sets a flag: the recomputation itself needs the
service and therefore the current ORM models, so the app runs it at startup
(``case_service.recompute_stale_fee_totals``), after all migrations. A database
without cases gets no flag.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a8e2c4f6b0d9"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "b7d3f1a9c5e2"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KEY = "fee_totals_stale"

_app_settings = sa.table(
    "app_settings",
    sa.column("id", sa.Integer),
    sa.column("settings_json", postgresql.JSONB(astext_type=sa.Text())),
)


def upgrade() -> None:
    bind = op.get_bind()
    has_cases = bind.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM cases WHERE id <> '_TRIAGE')")
    ).scalar()
    if not has_cases:
        return
    row = bind.execute(
        sa.select(_app_settings.c.id, _app_settings.c.settings_json)
        .order_by(_app_settings.c.id)
        .limit(1)
    ).first()
    if row is None:
        bind.execute(_app_settings.insert().values(settings_json={_KEY: True}))
        return
    bind.execute(
        _app_settings.update()
        .where(_app_settings.c.id == row.id)
        .values(settings_json={**(row.settings_json or {}), _KEY: True})
    )


def downgrade() -> None:
    pass
