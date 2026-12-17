"""Split jobs a person is waiting for jump the queue (#650)."""

from unittest.mock import MagicMock

import pytest
from kombu.transport.redis import Channel

from app.services import system_status
from app.tasks.celery_app import (
    INTERACTIVE_QUEUE,
    INTERACTIVE_STREAK_MAX,
    INTERACTIVE_TASKS,
    TASK_QUEUES,
    QueuePriorityCycle,
    celery_app,
)


def _queue_for(task_name: str) -> str:
    return celery_app.amqp.router.route({}, task_name)["queue"].name


@pytest.mark.unit
def test_both_slicing_tasks_run_on_the_interactive_queue():
    celery_app.loader.import_default_modules()
    for name in (
        "app.tasks.prepare_slicing.prepare_document_slicing_task",
        "app.tasks.prepare_slicing.prepare_slicing_task",
    ):
        assert name in celery_app.tasks
        assert _queue_for(name) == INTERACTIVE_QUEUE


@pytest.mark.unit
def test_other_tasks_keep_their_queue():
    assert _queue_for("app.tasks.document_processing.process_document_task") == "ingest"
    assert _queue_for("app.tasks.document_processing.metadata_task") == "ai"
    assert _queue_for("app.tasks.maintenance.recover_pipeline_task") == "maintenance"
    assert len(INTERACTIVE_TASKS) == 2


def _requested_queues(channel) -> list[str]:
    """The keys of the next BRPOP, without the trailing timeout."""
    send = channel.client.connection.send_command
    channel._brpop_start()
    command, *keys, _timeout = send.call_args.args
    assert command == "BRPOP"
    # Unprioritised messages live in the list named after the queue; those keys
    # come first.
    return keys[: len(channel.active_queues)]


@pytest.mark.unit
@pytest.mark.parametrize(
    "queues",
    [
        ("interactive", "ai"),
        # Consume order must not matter: kombu loses it anyway.
        ("ai", "interactive"),
        ("interactive", "ingest"),
        ("ai", "ingest", "maintenance", "interactive"),
    ],
)
def test_a_worker_asks_redis_in_priority_order_also_after_a_job(monkeypatch, queues):
    monkeypatch.setattr(Channel, "_get_client", lambda self: MagicMock())
    expected = [q for q in TASK_QUEUES if q in queues]

    with celery_app.connection_for_read() as connection:
        channel = connection.default_channel
        for queue in queues:
            channel.basic_consume(
                queue, no_ack=True, callback=lambda m: None, consumer_tag=queue
            )
        assert _requested_queues(channel) == expected

        # Deliver a job from the first queue: round robin would now move it last.
        monkeypatch.setattr(channel.connection, "_deliver", lambda *a: None)
        channel.client.parse_response.return_value = (expected[0].encode(), b"{}")
        channel._brpop_read()

        assert _requested_queues(channel) == expected


@pytest.mark.unit
def test_a_long_interactive_run_reorders_the_next_brpop(monkeypatch):
    monkeypatch.setattr(Channel, "_get_client", lambda self: MagicMock())
    with celery_app.connection_for_read() as connection:
        channel = connection.default_channel
        for queue in ("interactive", "ai"):
            channel.basic_consume(
                queue, no_ack=True, callback=lambda m: None, consumer_tag=queue
            )
        monkeypatch.setattr(channel.connection, "_deliver", lambda *a: None)
        channel.client.parse_response.return_value = (b"interactive", b"{}")
        for _ in range(INTERACTIVE_STREAK_MAX):
            assert _requested_queues(channel) == ["interactive", "ai"]
            channel._brpop_read()

        assert _requested_queues(channel) == ["ai", "interactive"]
        channel.client.parse_response.return_value = (b"ai", b"{}")
        channel._brpop_read()
        assert _requested_queues(channel) == ["interactive", "ai"]


@pytest.mark.unit
def test_a_long_interactive_run_lets_the_own_queue_through_once():
    cycle = QueuePriorityCycle({"ai", "interactive"})
    assert cycle.consume(2) == ["interactive", "ai"]
    for _ in range(INTERACTIVE_STREAK_MAX):
        cycle.rotate("interactive")
    assert cycle.consume(2) == ["ai", "interactive"]
    cycle.rotate("ai")
    assert cycle.consume(2) == ["interactive", "ai"]


@pytest.mark.unit
def test_unknown_queues_follow_in_name_order():
    cycle = QueuePriorityCycle({"zeta", "ai", "alpha", "interactive"})
    assert cycle.consume(4) == ["interactive", "ai", "alpha", "zeta"]


@pytest.mark.unit
def test_status_reports_the_interactive_backlog_but_no_such_worker(monkeypatch):
    client = MagicMock()
    client.llen.side_effect = lambda name: {INTERACTIVE_QUEUE: 2}.get(name, 0)
    monkeypatch.setattr(system_status.redis.Redis, "from_url", lambda *a, **k: client)
    inspect = MagicMock()
    inspect.stats.return_value = {"ingest@h": {}, "ai@h": {}, "maintenance@h": {}}
    monkeypatch.setattr(celery_app.control, "inspect", lambda **k: inspect)

    assert system_status.queue_depth() == {
        "interactive": 2,
        "remote": 0,
        "maintenance": 0,
        "ingest": 0,
        "ai": 0,
    }
    assert [w["name"] for w in system_status._inspect_workers()] == [
        "ingest",
        "ai",
        "maintenance",
    ]


@pytest.mark.unit
def test_clearing_all_data_empties_every_queue(db_session, monkeypatch):
    from app.services.maintenance_service import clear_all_data

    # A process that has routed nothing yet, as after a restart of the web app.
    monkeypatch.setattr(celery_app.amqp, "queues", celery_app.amqp.Queues({}))
    purged: list[set[str]] = []
    monkeypatch.setattr(
        celery_app.control,
        "purge",
        lambda: purged.append(set(celery_app.amqp.queues.consume_from)),
    )
    clear_all_data(db_session)

    assert purged and set(TASK_QUEUES) <= purged[0]
