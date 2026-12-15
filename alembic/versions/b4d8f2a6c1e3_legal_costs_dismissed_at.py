"""legal_costs.dismissed_at: the user removed an automatic row

Revision ID: b4d8f2a6c1e3
Revises: a9c4e1d7b3f6
Create Date: 2026-12-15 13:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b4d8f2a6c1e3"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "a9c4e1d7b3f6"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "legal_costs", sa.Column("dismissed_at", sa.DateTime(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("legal_costs", "dismissed_at")
