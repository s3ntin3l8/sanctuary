"""Host keys, per-host limits, worker pool sizes and the limits migration."""

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.models.database import AppSettings
from app.services import ai_config
from app.services.ai_config import host_key


@pytest.fixture
def ai_row(db_session):
    """AppSettings singleton with an empty ``ai`` section."""
    row = db_session.query(AppSettings).first()
    if row is None:
        row = AppSettings(settings_json={})
        db_session.add(row)
    row.settings_json = {}
    db_session.commit()
    return row


def _instances(db, *instances, chat=None, ocr=None):
    row = db.query(AppSettings).first()
    row.settings_json = {
        "ai": {
            "instances": list(instances),
            "active_chat_id": chat,
            "active_ocr_id": ocr,
        }
    }
    db.commit()


def _inst(id_, url, host_name=""):
    return {
        "id": id_,
        "label": id_,
        "base_url": url,
        "provider": "auto",
        "api_key": "not-needed",  # pragma: allowlist secret
        "summary_model": "m",
        "ocr_model": "o",
        "host_name": host_name,
    }


# --- host_key ----------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "url, expected",
    [
        ("http://GPU-Box:11434", "gpu-box"),
        ("https://gpu-box:8443/v1", "gpu-box"),
        ("http://gpu-box", "gpu-box"),
        ("gpu-box:1234", "gpu-box"),
        ("http://localhost:11434", "localhost"),
        ("http://127.0.0.1:1234", "localhost"),
        ("http://[::1]:8080", "localhost"),
        ("https://api.anthropic.com", "api.anthropic.com"),
        ("http://192.168.2.50:11434", "192.168.2.50"),
        ("", "localhost"),
    ],
)
def test_host_key_is_the_host_name_without_port(url, expected):
    assert host_key(url) == expected


@pytest.mark.unit
def test_runs_on_is_the_host_key():
    assert host_key("http://proxy:4000", " GPU-Box ") == "gpu-box"
    assert host_key("http://proxy:4000", "") == "proxy"
    assert host_key("http://proxy:4000", None) == "proxy"


@pytest.mark.unit
def test_host_key_of_the_environment_endpoint(db_session, ai_row):
    # No instance stored: the config comes from the environment and has no id.
    cfg = ai_config.get_chat_config(db_session)
    assert cfg.id == ""
    assert ai_config.config_host_key(cfg) == host_key(cfg.base_url)


@pytest.mark.unit
def test_instance_runs_on_reaches_the_configs(db_session, ai_row):
    _instances(
        db_session,
        _inst("a", "http://proxy:4000", "gpu-box"),
        chat="a",
        ocr="a",
    )
    assert ai_config.chat_host(db_session) == "gpu-box"
    assert ai_config.ocr_host(db_session) == "gpu-box"


# --- limits ------------------------------------------------------------------


@pytest.mark.unit
def test_limit_defaults_to_two_and_roundtrips(db_session, ai_row):
    assert ai_config.get_host_limit(db_session, "gpu-box") == 2
    ai_config.set_host_limit(db_session, "gpu-box", 4)
    assert ai_config.get_host_limit(db_session, "gpu-box") == 4
    assert ai_config.get_host_limit(db_session, "other") == 2


@pytest.mark.unit
@pytest.mark.parametrize("bad", [0, 17, -1, 2.5, "x", None, True])
def test_set_limit_rejects_values_outside_one_to_sixteen(db_session, ai_row, bad):
    with pytest.raises(ValueError):
        ai_config.set_host_limit(db_session, "gpu-box", bad)


@pytest.mark.unit
@pytest.mark.parametrize("bad", [0, 99, "4", None, 3.5, True])
def test_unreadable_stored_limit_means_the_default_never_zero(db_session, ai_row, bad):
    ai_row.settings_json = {"ai": {"host_limits": {"gpu-box": bad}}}
    db_session.commit()
    assert ai_config.get_host_limit(db_session, "gpu-box") == 2


@pytest.mark.unit
def test_hosts_in_use_shares_one_row_between_chat_and_ocr(db_session, ai_row):
    _instances(
        db_session,
        _inst("a", "http://gpu-box:11434"),
        _inst("b", "http://GPU-BOX:8000"),
        chat="a",
        ocr="b",
    )
    with patch(
        "app.services.user_settings_service.get_extraction_engine",
        return_value="chandra",
    ):
        hosts = ai_config.hosts_in_use(db_session)
    assert hosts == [{"host": "gpu-box", "roles": ["chat", "ocr", "embed"], "limit": 2}]


@pytest.mark.unit
def test_hosts_in_use_separates_different_hosts_and_hides_ocr_for_docling(
    db_session, ai_row
):
    _instances(
        db_session,
        _inst("a", "http://chat-box:11434"),
        _inst("b", "http://ocr-box:8000"),
        chat="a",
        ocr="b",
    )
    ai_config.set_host_limit(db_session, "ocr-box", 5)
    with patch(
        "app.services.user_settings_service.get_extraction_engine",
        return_value="chandra",
    ):
        both = ai_config.hosts_in_use(db_session)
    assert both == [
        {"host": "chat-box", "roles": ["chat", "embed"], "limit": 2},
        {"host": "ocr-box", "roles": ["ocr"], "limit": 5},
    ]
    with patch(
        "app.services.user_settings_service.get_extraction_engine",
        return_value="docling",
    ):
        assert [h["host"] for h in ai_config.hosts_in_use(db_session)] == ["chat-box"]


@pytest.mark.unit
def test_publish_writes_stored_limits_and_defaults_for_hosts_in_use(db_session, ai_row):
    _instances(db_session, _inst("a", "http://gpu-box:11434"), chat="a", ocr="a")
    ai_config.set_host_limit(db_session, "retired-host", 3)
    with patch("app.services.request_slots.set_limits") as set_limits:
        ai_config.publish_host_limits(db_session)
    published = set_limits.call_args.args[0]
    assert published["retired-host"] == 3
    assert published["gpu-box"] == 2


# --- worker pool sizes ---------------------------------------------------------


@pytest.mark.unit
def test_ai_worker_runs_the_chat_limit_plus_two_processes(db_session, ai_row):
    from app.services.worker_control import pool_sizes

    _instances(
        db_session,
        _inst("a", "http://chat-box:11434"),
        _inst("b", "http://ocr-box:8000"),
        chat="a",
        ocr="b",
    )
    ai_config.set_host_limit(db_session, "chat-box", 4)
    ai_config.set_host_limit(db_session, "ocr-box", 3)
    assert pool_sizes(db_session) == {"ai": 6, "ingest": 5}


@pytest.mark.unit
def test_live_resize_for_limit_four_sets_six_ai_processes(db_session, ai_row):
    from app.services.worker_control import apply_pool_sizes

    _instances(db_session, _inst("a", "http://gpu-box:11434"), chat="a", ocr="a")
    ai_config.set_host_limit(db_session, "gpu-box", 4)
    celery = MagicMock()
    celery.control.inspect.return_value.stats.return_value = {
        "ai@x": {"pool": {"max-concurrency": 4}},
        "ingest@x": {"pool": {"max-concurrency": 2}},
    }
    with patch("app.tasks.celery_app.celery_app", celery):
        res = apply_pool_sizes(db_session)
    assert res["ai"]["nodes"] == [{"node": "ai@x", "from": 4, "to": 6}]
    assert res["ingest"]["nodes"] == [{"node": "ingest@x", "from": 2, "to": 6}]
    celery.control.pool_grow.assert_any_call(2, destination=["ai@x"])


@pytest.mark.unit
def test_sizes_follow_another_active_endpoint_and_runs_on(db_session, ai_row):
    from app.services.worker_control import pool_sizes

    _instances(
        db_session,
        _inst("a", "http://box-a:11434"),
        _inst("b", "http://box-b:11434"),
        chat="a",
        ocr="a",
    )
    ai_config.set_host_limit(db_session, "box-a", 8)
    assert pool_sizes(db_session)["ai"] == 10
    ai_config.set_active(db_session, "chat", "b")  # box-b has no limit set
    assert pool_sizes(db_session)["ai"] == 4
    _instances(
        db_session,
        _inst("a", "http://box-a:11434", "box-b"),  # now also box-b
        _inst("b", "http://box-b:11434"),
        chat="a",
        ocr="a",
    )
    ai_config.set_host_limit(db_session, "box-b", 5)
    assert pool_sizes(db_session) == {"ai": 7, "ingest": 7}


# --- migration -----------------------------------------------------------------


def _migration():
    path = next(Path("alembic/versions").glob("a1d5c7e9b3f2_*.py"))
    spec = importlib.util.spec_from_file_location("host_limits_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
def test_migration_ocr_host_takes_the_ocr_value_and_a_other_chat_host_the_ai_value():
    m = _migration()
    data = {
        "workers": {"ai_concurrency": 3, "ocr_concurrency": 6},
        "ai": {
            "instances": [
                {"id": "a", "base_url": "http://chat-box:11434"},
                {"id": "b", "base_url": "http://ocr-box:8000"},
            ],
            "active_chat_id": "a",
            "active_ocr_id": "b",
        },
    }
    out = m._migrate(data, "http://127.0.0.1:11434")
    assert out["ai"]["host_limits"] == {"ocr-box": 6, "chat-box": 3}
    assert "workers" not in out
    assert out["ai"]["instances"] == data["ai"]["instances"]


@pytest.mark.unit
def test_migration_same_host_keeps_the_ocr_value():
    m = _migration()
    data = {
        "workers": {"ai_concurrency": 3, "ocr_concurrency": 6, "other": 1},
        "ai": {
            "instances": [
                {"id": "a", "base_url": "http://gpu-box:11434"},
                {"id": "b", "base_url": "http://GPU-BOX:8000"},
            ],
            "active_chat_id": "a",
            "active_ocr_id": "b",
        },
    }
    out = m._migrate(data, "http://127.0.0.1:11434")
    assert out["ai"]["host_limits"] == {"gpu-box": 6}
    assert out["workers"] == {"other": 1}


@pytest.mark.unit
def test_migration_uses_runs_on_old_defaults_and_the_environment_endpoint():
    m = _migration()
    out = m._migrate(
        {"workers": {"ocr_concurrency": 99}, "ai": {}}, "http://127.0.0.1:11434"
    )
    # Unreadable old values fall back to the old defaults; env endpoint = localhost.
    assert out["ai"]["host_limits"] == {"localhost": 4}
    named = m._migrate(
        {
            "workers": {"ai_concurrency": 5},
            "ai": {
                "instances": [
                    {"id": "a", "base_url": "http://proxy:4000", "host_name": "Box-1"}
                ],
                "active_chat_id": "a",
                "active_ocr_id": "a",
            },
        },
        "http://127.0.0.1:11434",
    )
    assert named["ai"]["host_limits"] == {"box-1": 4}


@pytest.mark.unit
def test_migration_leaves_rows_without_old_settings_and_keeps_stored_limits():
    m = _migration()
    # No old keys: the old defaults (OCR 4) become the first limits.
    assert m._migrate({"ai": {}}, "http://x")["ai"]["host_limits"] == {"x": 4}
    stored = {"ai": {"host_limits": {"x": 3}}}
    assert m._migrate(stored, "http://x") is None
    out = m._migrate(
        {
            "workers": {"ocr_concurrency": 7},
            "ai": {"host_limits": {"localhost": 9}},
        },
        "http://127.0.0.1:11434",
    )
    assert out["ai"]["host_limits"] == {"localhost": 9}


@pytest.mark.unit
def test_read_only_transaction_is_ended_before_a_slot_wait():
    from unittest.mock import MagicMock

    from app.services.intelligence._ai_call import _release_read_transaction

    db = MagicMock()
    db.in_transaction.return_value = True
    db.new, db.dirty, db.deleted = [], [], []
    _release_read_transaction(db)
    db.rollback.assert_called_once()

    pending = MagicMock()
    pending.in_transaction.return_value = True
    pending.new, pending.dirty, pending.deleted = [object()], [], []
    _release_read_transaction(pending)
    pending.rollback.assert_not_called()
