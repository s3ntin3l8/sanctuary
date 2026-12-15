"""Pipeline stages record the app version that produced their output

Revision ID: b7d3f1a9c5e2
Revises: a9c4e1d7b3f6
Create Date: 2026-12-15 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7d3f1a9c5e2"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "a9c4e1d7b3f6"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "document_pipeline_stages",
        sa.Column("app_version", sa.String(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("document_pipeline_stages", "app_version")
