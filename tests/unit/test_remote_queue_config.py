"""The `remote` queue is consumed by the ingest worker, ahead of `ingest`."""

from pathlib import Path

import pytest

from app.tasks.celery_app import TASK_QUEUES

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.unit
def test_remote_comes_right_after_interactive():
    assert TASK_QUEUES == ("interactive", "remote", "maintenance", "ingest", "ai")


@pytest.mark.unit
@pytest.mark.parametrize("path", ["Makefile", "docker/worker-ingest-entrypoint.sh"])
def test_the_ingest_worker_takes_remote_before_ingest(path):
    assert "-Q interactive,remote,ingest" in (ROOT / path).read_text()


@pytest.mark.unit
@pytest.mark.parametrize("path", ["docker-compose.yml", "docker-compose.traefik.yml"])
def test_the_combined_worker_example_lists_every_queue_in_order(path):
    assert "-Q interactive,remote,maintenance,ingest,ai" in (ROOT / path).read_text()


@pytest.mark.unit
def test_no_other_worker_takes_remote():
    for path in (
        "docker/worker-ai-entrypoint.sh",
        "docker/worker-maintenance-entrypoint.sh",
    ):
        assert "remote," not in (ROOT / path).read_text()
