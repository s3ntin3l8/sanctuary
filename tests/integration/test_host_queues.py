"""Embeddings and the verifier follow their host (#657).

The queue of each task comes from the real Celery router; the request limit is
counted by a real Redis. Three setups: everything on one host, embeddings and
verifier on another host, both on a second host of their own.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis
from sqlalchemy import text
from testcontainers.core.container import DockerContainer
from testcontainers.core.waiting_utils import wait_for_logs

import app.services.request_slots as rs
from app.models.database import Document, User
from app.models.enums import PipelineStage, StageStatus
from app.services import ai_config
from app.services.ai_config import VerifierSettings
from app.services.intelligence import verifier
from app.services.pipeline_status import (
    claim_stage_for_dispatch,
    stages_dict,
)
from app.tasks import host_routing
from app.tasks.celery_app import REMOTE_QUEUE, TASK_QUEUES, celery_app

pytestmark = pytest.mark.integration

HOST_TASKS = (
    "app.tasks.generate_embedding.generate_embedding_task",
    "app.tasks.generate_embedding.reindex_all_embeddings_task",
    "app.tasks.verify.verify_document_task",
    "app.tasks.verify.verify_case_task",
    "app.tasks.verify.verify_case_brief_task",
)
EMBED_TASKS = HOST_TASKS[:2]
VERIFY_TASKS = HOST_TASKS[2:]


@pytest.fixture(scope="module", autouse=True)
def _redis():
    with DockerContainer("redis:8-alpine").with_exposed_ports(6379) as container:
        wait_for_logs(container, "Ready to accept connections")
        url = (
            f"redis://{container.get_container_host_ip()}:"
            f"{container.get_exposed_port(6379)}/0"
        )
        client = redis.Redis.from_url(url, decode_responses=True)
        previous = (rs._sync_client, rs._acquire_script)
        rs._sync_client, rs._acquire_script = client, None
        yield client
        rs._sync_client, rs._acquire_script = previous


@pytest.fixture
def hosts() -> dict[str, str]:
    """Host names no other test uses."""
    tag = uuid.uuid4().hex[:6]
    return {"chat": f"chat-{tag}", "other": f"other-{tag}", "third": f"third-{tag}"}


def _inst(id_: str, host: str, **extra) -> dict:
    return {
        "id": id_,
        "label": id_,
        "base_url": f"http://{host}:11434",
        "provider": "auto",
        "api_key": "not-needed",  # pragma: allowlist secret
        "summary_model": "m",
        "embed_model": "e",
        "embed_dim": 768,
        **extra,
    }


def _setup(db, *, chat: str, embed: str, verifier_host: str | None = None, **kw):
    """Chat, embedding and (optionally) verifier endpoints on the given hosts."""
    ai_config.save_instance(db, _inst("i_chat", chat))
    ai_config.save_instance(db, _inst("i_embed", embed))
    ai_config.set_active(db, "chat", "i_chat")
    ai_config.set_active(db, "embed", "i_embed")
    if verifier_host is not None:
        ai_config.save_instance(db, _inst("i_ver", verifier_host))
        ai_config.save_verifier_settings(
            db,
            VerifierSettings(
                enabled=kw.get("enabled", True),
                instance_id="i_ver",
                model="vm",
                groups=ai_config.VERIFIER_GROUPS,
                all_cases=True,
                case_ids=(),
            ),
        )


def _queue(name: str) -> str:
    return celery_app.amqp.router.route({}, name, (), {})["queue"].name


def _on_queue(task, queue: str):
    """Run ``task`` as a message taken from ``queue``."""
    task.push_request(delivery_info={"routing_key": queue})
    return task


class _Tracker:
    """Counts requests running at once, across threads."""

    def __init__(self, hold: float = 0.15) -> None:
        self.hold = hold
        self.running = 0
        self.peak = 0
        self._lock = threading.Lock()

    def request(self) -> None:
        with self._lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(self.hold)
        with self._lock:
            self.running -= 1


@contextlib.contextmanager
def _fake_http(tracker: _Tracker):
    """Every embedding POST and verifier stream is a tracked request."""
    from app.services import embeddings

    async def post(self, *a, **k):
        await asyncio.to_thread(tracker.request)
        return MagicMock(
            json=lambda: {"embedding": [0.1] * 768}, raise_for_status=lambda: None
        )

    with (
        patch.object(
            embeddings.embed_provider,
            "get_embedding_params",
            new=AsyncMock(return_value={"url": "http://x", "json": {}, "headers": {}}),
        ),
        patch("httpx.AsyncClient.post", post),
        patch.object(
            verifier.AIProvider,
            "get_type",
            new=AsyncMock(return_value=verifier.ProviderType.ANTHROPIC),
        ),
        patch.object(
            verifier.AIProvider,
            "get_generate_params",
            new=AsyncMock(return_value={"url": "http://x", "json": {}, "headers": {}}),
        ),
        patch.object(
            verifier,
            "_stream",
            lambda *a, **k: (tracker.request(), ("{}", {}, "end_turn", None))[1],
        ),
    ):
        yield


def _embedding_request(cfg) -> None:
    from app.services import embeddings

    asyncio.run(embeddings._post_embedding("text", cfg, "embed:test"))


def _verifier_request(cfg) -> None:
    from app.dependencies import get_db_session

    db = get_db_session()
    try:
        verifier._call(
            db,
            cfg,
            system_prompt="s",
            user_prompt="u",
            kind="doc",
            scope_id="1",
            doc_id=None,
            batch_id=None,
            case_id="X",
        )
    finally:
        db.close()


def _chat_request(tracker: _Tracker, host: str) -> None:
    with rs.request_slot(host, timeout=30):
        tracker.request()


def _run_all(*calls) -> None:
    threads = [threading.Thread(target=c) for c in calls]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


# --- queue per setup --------------------------------------------------------------


def test_every_host_routed_task_is_known_to_the_router():
    celery_app.loader.import_default_modules()
    assert set(HOST_TASKS) <= set(celery_app.tasks)
    assert REMOTE_QUEUE in TASK_QUEUES


def test_everything_on_one_host_stays_on_ai(db_session, hosts):
    _setup(
        db_session, chat=hosts["chat"], embed=hosts["chat"], verifier_host=hosts["chat"]
    )
    assert {_queue(n) for n in HOST_TASKS} == {"ai"}


def test_embeddings_and_verifier_elsewhere_go_to_remote(db_session, hosts):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    assert {_queue(n) for n in HOST_TASKS} == {REMOTE_QUEUE}


def test_a_verifier_on_the_ocr_host_stays_on_ai_to_take_the_gate_before_a_slot(
    db_session, hosts
):
    from app.services.user_settings_service import set_extraction_engine

    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    ai_config.save_instance(db_session, _inst("i_ocr", hosts["other"]))
    ai_config.set_active(db_session, "ocr", "i_ocr")
    set_extraction_engine(db_session, "chandra")
    assert _queue("app.tasks.verify.verify_document_task") == "ai"
    set_extraction_engine(db_session, "docling")
    assert _queue("app.tasks.verify.verify_document_task") == REMOTE_QUEUE


def test_each_role_follows_its_own_host(db_session, hosts):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["chat"],
        verifier_host=hosts["other"],
    )
    assert {_queue(n) for n in EMBED_TASKS} == {"ai"}
    assert {_queue(n) for n in VERIFY_TASKS} == {REMOTE_QUEUE}


def test_runs_on_makes_a_different_url_the_chat_host(db_session, hosts):
    _setup(db_session, chat=hosts["chat"], embed=hosts["other"])
    ai_config.save_instance(
        db_session, _inst("i_embed", hosts["other"], host_name=hosts["chat"])
    )
    assert {_queue(n) for n in EMBED_TASKS} == {"ai"}


def test_no_verifier_chosen_stays_on_ai(db_session, hosts):
    _setup(db_session, chat=hosts["chat"], embed=hosts["other"])
    assert {_queue(n) for n in VERIFY_TASKS} == {"ai"}


def test_unreadable_settings_go_to_ai(db_session, hosts):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    with patch("app.dependencies.get_db_session", side_effect=RuntimeError("down")):
        assert {_queue(n) for n in HOST_TASKS} == {"ai"}


def test_new_hosts_appear_with_their_roles(db_session, hosts):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    by_host = {h["host"]: h["roles"] for h in ai_config.hosts_in_use(db_session)}
    assert by_host[hosts["chat"]][0] == "chat"
    assert "embed" not in by_host[hosts["chat"]]
    assert by_host[hosts["other"]] == ["embed", "verifier"]


# --- the limit ----------------------------------------------------------------------


def test_chat_embedding_and_verifier_on_one_host_never_exceed_the_limit(
    db_session, hosts
):
    host = hosts["chat"]
    _setup(db_session, chat=host, embed=host, verifier_host=host)
    rs.set_limit(host, 2)
    tracker = _Tracker()
    embed_cfg = ai_config.get_embed_config(db_session)
    ver_cfg = ai_config.get_verifier_config(db_session)

    with _fake_http(tracker):
        _run_all(
            *[lambda: _chat_request(tracker, host)] * 3,
            *[lambda: _embedding_request(embed_cfg)] * 3,
            *[lambda: _verifier_request(ver_cfg)] * 3,
        )
    assert tracker.peak == 2


def test_embeddings_and_verifier_on_a_second_host_share_its_limit_not_the_chat_hosts(
    db_session, hosts
):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    rs.set_limit(hosts["chat"], 2)
    rs.set_limit(hosts["other"], 3)
    other, chat = _Tracker(), _Tracker()
    embed_cfg = ai_config.get_embed_config(db_session)
    ver_cfg = ai_config.get_verifier_config(db_session)

    with _fake_http(other):
        _run_all(
            *[lambda: _embedding_request(embed_cfg)] * 3,
            *[lambda: _verifier_request(ver_cfg)] * 3,
            *[lambda: _chat_request(chat, hosts["chat"])] * 4,
        )
    assert other.peak == 3
    assert chat.peak == 2


# --- on `remote`: slot, put back, move -----------------------------------------------


@pytest.fixture
def task_doc(db_session, sample_case) -> Document:
    owner = db_session.query(User).filter_by(email="admin@localhost").one()
    doc = Document(
        title="Beschluss",
        case_id=sample_case.id,
        owner_id=owner.id,
        content="Der Antrag wird zurückgewiesen.",
        ai_summary={"legal_significance": "x"},
        ai_summary_created_at=datetime(2026, 3, 2, tzinfo=UTC),
        meta={"verification_queued_for": "2026-03-02T00:00:00+00:00"},
    )
    db_session.add(doc)
    db_session.commit()
    return doc


def _stages(db, doc: Document) -> None:
    """METADATA completed, EMBEDDINGS waiting to be claimed."""
    for stage, status in (("metadata", "completed"), ("embeddings", "pending")):
        db.execute(
            text(
                "INSERT INTO document_pipeline_stages (document_id, stage, status) "
                "VALUES (:id, :stage, :status)"
            ),
            {"id": doc.id, "stage": stage, "status": status},
        )
    db.commit()
    db.expire(doc, ["stage_rows"])


def _hold_all_slots(host: str, n: int):
    """Take ``n`` slots of ``host`` as a request in another process would."""
    holds = []
    for _ in range(n):
        hold = rs._Hold(host, False)
        assert hold.try_acquire()
        holds.append(hold)
    return holds


def _release(holds) -> None:
    for hold in holds:
        hold.release()


def test_remote_tasks_start_while_every_chat_slot_is_taken(db_session, hosts):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    rs.set_limit(hosts["chat"], 2)
    rs.set_limit(hosts["other"], 2)
    chat_holds = _hold_all_slots(hosts["chat"], 2)
    try:
        from app.tasks.verify import verify_document_task

        task = _on_queue(verify_document_task, REMOTE_QUEUE)
        with (
            patch.object(task, "apply_async") as resend,
            patch("app.services.intelligence.verifier.verify_document") as run,
        ):
            run.return_value = MagicMock(
                called=True, failed=False, unchanged=False, recorded=0
            )
            out = task.run(1)
        assert out["status"] == "done"
        resend.assert_not_called()
    finally:
        verify_document_task.pop_request()
        _release(chat_holds)


def test_many_waiting_verifier_tasks_leave_chat_its_whole_limit(db_session, hosts):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    rs.set_limit(hosts["chat"], 3)
    rs.set_limit(hosts["other"], 1)
    other_hold = _hold_all_slots(hosts["other"], 1)
    from app.tasks.verify import verify_document_task

    task = _on_queue(verify_document_task, REMOTE_QUEUE)
    try:
        with (
            patch.object(task, "apply_async") as resend,
            patch("app.services.intelligence.verifier.verify_document") as run,
        ):
            started = time.monotonic()
            outs = [task.run(i) for i in range(1, 41)]
            elapsed = time.monotonic() - started
        # Put back, not waiting: no request, no process held.
        assert {o["status"] for o in outs} == {"put_back"}
        assert resend.call_count == 40
        run.assert_not_called()
        assert elapsed < 10

        tracker = _Tracker()
        _run_all(*[lambda: _chat_request(tracker, hosts["chat"])] * 5)
        assert tracker.peak == 3
    finally:
        task.pop_request()
        _release(other_hold)


def test_put_back_resends_the_same_task_with_a_delay_on_remote(db_session, hosts):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    rs.set_limit(hosts["other"], 1)
    hold = _hold_all_slots(hosts["other"], 1)
    from app.tasks.verify import verify_case_brief_task

    task = _on_queue(verify_case_brief_task, REMOTE_QUEUE)
    try:
        with patch.object(task, "apply_async") as resend:
            first = time.time()
            assert task.run("CASE-1")["status"] == "put_back"
        kwargs = resend.call_args.kwargs
        assert resend.call_args.kwargs["args"] == ("CASE-1",)
        assert kwargs["queue"] == REMOTE_QUEUE
        assert 0 < kwargs["countdown"] <= 60
        assert first - 5 <= kwargs["kwargs"]["put_back_since"] <= time.time()
    finally:
        task.pop_request()
        _release(hold)


def test_after_five_minutes_of_put_backs_the_task_waits_in_place(db_session, hosts):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    rs.set_limit(hosts["other"], 1)
    hold = _hold_all_slots(hosts["other"], 1)
    from app.tasks.verify import verify_document_task

    task = _on_queue(verify_document_task, REMOTE_QUEUE)
    try:
        with (
            patch.object(task, "apply_async") as resend,
            patch("app.services.intelligence.verifier.verify_document") as run,
        ):
            run.return_value = MagicMock(
                called=True, failed=False, unchanged=False, recorded=0
            )
            since = time.time() - host_routing.PUT_BACK_LIMIT_SECONDS - 1
            out = task.run(1, put_back_since=since)
        assert out["status"] == "done"
        resend.assert_not_called()
        run.assert_called_once()
    finally:
        task.pop_request()
        _release(hold)


def test_overdue_tasks_wait_in_place_only_up_to_the_spare_processes(db_session, hosts):
    """Many tasks past the put-back limit must not occupy every ingest process:
    only INGEST_WORKER_EXTRA_PROCESSES wait in place, the others stay put back."""
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    rs.set_limit(hosts["other"], 1)
    hold = _hold_all_slots(hosts["other"], 1)
    from app.services.ai_config import INGEST_WORKER_EXTRA_PROCESSES
    from app.tasks.verify import verify_document_task

    task = _on_queue(verify_document_task, REMOTE_QUEUE)
    waiting = threading.Barrier(INGEST_WORKER_EXTRA_PROCESSES + 1)
    release = threading.Event()
    statuses: list[str] = []

    def _run_in_thread(i):
        _on_queue(task, REMOTE_QUEUE)  # the request stack is per thread
        try:
            statuses.append(task.run(i, put_back_since=since)["status"])
        finally:
            task.pop_request()

    def _verify(*_a, **_kw):
        waiting.wait(timeout=10)
        release.wait(timeout=10)
        return MagicMock(called=True, failed=False, unchanged=False, recorded=0)

    since = time.time() - host_routing.PUT_BACK_LIMIT_SECONDS - 1
    try:
        with (
            patch.object(task, "apply_async") as resend,
            patch("app.services.intelligence.verifier.verify_document", _verify),
        ):
            threads = [
                threading.Thread(target=_run_in_thread, args=(i,))
                for i in range(INGEST_WORKER_EXTRA_PROCESSES)
            ]
            for t in threads:
                t.start()
            waiting.wait(timeout=10)  # all spare processes are in place
            # One more overdue task: put back again, no wait.
            assert task.run(99, put_back_since=since)["status"] == "put_back"
            kwargs = resend.call_args.kwargs
            assert kwargs["kwargs"] == {"put_back_since": since}
            assert kwargs["queue"] == REMOTE_QUEUE
            release.set()
            for t in threads:
                t.join(timeout=10)
        assert statuses == ["done"] * INGEST_WORKER_EXTRA_PROCESSES
    finally:
        release.set()
        task.pop_request()
        _release(hold)


def test_put_back_delay_grows_with_the_wait_and_is_capped():
    now = time.time()
    first = [host_routing.put_back_delay(None, now) for _ in range(50)]
    assert all(11 <= d <= 19 for d in first)
    assert len(set(first)) > 1  # jittered
    late = [host_routing.put_back_delay(now - 280, now) for _ in range(50)]
    assert all(
        min(late) >= 60 * 0.75 - 1 and d <= host_routing.PUT_BACK_DELAY_MAX_SECONDS
        for d in late
    )


def test_a_full_host_puts_the_bulk_reindex_back_without_a_request(db_session, hosts):
    _setup(db_session, chat=hosts["chat"], embed=hosts["other"])
    rs.set_limit(hosts["other"], 1)
    hold = _hold_all_slots(hosts["other"], 1)
    from app.tasks.generate_embedding import reindex_all_embeddings_task

    task = _on_queue(reindex_all_embeddings_task, REMOTE_QUEUE)
    try:
        with (
            patch.object(task, "apply_async") as resend,
            patch("app.services.embeddings.reindex_all_docs") as run,
        ):
            assert task.run()["status"] == "put_back"
        resend.assert_called_once()
        run.assert_not_called()
    finally:
        task.pop_request()
        _release(hold)


def test_on_ai_a_full_host_makes_the_task_wait_in_place(db_session, hosts):
    host = hosts["chat"]
    _setup(db_session, chat=host, embed=host, verifier_host=host)
    rs.set_limit(host, 1)
    hold = _hold_all_slots(host, 1)
    from app.tasks.verify import verify_document_task

    task = _on_queue(verify_document_task, "ai")
    try:
        with (
            patch.object(task, "apply_async") as resend,
            patch("app.services.intelligence.verifier.verify_document") as run,
        ):
            run.return_value = MagicMock(
                called=True, failed=False, unchanged=False, recorded=0
            )
            out = task.run(1)
        assert out["status"] == "done"
        resend.assert_not_called()
    finally:
        task.pop_request()
        _release(hold)


def test_the_slot_of_a_remote_task_is_taken_once_for_all_its_requests(
    db_session, hosts
):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    rs.set_limit(hosts["other"], 1)
    from app.tasks.verify import verify_document_task

    task = _on_queue(verify_document_task, REMOTE_QUEUE)
    seen: list[int] = []

    def inside(*_a, **_k):
        with rs.request_slot(
            hosts["other"], timeout=2
        ):  # would time out if taken twice
            seen.append(rs.inflight_count(hosts["other"]))
        return MagicMock(called=True, failed=False, unchanged=False, recorded=0)

    try:
        with patch("app.services.intelligence.verifier.verify_document", inside):
            assert task.run(1)["status"] == "done"
    finally:
        task.pop_request()
    assert seen == [1]
    assert rs.inflight_count(hosts["other"]) == 0


def test_a_put_back_task_keeps_its_claim_and_its_marker(db_session, hosts, task_doc):
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    rs.set_limit(hosts["other"], 1)
    _stages(db_session, task_doc)
    assert claim_stage_for_dispatch(task_doc.id, PipelineStage.EMBEDDINGS, db_session)
    hold = _hold_all_slots(hosts["other"], 1)
    from app.tasks.generate_embedding import generate_embedding_task
    from app.tasks.verify import maybe_verify_skipped_document, verify_document_task

    emb = _on_queue(generate_embedding_task, REMOTE_QUEUE)
    ver = _on_queue(verify_document_task, REMOTE_QUEUE)
    try:
        with (
            patch.object(emb, "apply_async") as emb_resend,
            patch.object(ver, "apply_async") as ver_resend,
            patch("app.services.embeddings.generate_embedding") as embed_run,
            patch("app.services.intelligence.verifier.verify_document") as ver_run,
        ):
            assert emb.run(task_doc.id)["status"] == "put_back"
            assert ver.run(task_doc.id)["status"] == "put_back"
        emb_resend.assert_called_once()
        ver_resend.assert_called_once()
        embed_run.assert_not_called()
        ver_run.assert_not_called()

        db_session.expire_all()
        stage = stages_dict(db_session.get(Document, task_doc.id))["embeddings"]
        assert stage["status"] == StageStatus.RUNNING.value  # still claimed
        # Dated by its own field, so the recovery sweep's min-age gate covers
        # the wait; started_at stays for a worker really running the stage, so
        # the queue still shows the document as waiting.
        assert stage.get("put_back_at")
        assert not stage.get("started_at")
        from app.services.worker_queue import _executing_stages, _waiting_stages

        doc = db_session.get(Document, task_doc.id)
        assert "embeddings" not in _executing_stages(doc)
        assert "embeddings" in _waiting_stages(doc)
        from app.services.pipeline_status import recover_orphaned_running_stages

        stats = recover_orphaned_running_stages(db_session)
        assert stats["stages_reset"] == 0
        db_session.expire_all()
        stage = stages_dict(db_session.get(Document, task_doc.id))["embeddings"]
        assert stage["status"] == StageStatus.RUNNING.value
        doc = db_session.get(Document, task_doc.id)
        assert doc.meta["verification_queued_for"] == "2026-03-02T00:00:00+00:00"

        # The marker is what keeps CLAIMS' skipped ending from queuing it again.
        with patch("app.tasks.verify.maybe_verify_document") as queue_again:
            maybe_verify_skipped_document(task_doc.id)
        queue_again.assert_not_called()
    finally:
        emb.pop_request()
        ver.pop_request()
        _release(hold)


def test_a_changed_setup_moves_a_waiting_task_once_without_a_retry(
    db_session, hosts, task_doc
):
    from app.tasks.generate_embedding import generate_embedding_task
    from app.tasks.verify import verify_document_task

    # Sent while embeddings and verifier were elsewhere; now they run on the chat host.
    _setup(
        db_session, chat=hosts["chat"], embed=hosts["chat"], verifier_host=hosts["chat"]
    )
    for task, args in (
        (generate_embedding_task, (task_doc.id,)),
        (verify_document_task, (task_doc.id,)),
    ):
        _on_queue(task, REMOTE_QUEUE)
        try:
            with (
                patch.object(task, "apply_async") as resend,
                patch.object(task, "retry") as retry,
                patch("app.services.embeddings.generate_embedding") as embed_run,
                patch("app.services.intelligence.verifier.verify_document") as ver_run,
            ):
                since = time.time() - 30
                out = task.run(*args, put_back_since=since)
            assert out["status"] == "moved"
            resend.assert_called_once_with(
                args=args, kwargs={"put_back_since": since}, queue="ai"
            )
            retry.assert_not_called()
            embed_run.assert_not_called()
            ver_run.assert_not_called()
        finally:
            task.pop_request()
    db_session.expire_all()
    assert db_session.get(Document, task_doc.id).meta["verification_queued_for"]

    # And the other way round.
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    _on_queue(verify_document_task, "ai")
    try:
        with patch.object(verify_document_task, "apply_async") as resend:
            assert verify_document_task.run(task_doc.id)["status"] == "moved"
        assert resend.call_args.kwargs["queue"] == REMOTE_QUEUE
    finally:
        verify_document_task.pop_request()


def test_a_task_on_the_right_queue_or_run_directly_is_not_moved(db_session, hosts):
    from app.tasks.verify import verify_case_brief_task

    _setup(
        db_session, chat=hosts["chat"], embed=hosts["chat"], verifier_host=hosts["chat"]
    )
    with (
        patch.object(verify_case_brief_task, "apply_async") as resend,
        patch(
            "app.services.intelligence.verifier.brief_already_checked",
            return_value=True,
        ),
    ):
        # Directly called: no delivery info, nothing to check.
        verify_case_brief_task.run("CASE-1")
        _on_queue(verify_case_brief_task, "ai")
        try:
            verify_case_brief_task.run("CASE-1")
        finally:
            verify_case_brief_task.pop_request()
    resend.assert_not_called()


def test_the_verifier_gate_is_checked_again_after_a_put_back_or_a_move(
    db_session, hosts, task_doc
):
    """Switched off meanwhile: the task that now runs makes no request."""
    from app.tasks.verify import verify_document_task

    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    rs.set_limit(hosts["other"], 1)
    # The task was put back once, then the verifier was switched off.
    ai_config.save_verifier_settings(
        db_session,
        VerifierSettings(
            enabled=False,
            instance_id="i_ver",
            model="vm",
            groups=ai_config.VERIFIER_GROUPS,
            all_cases=True,
            case_ids=(),
        ),
    )
    _on_queue(verify_document_task, REMOTE_QUEUE)
    try:
        with (
            patch.object(verifier, "_stream") as stream,
            patch.object(verifier, "_call") as call,
        ):
            out = verify_document_task.run(task_doc.id, put_back_since=time.time() - 20)
    finally:
        verify_document_task.pop_request()
    assert out["status"] == "skipped"
    stream.assert_not_called()
    call.assert_not_called()


def test_the_verifier_gate_is_checked_again_after_a_move(db_session, hosts, task_doc):
    """Started on ai, the verifier moved to another host (resent to remote), then
    was switched off: the resent task makes no request."""
    from app.tasks.verify import verify_document_task

    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["chat"],
        verifier_host=hosts["other"],
    )
    _on_queue(verify_document_task, "ai")
    try:
        with patch.object(verify_document_task, "apply_async") as resend:
            assert verify_document_task.run(task_doc.id)["status"] == "moved"
        assert resend.call_args.kwargs["queue"] == REMOTE_QUEUE
    finally:
        verify_document_task.pop_request()

    ai_config.save_verifier_settings(
        db_session,
        VerifierSettings(
            enabled=False,
            instance_id="i_ver",
            model="vm",
            groups=ai_config.VERIFIER_GROUPS,
            all_cases=True,
            case_ids=(),
        ),
    )
    _on_queue(verify_document_task, REMOTE_QUEUE)
    try:
        with (
            patch.object(verifier, "_stream") as stream,
            patch.object(verifier, "_call") as call,
        ):
            out = verify_document_task.run(
                task_doc.id,
                put_back_since=resend.call_args.kwargs["kwargs"].get("put_back_since"),
            )
    finally:
        verify_document_task.pop_request()
    assert out["status"] == "skipped"
    stream.assert_not_called()
    call.assert_not_called()


def test_a_full_host_makes_no_embedding_request(db_session, hosts, task_doc):
    _setup(db_session, chat=hosts["chat"], embed=hosts["other"])
    rs.set_limit(hosts["other"], 1)
    _stages(db_session, task_doc)
    hold = _hold_all_slots(hosts["other"], 1)
    from app.tasks.generate_embedding import generate_embedding_task

    task = _on_queue(generate_embedding_task, REMOTE_QUEUE)
    try:
        with (
            patch.object(task, "apply_async"),
            patch("app.services.pipeline_status.mark_started") as started,
            patch("httpx.AsyncClient.post") as post,
        ):
            assert task.run(task_doc.id)["status"] == "put_back"
        started.assert_not_called()
        post.assert_not_called()
    finally:
        task.pop_request()
        _release(hold)


# --- search and chat embed interactively ---------------------------------------------


def test_the_query_embedding_is_interactive_and_never_waits(db_session, hosts):
    from app.services import embeddings

    _setup(db_session, chat=hosts["chat"], embed=hosts["other"])
    rs.set_limit(hosts["other"], 1)
    hold = _hold_all_slots(hosts["other"], 1)
    try:
        response = MagicMock()
        response.json.return_value = {"embedding": [0.1] * 768}
        with (
            patch.object(
                embeddings.embed_provider,
                "get_embedding_params",
                new=AsyncMock(
                    return_value={"url": "http://x", "json": {}, "headers": {}}
                ),
            ),
            patch("httpx.Client.post", return_value=response),
        ):
            started = time.monotonic()
            vector = embeddings.embed_query("frage", db_session)
        assert vector is not None
        assert time.monotonic() - started < 5
    finally:
        _release(hold)


def test_the_waiter_cap_is_published_as_the_spare_ingest_processes(db_session):
    from app.services import ai_config
    from app.services.request_slots import REMOTE_WAITERS_HOST

    rs.set_limit(REMOTE_WAITERS_HOST, 99)
    ai_config.publish_host_limits(db_session)
    holds = [rs.task_slot(REMOTE_WAITERS_HOST) for _ in range(3)]
    entered = []
    try:
        for h in holds:
            entered.append(h.__enter__())
        assert entered == [True] * ai_config.INGEST_WORKER_EXTRA_PROCESSES + [False] * (
            3 - ai_config.INGEST_WORKER_EXTRA_PROCESSES
        )
    finally:
        for h, ok in zip(holds, entered, strict=True):
            if ok:
                h.__exit__(None, None, None)


def test_a_reindex_is_admitted_without_holding_a_slot(db_session, hosts):
    """The bulk job checks the host has room but keeps no slot between its
    requests: another task's request gets one while the job runs."""
    _setup(
        db_session,
        chat=hosts["chat"],
        embed=hosts["other"],
        verifier_host=hosts["other"],
    )
    rs.set_limit(hosts["other"], 1)
    from app.tasks.generate_embedding import reindex_all_embeddings_task

    task = _on_queue(reindex_all_embeddings_task, REMOTE_QUEUE)
    seen: list[int] = []

    def _between_documents(self):
        seen.append(rs.inflight_count(hosts["other"]))
        with rs.request_slot(hosts["other"], timeout=1):
            seen.append(rs.inflight_count(hosts["other"]))
        return {"status": "done"}

    try:
        with patch("app.tasks.generate_embedding._reindex_all", _between_documents):
            assert task.run()["status"] == "done"
    finally:
        task.pop_request()
    assert seen == [0, 1]
    assert rs.inflight_count(hosts["other"]) == 0
