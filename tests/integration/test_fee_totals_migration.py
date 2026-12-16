"""The data migration that flags stored cost totals as stale."""

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

from app.models.database import AppSettings, Case
from app.models.enums import CaseStatus, Jurisdiction

pytestmark = pytest.mark.integration

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "alembic/versions/a8e2c4f6b0d9_flag_stale_fee_totals.py"
)


def _upgrade(db):
    spec = importlib.util.spec_from_file_location("fee_totals_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with patch("alembic.op.get_bind", return_value=db.connection()):
        module.upgrade()
    db.expire_all()


def _add_case(db):
    db.add(
        Case(
            id="FEE-1",
            title="Test",
            status=CaseStatus.INTAKE,
            jurisdiction=Jurisdiction.DE,
        )
    )
    db.flush()


def test_a_database_without_cases_is_not_flagged(db_session):
    db_session.query(AppSettings).delete()
    _upgrade(db_session)
    assert db_session.query(AppSettings).count() == 0


@pytest.mark.parametrize("existing", [None, {"keep": 1}])
def test_a_database_with_cases_is_flagged(db_session, existing):
    db_session.query(AppSettings).delete()
    if existing is not None:
        db_session.add(AppSettings(settings_json=existing))
    _add_case(db_session)

    _upgrade(db_session)

    row = db_session.query(AppSettings).one()
    assert row.settings_json == {**(existing or {}), "fee_totals_stale": True}
