"""An advance payment records whether it is for the lawyer or the court

Revision ID: c8e4a1f7d2b9
Revises: a8e2c4f6b0d9
Create Date: 2026-12-16 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8e4a1f7d2b9"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = "a8e2c4f6b0d9"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Lawyer advances are booked with VAT, court advances at 0; no rate stays NULL
# (unknown, counted on top). A lawyer advance whose VAT the user edited to 0
# can't be told apart from a court one and is backfilled as ``court``.
BACKFILL = (
    "UPDATE legal_costs SET advance_for = "
    "CASE WHEN vat_rate > 0 THEN 'lawyer' WHEN vat_rate = 0 THEN 'court' END "
    "WHERE auto_created AND category = 'VORSCHUSS'"
)


def upgrade() -> None:
    op.add_column("legal_costs", sa.Column("advance_for", sa.String(), nullable=True))
    op.execute(BACKFILL)


def downgrade() -> None:
    op.drop_column("legal_costs", "advance_for")
