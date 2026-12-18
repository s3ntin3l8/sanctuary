"""The verifier's automatic checks as Anthropic message batches.

Anthropic's HTTP endpoints are mocked (``FakeAnthropic``, batch routes
included); the beat task is called the way beat calls it. A test that expects
no egress asserts that not a single request was made.
"""

# ruff: noqa: F811  (the `fake_api` fixture is imported from test_verifier)
from __future__ import annotations

import importlib.util
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from tests.integration.test_verifier import (  # noqa: F401
    MODEL,
    _case,
    _claim,
    _configure,
    _doc,
    _findings,
    _runs,
    fake_api,
)

from app.models.database import (
    AiReviewFinding,
    Document,
    VerifierBatch,
    VerifierBatchCheck,
)
from app.models.enums import ReviewTargetKind
from app.services.intelligence import verifier, verifier_batch
from app.tasks.verify import verify_case_task, verify_document_task
from app.tasks.verify_batch import verify_batch_tick_task

pytestmark = pytest.mark.integration

TIER = {
    "target_kind": "document_field",
    "target_id": None,
    "field": "significance_tier",
    "verdict": "disagree",
    "proposed_value": "significant",
    "rationale": "A rejection with a deadline matters.",
    "cited_excerpt": "Der Antrag wird zurückgewiesen.",
}


def _claim_text(claim_id: int, verdict="disagree", proposed=None):
    return {
        "target_kind": "claim",
        "target_id": claim_id,
        "field": "text",
        "verdict": verdict,
        "proposed_value": proposed,
        "rationale": "The decision says otherwise.",
        "cited_excerpt": None,
    }


def _rows(db) -> list[VerifierBatchCheck]:
    db.expire_all()
    return db.query(VerifierBatchCheck).order_by(VerifierBatchCheck.id).all()


def _tick() -> dict:
    return verify_batch_tick_task()


def _sent(fake) -> list:
    """Requests that carried anything to check (not the provider probe)."""
    return [r for r in fake.requests if r.url.path.startswith("/v1/messages")]


def _pending_for(db, doc) -> VerifierBatchCheck:
    (row,) = [r for r in _rows(db) if r.document_id == doc.id]
    return row


# --- Case verify: one batch, findings, deleted -------------------------------------


def test_case_verify_is_one_batch_recorded_and_deleted(
    db_session, sample_case, fake_api, isolate_data_dir
):
    runs_before = len(_runs(isolate_data_dir))  # the index outlives a test
    _configure(db_session, batch=True)
    sample_case.ai_brief = {"posture": "Defensive.", "next_move": "Wait."}
    db_session.commit()
    doc = _doc(db_session, sample_case.id)
    claim = _claim(db_session, doc)
    fake_api.findings = [
        TIER,
        _claim_text(claim.id),
        {
            "target_kind": "case_brief",
            "target_id": None,
            "field": "next_move",
            "verdict": "disagree",
            "proposed_value": "Reply within two weeks.",
            "rationale": "The court set a deadline.",
            "cited_excerpt": None,
        },
    ]

    assert verify_case_task(sample_case.id)["status"] == "queued"
    # Recording a pending check sends nothing; a second one changes nothing.
    assert _sent(fake_api) == []
    assert verify_case_task(sample_case.id)["status"] == "queued"
    assert sorted(r.document_id is None for r in _rows(db_session)) == [False, True]
    assert all(r.state == "waiting" for r in _rows(db_session))

    assert _tick()["submitted"] == 2
    (create,) = fake_api.batch_calls("POST")
    entries = json.loads(create.content)["requests"]
    assert len(entries) == 2
    for entry in entries:
        # Nothing identifying in the id, a normal Messages body without stream.
        assert re.fullmatch(r"vc-\d+", entry["custom_id"])
        assert "stream" not in entry["params"]
        assert entry["params"]["model"] == MODEL
    assert fake_api.messages() == []
    assert {r.state for r in _rows(db_session)} == {"submitted"}
    # The offered values are stored; neither document text nor prompts are.
    for row in _rows(db_session):
        stored = json.dumps(row.offered)
        assert "Frist zur Stellungnahme" not in stored  # the document text
        assert "Items to check" not in stored  # the prompt
        assert row.model == MODEL and row.endpoint_id == "inst_cloud"

    # Still running: nothing is read, nothing deleted.
    _tick()
    assert fake_api.batch_calls("DELETE") == []
    assert _findings(db_session) == []

    fake_api.ended = True
    _tick()
    kinds = {(f.target_kind, f.field) for f in _findings(db_session)}
    assert kinds == {
        (ReviewTargetKind.DOCUMENT_FIELD, "significance_tier"),
        (ReviewTargetKind.CLAIM, "text"),
        (ReviewTargetKind.CASE_BRIEF, "next_move"),
    }
    assert len(fake_api.batch_calls("DELETE")) == 1
    assert fake_api.batches["msgbatch_1"]["deleted"] is True
    assert _rows(db_session) == []
    db_session.expire_all()
    assert db_session.get(Document, doc.id).meta["verified_request"]

    runs = [
        r for r in _runs(isolate_data_dir)[runs_before:] if r["stage"] == "verifier"
    ]
    assert len(runs) == 2
    assert all(r["batch"] is True and r["external"] is True for r in runs)
    assert all(r["completion_tokens"] == 40 and r["prompt_tokens"] == 100 for r in runs)
    assert {r["stop_reason"] for r in runs} == {"end_turn"}


def test_results_in_any_order_land_on_their_own_documents(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True, groups=("claims",))
    docs = [_doc(db_session, sample_case.id) for _ in range(3)]
    claims = [_claim(db_session, d) for d in docs]
    fake_api.findings = [_claim_text(c.id) for c in claims]
    for d in docs:
        verify_document_task(d.id)
    _tick()
    fake_api.ended = True
    fake_api.reverse_results = True
    _tick()
    found = {(f.document_id, f.target_id) for f in _findings(db_session)}
    assert found == {(d.id, c.id) for d, c in zip(docs, claims, strict=True)}


def test_a_value_that_changed_in_between_is_not_recorded(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True, groups=("claims",))
    doc = _doc(db_session, sample_case.id)
    changed, kept = _claim(db_session, doc), _claim(db_session, doc)
    fake_api.findings = [_claim_text(changed.id), _claim_text(kept.id)]
    verify_document_task(doc.id)
    _tick()
    changed.claim_text = "Edited by the user while the batch ran."
    db_session.commit()
    fake_api.ended = True
    _tick()
    assert {f.target_id for f in _findings(db_session)} == {kept.id}
    assert _rows(db_session) == []


def test_a_document_that_left_the_case_gets_nothing(db_session, sample_case, fake_api):
    _configure(db_session, batch=True, groups=("claims",))
    doc = _doc(db_session, sample_case.id)
    claim = _claim(db_session, doc)
    fake_api.findings = [_claim_text(claim.id)]
    verify_document_task(doc.id)
    _tick()
    other = _case(db_session, "OTHER-002")
    doc.case_id = other.id
    db_session.commit()
    fake_api.ended = True
    _tick()
    assert _findings(db_session) == []
    db_session.expire_all()
    assert "verified_request" not in (db_session.get(Document, doc.id).meta or {})
    assert fake_api.batches["msgbatch_1"]["deleted"] is True


# --- No request without a fresh check ----------------------------------------------


def test_out_of_scope_before_submission_sends_nothing(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True)
    doc = _doc(db_session, sample_case.id)
    verify_document_task(doc.id)
    assert len(_rows(db_session)) == 1
    _configure(db_session, batch=True, case_ids=())  # the case left the scope
    result = _tick()
    assert _sent(fake_api) == []
    assert result["submitted"] == 0
    assert _rows(db_session) == []


def test_a_document_that_left_the_case_is_not_sent(db_session, sample_case):
    _configure(db_session, batch=True)
    doc = _doc(db_session, sample_case.id)
    verify_document_task(doc.id)
    row = _rows(db_session)[0]
    row.state = "submitting"
    cfg = verifier_batch._gate(
        db_session, row.case_id, verifier_batch.DOCUMENT_VERIFIER_GROUPS
    )[0]
    built = verifier_batch._Built(row, cfg, {}, 0)
    stats = verifier_batch._Stats()
    doc.case_id = None  # moved out between building and sending
    db_session.commit()
    assert verifier_batch._still_allowed(db_session, built, stats) is False
    assert stats.removed == 1
    assert _rows(db_session) == []


def test_switching_off_drops_what_waits_and_still_collects_what_was_sent(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True, groups=("claims",))
    sent = _doc(db_session, sample_case.id)
    claim = _claim(db_session, sent)
    fake_api.findings = [_claim_text(claim.id)]
    verify_document_task(sent.id)
    _tick()
    waiting = _doc(db_session, sample_case.id)
    verify_document_task(waiting.id)

    _configure(db_session, batch=False, groups=("claims",))
    fake_api.ended = True
    _tick()
    assert len(fake_api.batch_calls("POST")) == 1  # nothing more was sent
    assert [f.target_id for f in _findings(db_session)] == [claim.id]
    assert fake_api.batches["msgbatch_1"]["deleted"] is True
    assert _rows(db_session) == []


def test_switching_the_verifier_off_does_the_same(db_session, sample_case, fake_api):
    _configure(db_session, batch=True)
    verify_document_task(_doc(db_session, sample_case.id).id)
    _configure(db_session, batch=True, enabled=False)
    _tick()
    assert _sent(fake_api) == []
    assert _rows(db_session) == []


def test_unchanged_document_is_not_sent_again(db_session, sample_case, fake_api):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.findings = [TIER]
    verify_document_task(doc.id)
    _tick()
    fake_api.ended = True
    _tick()
    assert len(fake_api.batch_calls("POST")) == 1

    verify_document_task(doc.id)  # same text, same output
    result = _tick()
    assert len(fake_api.batch_calls("POST")) == 1
    assert result["removed"] == 1 and _rows(db_session) == []


def test_requests_are_split_at_the_request_limit(
    db_session, sample_case, fake_api, monkeypatch
):
    monkeypatch.setattr(verifier_batch, "BATCH_MAX_REQUESTS", 2)
    _configure(db_session, batch=True, groups=("document_fields",))
    for _ in range(3):
        verify_document_task(_doc(db_session, sample_case.id).id)
    _tick()
    sizes = [
        len(json.loads(r.content)["requests"]) for r in fake_api.batch_calls("POST")
    ]
    assert sorted(sizes) == [1, 2]


def test_requests_are_split_at_the_size_limit(
    db_session, sample_case, fake_api, monkeypatch
):
    monkeypatch.setattr(verifier_batch, "BATCH_MAX_BYTES", 1)
    _configure(db_session, batch=True, groups=("document_fields",))
    for _ in range(2):
        verify_document_task(_doc(db_session, sample_case.id).id)
    _tick()
    assert len(fake_api.batch_calls("POST")) == 2


# --- Errored and expired -------------------------------------------------------------


@pytest.mark.parametrize("kind", ["expired", "errored"])
def test_expired_once_goes_back_to_waiting_twice_is_failed(
    db_session, sample_case, fake_api, kind
):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.findings = [TIER]
    fake_api.result_type = kind
    verify_document_task(doc.id)
    _tick()
    fake_api.ended = True
    _tick()  # the first answer: back to waiting, in a new batch right away
    assert len(fake_api.batch_calls("POST")) == 1
    (row,) = _rows(db_session)
    assert row.state == "waiting" and row.attempts == 1
    assert fake_api.batches["msgbatch_1"]["deleted"] is True

    fake_api.ended = False
    _tick()
    assert len(fake_api.batch_calls("POST")) == 2
    fake_api.ended = True
    _tick()
    (row,) = _rows(db_session)
    assert row.state == "failed" and kind in (row.error or "")
    assert _findings(db_session) == []
    assert fake_api.batches["msgbatch_2"]["deleted"] is True
    assert _pending(db_session) == 0

    # A failed check is replaced by the next one of the same target.
    fake_api.result_type = "succeeded"
    fake_api.ended = False
    verify_document_task(doc.id)
    (row,) = _rows(db_session)
    assert row.state == "waiting" and row.attempts == 0


def test_expired_once_then_answered(db_session, sample_case, fake_api):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.findings = [TIER]
    fake_api.result_type = "expired"
    verify_document_task(doc.id)
    _tick()
    fake_api.ended = True
    _tick()
    fake_api.result_type = "succeeded"
    _tick()  # sends again; still ended in the fake, so read in the same run
    assert [f.field for f in _findings(db_session)] == ["significance_tier"]
    assert _rows(db_session) == []


def test_a_cut_off_or_refused_answer_fails_without_a_second_request(
    db_session, sample_case, fake_api, isolate_data_dir
):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.stop_reason = "max_tokens"
    fake_api.raw = json.dumps({"agreed": [1], "findings": []})
    verify_document_task(doc.id)
    _tick()
    fake_api.ended = True
    _tick()
    assert _findings(db_session) == []
    (row,) = _rows(db_session)
    assert row.state == "failed" and row.error == "cut off at the output limit"
    assert len(fake_api.batch_calls("POST")) == 1
    run = [r for r in _runs(isolate_data_dir) if r["stage"] == "verifier"][-1]
    assert run["status"] == "error" and run["batch"] is True
    assert run["error"] == "cut off at the output limit"


def test_a_refusal_is_one_error_row(
    db_session, sample_case, fake_api, isolate_data_dir
):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.stop_reason = "refusal"
    fake_api.stop_details = {"category": "cyber"}
    fake_api.raw = "{}"
    verify_document_task(doc.id)
    _tick()
    fake_api.ended = True
    _tick()
    (row,) = _rows(db_session)
    assert row.state == "failed" and row.error == "refused (cyber)"
    assert [r["refusal_category"] for r in _runs(isolate_data_dir)][-1] == "cyber"


# --- Crash, redelivery, lock ---------------------------------------------------------


def test_a_check_left_without_a_batch_id_is_sent_again_after_15_minutes(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    verify_document_task(doc.id)
    row = _pending_for(db_session, doc)
    row.state = "submitting"  # claimed, the process died around the request
    row.state_changed_at = datetime.now(UTC) - timedelta(minutes=5)
    db_session.commit()
    _tick()
    assert _sent(fake_api) == []  # not yet

    row = _pending_for(db_session, doc)
    row.state_changed_at = datetime.now(UTC) - timedelta(minutes=16)
    db_session.commit()
    _tick()
    assert len(fake_api.batch_calls("POST")) == 1
    assert _pending_for(db_session, doc).state == "submitted"


def test_two_runs_never_send_a_check_twice(db_session, sample_case, fake_api):
    _configure(db_session, batch=True, groups=("document_fields",))
    verify_document_task(_doc(db_session, sample_case.id).id)
    _tick()
    _tick()
    assert len(fake_api.batch_calls("POST")) == 1


def test_a_run_while_another_holds_the_lock_does_nothing(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True, groups=("document_fields",))
    verify_document_task(_doc(db_session, sample_case.id).id)
    client = MagicMock()
    client.set.return_value = False
    with patch("app.tasks.verify_batch.redis.Redis.from_url", return_value=client):
        assert _tick() == {"status": "locked"}
    assert _sent(fake_api) == []


def test_a_batch_that_is_down_for_now_is_tried_again(db_session, sample_case, fake_api):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    verify_document_task(doc.id)
    fake_api.create_status = 503
    _tick()
    assert _pending_for(db_session, doc).state == "waiting"
    fake_api.create_status = 200
    _tick()
    assert _pending_for(db_session, doc).state == "submitted"


# --- Delete ---------------------------------------------------------------------------


def test_a_delete_that_fails_is_tried_again_and_nothing_is_recorded_twice(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.findings = [TIER]
    verify_document_task(doc.id)
    _tick()
    fake_api.ended = True
    fake_api.delete_status = 500
    _tick()
    assert len(_findings(db_session)) == 1
    (row,) = _rows(db_session)
    assert row.state == "collected" and row.batch_id == "msgbatch_1"
    assert _pending(db_session) == 0
    assert fake_api.batches["msgbatch_1"]["deleted"] is False

    results_before = [r for r in fake_api.requests if r.url.path.endswith("/results")]
    fake_api.delete_status = 200
    _tick()
    assert fake_api.batches["msgbatch_1"]["deleted"] is True
    assert _rows(db_session) == []
    assert len(_findings(db_session)) == 1
    assert len(
        [r for r in fake_api.requests if r.url.path.endswith("/results")]
    ) == len(results_before)


def test_a_batch_outlives_its_deleted_document_and_is_still_deleted(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    verify_document_task(doc.id)
    _tick()
    assert fake_api.batches["msgbatch_1"]["deleted"] is False
    # The check row goes with the document; the batch id must not get lost.
    db_session.delete(db_session.get(Document, doc.id))
    db_session.commit()
    assert _rows(db_session) == []
    fake_api.ended = True
    _tick()
    assert fake_api.batches["msgbatch_1"]["deleted"] is True
    assert db_session.query(VerifierBatch).count() == 0


def test_a_batch_survives_a_wiped_check_table(db_session, sample_case, fake_api):
    _configure(db_session, batch=True, groups=("document_fields",))
    verify_document_task(_doc(db_session, sample_case.id).id)
    _tick()
    db_session.query(VerifierBatchCheck).delete()  # what Clear all data does
    db_session.commit()
    fake_api.ended = True
    _tick()
    assert fake_api.batches["msgbatch_1"]["deleted"] is True


def test_a_delete_the_key_is_refused_for_is_tried_again(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.findings = [TIER]
    verify_document_task(doc.id)
    _tick()
    fake_api.ended = True
    fake_api.delete_status = 401
    _tick()
    assert db_session.query(VerifierBatch).count() == 1
    (row,) = _rows(db_session)
    assert row.state == "collected" and row.batch_id == "msgbatch_1"
    fake_api.delete_status = 200
    _tick()
    assert fake_api.batches["msgbatch_1"]["deleted"] is True
    assert _rows(db_session) == []


def test_a_failed_check_still_gets_its_batch_deleted(db_session, sample_case, fake_api):
    _configure(db_session, batch=True, groups=("document_fields",))
    verify_document_task(_doc(db_session, sample_case.id).id)
    _tick()
    fake_api.get_status = 401
    _tick()
    (row,) = _rows(db_session)
    assert row.state == "failed"
    fake_api.get_status = 200
    _tick()
    assert fake_api.batches["msgbatch_1"]["deleted"] is True
    (row,) = _rows(db_session)
    assert row.state == "failed" and row.batch_id is None


def test_the_gate_is_asked_again_right_before_the_request(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True, groups=("document_fields",))
    verify_document_task(_doc(db_session, sample_case.id).id)
    real = verifier_batch._send

    def switched_off_meanwhile(db, built, stats):
        _configure(db_session, batch=False, groups=("document_fields",))
        return real(db, built, stats)

    with patch.object(verifier_batch, "_send", switched_off_meanwhile):
        _tick()
    assert fake_api.batch_calls("POST") == []
    assert _rows(db_session) == []


def test_the_run_lock_is_renewed_while_a_run_works():
    from app.tasks import verify_batch

    client = MagicMock()
    script = client.register_script.return_value
    stop = verify_batch.threading.Event()
    with patch.object(verify_batch, "LOCK_RENEW_SECONDS", 0.01):
        thread = verify_batch.threading.Thread(
            target=verify_batch._keep_alive, args=(client, "tok", stop)
        )
        thread.start()
        deadline = datetime.now(UTC) + timedelta(seconds=5)
        while script.call_count < 2 and datetime.now(UTC) < deadline:
            stop.wait(0.01)
        stop.set()
        thread.join(timeout=5)
    assert script.call_count >= 2
    assert script.call_args.kwargs["args"][0] == "tok"
    assert verify_batch.LOCK_TTL_SECONDS > verify_batch.LOCK_RENEW_SECONDS * 2


# --- Endpoint trouble -------------------------------------------------------------------


def test_a_key_the_endpoint_refuses_fails_the_open_checks(
    db_session, sample_case, fake_api, caplog
):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    verify_document_task(doc.id)
    _tick()
    fake_api.get_status = 401
    with caplog.at_level("WARNING"):
        _tick()
    (row,) = _rows(db_session)
    assert row.state == "failed" and row.error == "the endpoint refused the key"
    assert "refused the key" in caplog.text


def test_a_removed_endpoint_fails_the_open_checks(db_session, sample_case, fake_api):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    verify_document_task(doc.id)
    _tick()
    with patch.object(verifier_batch, "get_instance", return_value=None):
        _tick()
    (row,) = _rows(db_session)
    assert row.state == "failed" and row.error == "the endpoint was removed"


def test_one_failing_batch_does_not_stop_the_others(db_session, sample_case, fake_api):
    _configure(db_session, batch=True, groups=("document_fields",))
    first, second = (_doc(db_session, sample_case.id) for _ in range(2))
    verify_document_task(first.id)
    _tick()
    verify_document_task(second.id)
    _tick()
    fake_api.findings = [TIER]
    fake_api.ended = True
    real = verifier_batch._record_all
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    with patch.object(verifier_batch, "_record_all", flaky):
        _tick()
    states = sorted(r.state for r in _rows(db_session)) if _rows(db_session) else []
    assert states in ([], ["failed"])  # one failed row stays, the other is done
    assert len(_findings(db_session)) == 1


# --- Direct paths ----------------------------------------------------------------------


def test_a_person_asking_about_one_document_still_sends_at_once(
    db_session, sample_case, fake_api
):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.findings = [TIER]
    assert verify_document_task(doc.id, True)["status"] == "done"
    assert len(fake_api.messages()) == 1
    assert fake_api.batch_calls("POST") == []
    assert _rows(db_session) == []
    assert len(_findings(db_session)) == 1


def test_batch_setting_off_sends_at_once_as_before(db_session, sample_case, fake_api):
    _configure(db_session, batch=False, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.findings = [TIER]
    assert verify_document_task(doc.id)["status"] == "done"
    assert len(fake_api.messages()) == 1
    assert _rows(db_session) == []


def test_an_openai_compatible_endpoint_sends_at_once_even_with_the_setting_on(
    db_session, sample_case, fake_api
):
    from app.services.ai_provider import AIProvider, ProviderType

    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    verifier_batch._provider_types.clear()

    async def openai(_self):
        return ProviderType.OPENAI

    with patch.object(AIProvider, "get_type", openai):
        verify_document_task(doc.id)
    assert fake_api.batch_calls("POST") == []
    assert _rows(db_session) == []
    assert [r for r in fake_api.requests if r.url.path.endswith("/completions")]
    verifier_batch._provider_types.clear()


def test_the_verify_endpoint_still_dispatches_a_forced_task(db_session, sample_case):
    from fastapi.testclient import TestClient

    from app.main import app

    _configure(db_session, batch=True)
    doc = _doc(db_session, sample_case.id)
    with patch("app.tasks.dispatch.dispatch_task") as dispatch:
        response = TestClient(app).post(f"/api/v1/documents/{doc.id}/verify")
    assert response.status_code == 202
    assert dispatch.call_args.kwargs.get("force") is True


# --- Settings API -------------------------------------------------------------------------


def test_settings_carry_the_batch_switch(db_session, sample_case, fake_api):
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    _configure(db_session, enabled=False)
    view = client.get("/api/v1/settings/ai/verifier").json()
    assert view["batch"] is False and view["batch_pending"] == 0
    assert view["batch_supported"] is True

    body = {
        "enabled": True,
        "instance_id": "inst_cloud",
        "model": MODEL,
        "groups": ["document_fields"],
        "case_ids": ["TEST-001"],
    }
    assert (
        client.put("/api/v1/settings/ai/verifier", json=body).json()["batch"] is False
    )
    on = client.put("/api/v1/settings/ai/verifier", json={**body, "batch": True}).json()
    assert on["batch"] is True
    # A PUT that says nothing about it keeps it.
    assert client.put("/api/v1/settings/ai/verifier", json=body).json()["batch"] is True
    off = client.put("/api/v1/settings/ai/verifier", json={**body, "batch": False})
    assert off.json()["batch"] is False

    client.put("/api/v1/settings/ai/verifier", json={**body, "batch": True})
    verify_document_task(_doc(db_session, sample_case.id).id)
    assert client.get("/api/v1/settings/ai/verifier").json()["batch_pending"] == 1


def test_batch_is_not_supported_on_another_provider(db_session, sample_case):
    from app.services.ai_provider import AIProvider, ProviderType

    _configure(db_session)
    verifier_batch._provider_types.clear()

    async def openai(_self):
        return ProviderType.OPENAI

    with patch.object(AIProvider, "get_type", openai):
        assert verifier_batch.batch_supported(db_session) is False
    verifier_batch._provider_types.clear()


def _pending(db) -> int:
    return verifier_batch.pending_count(db)


def test_findings_are_never_auto_confirmed(db_session, sample_case, fake_api):
    _configure(db_session, batch=True, groups=("document_fields",))
    doc = _doc(db_session, sample_case.id)
    fake_api.findings = [TIER]
    verify_document_task(doc.id)
    _tick()
    fake_api.ended = True
    _tick()
    (finding,) = db_session.query(AiReviewFinding).all()
    assert (
        finding.status.value == "pending" and finding.reviewer_kind.value == "verifier"
    )
    assert verifier.NO_OBJECTION  # the direct path's constant is still in use


# --- Migration ---------------------------------------------------------------------------


def test_migration_runs_up_and_down(db_session):
    path = (
        Path(__file__).parents[2]
        / "alembic/versions/c7d3e9a1b5f4_verifier_batch_checks.py"
    )
    spec = importlib.util.spec_from_file_location("verifier_batch_migration", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    connection = db_session.connection()
    connection.execute(sa.text("DROP TABLE verifier_batch_checks"))
    connection.execute(sa.text("DROP TABLE verifier_batches"))
    ops = Operations(MigrationContext.configure(connection))
    with Operations.context(ops.migration_context):
        migration.upgrade()
        inspector = sa.inspect(connection)
        columns = {c["name"] for c in inspector.get_columns("verifier_batch_checks")}
        assert {"case_id", "document_id", "state", "batch_id", "offered"} <= columns
        assert "uq_verifier_batch_checks_open_target" in {
            i["name"] for i in inspector.get_indexes("verifier_batch_checks")
        }
        assert inspector.get_foreign_keys("verifier_batches") == []
        fks = inspector.get_foreign_keys("verifier_batch_checks")
        assert {f["referred_table"] for f in fks} == {"cases", "documents"}
        migration.downgrade()
        tables = sa.inspect(connection).get_table_names()
        assert "verifier_batch_checks" not in tables
        assert "verifier_batches" not in tables
        migration.upgrade()  # leaves the table as the other tests expect it
    db_session.rollback()
