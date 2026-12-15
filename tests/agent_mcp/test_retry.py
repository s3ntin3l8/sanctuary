"""MCP retry_processing: one stage, one document or a whole bundle."""

from datetime import datetime
from unittest.mock import patch

import pytest

from app.models.database import (
    AuditLog,
    Document,
    DocumentPipelineStage,
    IngestBatch,
)
from app.models.enums import (
    ApiTokenAccess,
    AuditEventType,
    IngestBatchSourceType,
    PipelineStage,
    StageStatus,
)

RW = ApiTokenAccess.READ_WRITE


@pytest.fixture
def dispatch():
    with (
        patch("app.services.stage_retry.dispatch_pipeline_retry") as one,
        patch("app.services.triage_retry.dispatch_pipeline_retry") as many,
    ):
        yield one, many


def _stages(db, doc, **statuses):
    for stage in PipelineStage:
        db.add(
            DocumentPipelineStage(
                document_id=doc.id,
                stage=stage,
                status=statuses.get(stage.value, StageStatus.COMPLETED),
            )
        )
    db.commit()


def _status(db, doc, stage):
    db.expire_all()
    row = (
        db.query(DocumentPipelineStage)
        .filter_by(document_id=doc.id, stage=PipelineStage(stage))
        .one()
    )
    return row.status


@pytest.fixture
def make_doc(db_session):
    def _make(owner, case_id="_TRIAGE", batch=None, **stages):
        doc = Document(
            title="Letter",
            owner_id=owner.id,
            case_id=case_id,
            ingest_batch_id=batch.id if batch else None,
        )
        db_session.add(doc)
        db_session.commit()
        _stages(db_session, doc, **stages)
        return doc

    return _make


@pytest.fixture
def make_batch(db_session):
    def _make(owner):
        batch = IngestBatch(
            owner_id=owner.id,
            case_id="_TRIAGE",
            source_type=IngestBatchSourceType.MANUAL,
        )
        db_session.add(batch)
        db_session.commit()
        return batch

    return _make


def test_single_stage_is_dispatched(
    mcp_session, make_token, alice, make_doc, db_session, dispatch
):
    doc = make_doc(alice, enrich=StageStatus.FAILED)
    s = mcp_session(make_token(alice, access=RW))
    error, out = s.call("retry_processing", document_id=doc.id, stage="enrich")
    assert not error, out
    assert out["document_ids"] == [doc.id] and out["stages"] == ["enrich"]
    assert "get_document" in out["hint"]
    assert dispatch[0].call_args.args[2] == PipelineStage.ENRICH
    assert _status(db_session, doc, "enrich") == StageStatus.PENDING
    audit = (
        db_session.query(AuditLog).filter_by(event_type=AuditEventType.MCP_WRITE).one()
    )
    assert audit.payload["tool"] == "retry_processing"
    assert audit.payload["api_token_id"] is not None
    assert audit.payload["document_ids"] == [doc.id]
    assert audit.payload["stage"] == "enrich"
    assert audit.actor_label == "mcp:agent"


def test_whole_document_restarts_from_extract(
    mcp_session, make_token, alice, make_doc, db_session, dispatch
):
    doc = make_doc(alice)
    s = mcp_session(make_token(alice, access=RW))
    error, out = s.call("retry_processing", document_id=doc.id)
    assert not error, out
    assert out["document_ids"] == [doc.id] and "extract" in out["stages"]
    assert dispatch[0].call_args.args[2] == PipelineStage.EXTRACT
    assert _status(db_session, doc, "enrich") == StageStatus.PENDING


def test_bundle_retries_every_document(
    mcp_session, make_token, alice, make_doc, make_batch, db_session, dispatch
):
    batch = make_batch(alice)
    docs = [make_doc(alice, batch=batch), make_doc(alice, batch=batch)]
    s = mcp_session(make_token(alice, access=RW))
    error, out = s.call("retry_processing", batch_id=batch.id)
    assert not error, out
    assert sorted(out["document_ids"]) == sorted(d.id for d in docs)
    assert dispatch[1].call_count == 2
    assert all(_status(db_session, d, "extract") == StageStatus.PENDING for d in docs)
    audit = (
        db_session.query(AuditLog).filter_by(event_type=AuditEventType.MCP_WRITE).one()
    )
    assert audit.target_type == "batch" and audit.payload["stage"] is None


def test_read_only_token_is_refused(mcp_session, make_token, alice, make_doc, dispatch):
    doc = make_doc(alice)
    error, msg = mcp_session(make_token(alice)).call(
        "retry_processing", document_id=doc.id
    )
    assert error and "read-only" in msg
    dispatch[0].assert_not_called()


def test_foreign_document_and_bundle_are_not_found(
    mcp_session, make_token, alice, bob, make_doc, make_batch, db_session, dispatch
):
    batch = make_batch(bob)
    foreign = make_doc(bob, batch=batch)
    s = mcp_session(make_token(alice, access=RW))
    error, msg = s.call("retry_processing", document_id=foreign.id)
    assert error and "outside this token's scope" in msg
    error, msg = s.call("retry_processing", batch_id=batch.id)
    assert error and "outside this token's scope" in msg
    assert _status(db_session, foreign, "extract") == StageStatus.COMPLETED


def test_bundle_partly_outside_the_tokens_cases_is_refused_whole(
    mcp_session,
    make_token,
    make_case,
    alice,
    make_doc,
    make_batch,
    db_session,
    dispatch,
):
    make_case("A-1", alice.id)
    make_case("A-2", alice.id)
    batch = make_batch(alice)
    inside = make_doc(alice, case_id="A-1", batch=batch)
    outside = make_doc(alice, case_id="A-2", batch=batch)
    s = mcp_session(make_token(alice, access=RW, all_cases=False, case_ids=["A-1"]))
    error, msg = s.call("retry_processing", batch_id=batch.id)
    assert error and "outside this token's scope" in msg
    # Batch analysis of one document resets its siblings too: same refusal.
    error, msg = s.call(
        "retry_processing", document_id=inside.id, stage="batch_analysis"
    )
    assert error and "outside this token's scope" in msg
    dispatch[0].assert_not_called()
    dispatch[1].assert_not_called()
    for d in (inside, outside):
        assert _status(db_session, d, "extract") == StageStatus.COMPLETED


def test_running_stage_is_refused_without_a_reset(
    mcp_session, make_token, alice, make_doc, make_batch, db_session, dispatch
):
    batch = make_batch(alice)
    doc = make_doc(alice, batch=batch, metadata=StageStatus.RUNNING)
    s = mcp_session(make_token(alice, access=RW))
    for args in (
        {"document_id": doc.id},
        {"document_id": doc.id, "stage": "metadata"},
        {"batch_id": batch.id},
    ):
        error, msg = s.call("retry_processing", **args)
        assert error and ("running" in msg or "actively" in msg), msg
    dispatch[0].assert_not_called()
    dispatch[1].assert_not_called()
    assert _status(db_session, doc, "extract") == StageStatus.COMPLETED
    assert _status(db_session, doc, "metadata") == StageStatus.RUNNING
    assert (
        not db_session.query(AuditLog)
        .filter_by(event_type=AuditEventType.MCP_WRITE)
        .count()
    )


def test_held_document_stays_held_in_every_mode(
    mcp_session, make_token, alice, make_doc, make_batch, db_session, dispatch
):
    batch = make_batch(alice)
    held = make_doc(alice, batch=batch)
    other = make_doc(alice, batch=batch)
    held.held_for_split_at = datetime(2026, 1, 1)
    db_session.commit()
    s = mcp_session(make_token(alice, access=RW))
    for args in (
        {"document_id": held.id},
        {"document_id": held.id, "stage": "enrich"},
        {"document_id": other.id, "stage": "batch_analysis"},
        {"batch_id": batch.id},
    ):
        error, msg = s.call("retry_processing", **args)
        assert error and "split" in msg, msg
    dispatch[0].assert_not_called()
    dispatch[1].assert_not_called()
    db_session.expire_all()
    assert db_session.get(Document, held.id).held_for_split_at is not None
    assert _status(db_session, other, "extract") == StageStatus.COMPLETED


def test_argument_combinations_are_validated(
    mcp_session, make_token, alice, make_doc, make_batch, dispatch
):
    batch = make_batch(alice)
    doc = make_doc(alice, batch=batch)
    s = mcp_session(make_token(alice, access=RW))
    error, msg = s.call("retry_processing")
    assert error and "exactly one" in msg
    error, msg = s.call("retry_processing", document_id=doc.id, batch_id=batch.id)
    assert error and "exactly one" in msg
    error, msg = s.call("retry_processing", batch_id=batch.id, stage="enrich")
    assert error and "stage" in msg
    dispatch[0].assert_not_called()


def test_batch_id_is_returned_by_the_read_tools(
    mcp_session, make_token, alice, make_doc, make_batch
):
    batch = make_batch(alice)
    in_bundle = make_doc(alice, batch=batch)
    s = mcp_session(make_token(alice))
    error, out = s.call("get_document", document_id=in_bundle.id)
    assert not error and out["batch_id"] == batch.id
    loose = make_doc(alice)
    error, out = s.call("get_document", document_id=loose.id)
    assert not error and out["batch_id"] is None
    error, out = s.call("list_triage_inbox")
    assert not error
    bundles = out["result"] if isinstance(out, dict) and "result" in out else out
    assert batch.id in {b["batch_id"] for b in bundles}
    assert all("batch_id" in b for b in bundles)
