"""The backfill of ``legal_costs.advance_for``."""

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import text

from app.models.database import Case, LegalCost
from app.models.enums import CaseStatus, CostCategory, CostStatus, Jurisdiction

pytestmark = pytest.mark.integration

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "alembic/versions/c8e4a1f7d2b9_legal_cost_advance_for.py"
)


@pytest.mark.parametrize(
    "vat_rate,expected", [(0.19, "lawyer"), (0.0, "court"), (None, None)]
)
def test_backfill_reads_the_fee_from_the_vat_rate(db_session, vat_rate, expected):
    spec = importlib.util.spec_from_file_location("advance_for_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db_session.add(
        Case(
            id="ADV-1",
            title="Test",
            status=CaseStatus.INTAKE,
            jurisdiction=Jurisdiction.DE,
        )
    )
    row = LegalCost(
        case_id="ADV-1",
        category=CostCategory.VORSCHUSS,
        title="Vorschuss",
        amount_net=100.0,
        amount_gross=100.0,
        status=CostStatus.OFFEN,
        auto_created=True,
    )
    db_session.add(row)
    db_session.flush()
    # Set after the insert: the column default would replace a None.
    row.vat_rate = vat_rate
    db_session.flush()

    db_session.execute(text(module.BACKFILL))
    db_session.refresh(row)

    assert row.advance_for == expected
