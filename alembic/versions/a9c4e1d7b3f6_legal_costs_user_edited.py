"""legal_costs.user_edited: a user worked on the row (separate from its origin)

Revision ID: a9c4e1d7b3f6
Revises: e7a3c5d9b2f4
Create Date: 2026-12-15 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a9c4e1d7b3f6"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "e7a3c5d9b2f4"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "legal_costs",
        sa.Column(
            "user_edited", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    # Before this column, a user edit never cleared auto_created, and nothing
    # recorded who touched a row. Treat every existing row as worked on, so the
    # cover-letter fold can never delete a row a user changed under the old
    # release. Only rows written after this migration start unmarked.
    op.execute("UPDATE legal_costs SET user_edited = true")
    op.alter_column("legal_costs", "user_edited", server_default=None)


def downgrade() -> None:
    op.drop_column("legal_costs", "user_edited")
