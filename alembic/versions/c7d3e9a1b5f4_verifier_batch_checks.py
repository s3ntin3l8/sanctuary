"""verifier checks waiting for, or travelling in, an Anthropic message batch

Revision ID: c7d3e9a1b5f4
Revises: b4e8a2c6d0f3
Create Date: 2026-12-18 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c7d3e9a1b5f4"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "b4e8a2c6d0f3"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # No foreign keys: the registry outlives the checks (and their case or
    # document) until the batch is deleted at Anthropic.
    op.create_table(
        "verifier_batches",
        sa.Column("batch_id", sa.String(), primary_key=True),
        sa.Column("endpoint_id", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "verifier_batch_checks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "case_id",
            sa.String(),
            sa.ForeignKey("cases.id", ondelete="CASCADE", onupdate="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "document_id",
            sa.Integer(),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("batch_id", sa.String(), nullable=True),
        sa.Column("endpoint_id", sa.String(), nullable=True),
        sa.Column("model", sa.String(), nullable=True),
        sa.Column("offered", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("request_hash", sa.String(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state_changed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_verifier_batch_checks_case_id", "verifier_batch_checks", ["case_id"]
    )
    op.create_index(
        "ix_verifier_batch_checks_batch_id", "verifier_batch_checks", ["batch_id"]
    )
    op.create_index(
        "uq_verifier_batch_checks_open_target",
        "verifier_batch_checks",
        ["case_id", sa.text("coalesce(document_id, 0)")],
        unique=True,
        postgresql_where=sa.text("state in ('waiting', 'submitting', 'submitted')"),
    )


def downgrade() -> None:
    op.drop_table("verifier_batch_checks")
    op.drop_table("verifier_batches")
