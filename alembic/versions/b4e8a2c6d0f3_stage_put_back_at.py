"""date a claimed pipeline stage that was put back for a full host

``started_at`` stays what ``mark_started`` writes (a worker really runs the
stage). A task put back for a full model host keeps its claim and dates it here
instead, so the recovery sweep does not reset it while it waits.

Revision ID: b4e8a2c6d0f3
Revises: a1d5c7e9b3f2
Create Date: 2026-12-17 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b4e8a2c6d0f3"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "a1d5c7e9b3f2"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "document_pipeline_stages",
        sa.Column("put_back_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("document_pipeline_stages", "put_back_at")
