"""Tests for the processing queue view (/api/v1/worker-queue) and its helpers."""

from datetime import UTC, datetime

import pytest

from app.models.database import Document, DocumentPipelineStage, IngestBatch
from app.models.enums import (
    DocumentStatus,
    IngestBatchSourceType,
    IngestBatchStatus,
    OriginatorType,
    PipelineStage,
    PipelineState,
    StageStatus,
)
from app.services.pipeline_status import (
    RELATIONSHIPS_HOLD_REASON,
    claim_stage_for_dispatch,
    initialize,
    mark_started,
    reset_stage,
)

_STARTED = datetime(2026, 1, 1, 12, 0, 0)


@pytest.mark.unit
def test_worker_queue_is_empty_when_quiet(app_client):
    """The queue view serves normally with nothing in flight."""
    response = app_client.get("/api/v1/worker-queue")
    assert response.status_code == 200
    body = response.json()
    assert body["counts"] == {
        "executing": 0,
        "queued": 0,
        "blocked": 0,
        "failed": 0,
    }
    assert body["executing"] == body["queued"] == body["failed"] == []
    assert body["blocked"] == []


@pytest.mark.unit
def test_counts_reflect_queue_items_not_redis(app_client, db_session, sample_case):
    """The counts must come from queue items (stage rows), not Redis
    sentinels or raw pipeline_state document counts.

    Regression chain: the rail badge once called count_inflight() (Redis),
    then counted Documents by pipeline_state (one per doc, even when a doc
    had multiple concurrent stages). Now the counts are derived from the
    same items the view lists."""
    from app.models.enums import OriginatorType

    doc = Document(
        title="Test doc",
        content="x",
        case_id=sample_case.id,
        originator_type=OriginatorType.COURT,
        pipeline_state=PipelineState.RUNNING,
    )
    db_session.add(doc)
    db_session.flush()
    db_session.add(
        DocumentPipelineStage(
            document_id=doc.id,
            stage=PipelineStage.ENRICH.value,
            status=StageStatus.RUNNING.value,
            started_at=_STARTED,
        )
    )
    db_session.commit()

    response = app_client.get("/api/v1/worker-queue")
    assert response.status_code == 200
    assert response.json()["counts"]["executing"] == 1
    assert response.json()["counts"]["queued"] == 0


@pytest.mark.unit
def test_counts_match_items(app_client, db_session, sample_case):
    """The header counts must equal the listed items at the same DB snapshot.

    Realistic fixture: production docs always have stage rows (initialize()
    is called at ingest time). The panel's queue items come from those stage
    rows — a doc without stage rows produces no items and would render as
    idle, even though pipeline_state says otherwise. Tests must mirror that
    invariant or they're testing a state that can't exist."""
    from app.models.enums import OriginatorType

    # Doc 1: pipeline_state=RUNNING with a stage in RUNNING → one executing item.
    doc_running = Document(
        title="Doc RUNNING",
        content="x",
        case_id=sample_case.id,
        originator_type=OriginatorType.COURT,
        pipeline_state=PipelineState.RUNNING,
    )
    db_session.add(doc_running)
    db_session.flush()
    db_session.add(
        DocumentPipelineStage(
            document_id=doc_running.id,
            stage=PipelineStage.ENRICH.value,
            status=StageStatus.RUNNING.value,
            started_at=_STARTED,
        )
    )

    # Doc 2: pipeline_state=PENDING with a pending stage → one queued item.
    doc_pending = Document(
        title="Doc PENDING",
        content="x",
        case_id=sample_case.id,
        originator_type=OriginatorType.COURT,
        pipeline_state=PipelineState.PENDING,
    )
    db_session.add(doc_pending)
    db_session.flush()
    db_session.add(
        DocumentPipelineStage(
            document_id=doc_pending.id,
            stage=PipelineStage.EXTRACT.value,
            status=StageStatus.PENDING.value,
        )
    )
    db_session.commit()

    body = app_client.get("/api/v1/worker-queue").json()
    assert (body["counts"]["executing"], body["counts"]["queued"]) == (1, 1)
    assert [i["label"] for i in body["executing"]] == ["Doc RUNNING"]
    assert [i["label"] for i in body["queued"]] == ["Doc PENDING"]


@pytest.mark.unit
def test_panel_separates_executing_from_queued(db_session, sample_case):
    """The new executing/queued split: a stage in RUNNING shows as executing,
    a stage in PENDING shows as queued. Counts match items, not pipeline_state.

    This is the fix for the screenshot bug: '8 running' was counting
    pipeline_state=PARTIAL docs whose stages were all queued — only one
    doc's stage was actually executing on a worker."""
    from app.services.worker_queue import _build_queue_items

    # One doc with a RUNNING stage — should be executing.
    doc_executing = Document(
        title="Executing doc",
        content="x",
        case_id=sample_case.id,
        originator_type=OriginatorType.COURT,
        pipeline_state=PipelineState.PARTIAL,
    )
    db_session.add(doc_executing)
    db_session.flush()
    db_session.add(
        DocumentPipelineStage(
            document_id=doc_executing.id,
            stage=PipelineStage.METADATA.value,
            status=StageStatus.RUNNING.value,
            started_at=_STARTED,
        )
    )

    # Several docs with all stages PENDING — should be queued.
    queued_docs = []
    for i in range(3):
        d = Document(
            title=f"Queued doc {i}",
            content="x",
            case_id=sample_case.id,
            originator_type=OriginatorType.COURT,
            pipeline_state=PipelineState.PARTIAL,
        )
        db_session.add(d)
        db_session.flush()
        db_session.add(
            DocumentPipelineStage(
                document_id=d.id,
                stage=PipelineStage.EXTRACT.value,
                status=StageStatus.PENDING.value,
            )
        )
        queued_docs.append(d)
    db_session.commit()
    db_session.refresh(doc_executing)
    for d in queued_docs:
        db_session.refresh(d)

    items = _build_queue_items([doc_executing] + queued_docs, [])
    n_executing = sum(1 for it in items if it.get("executing"))
    n_queued = sum(1 for it in items if not it.get("executing"))
    assert n_executing == 1, f"expected 1 executing item, got {n_executing}"
    assert n_queued == 3, f"expected 3 queued items, got {n_queued}"


@pytest.mark.unit
def test_panel_retrying_classified_as_queued(db_session, sample_case):
    """A stage in RETRYING (waiting for the retry countdown) is NOT a worker
    actively processing — it's queued. Goes in the queued section."""
    from app.services.worker_queue import _build_queue_items

    doc = Document(
        title="Retrying doc",
        content="x",
        case_id=sample_case.id,
        originator_type=OriginatorType.COURT,
        pipeline_state=PipelineState.PARTIAL,
    )
    db_session.add(doc)
    db_session.flush()
    db_session.add(
        DocumentPipelineStage(
            document_id=doc.id,
            stage=PipelineStage.ENRICH.value,
            status=StageStatus.RETRYING.value,
        )
    )
    db_session.commit()
    db_session.refresh(doc)

    items = _build_queue_items([doc], [])
    assert len(items) == 1
    assert items[0]["executing"] is False


@pytest.mark.unit
def test_build_queue_items_groups_batch_analysis_docs(db_session, sample_case):
    """Docs sharing BATCH_ANALYSIS + same batch_id collapse into one batch item."""
    from app.services.worker_queue import _build_queue_items

    batch = IngestBatch(
        source_type=IngestBatchSourceType.EMAIL,
        received_at=datetime.now(UTC),
        case_id=sample_case.id,
        status=IngestBatchStatus.OPEN,
        subject="Test Email Subject",
    )
    db_session.add(batch)
    db_session.flush()

    docs = []
    for i in range(3):
        doc = Document(
            title=f"Doc {i}",
            content="content",
            case_id=sample_case.id,
            originator_type=OriginatorType.COURT,
            ingest_batch_id=batch.id,
            pipeline_state=PipelineState.RUNNING,
        )
        db_session.add(doc)
        db_session.flush()
        db_session.add(
            DocumentPipelineStage(
                document_id=doc.id,
                stage=PipelineStage.BATCH_ANALYSIS.value,
                status=StageStatus.RUNNING.value,
                started_at=_STARTED,
            )
        )
        docs.append(doc)
    db_session.commit()

    for doc in docs:
        db_session.refresh(doc)

    items = _build_queue_items(docs, [])

    assert len(items) == 1
    item = items[0]
    assert item["type"] == "batch"
    assert len(item["docs"]) == 3
    assert item["stage"] == PipelineStage.BATCH_ANALYSIS


@pytest.mark.unit
def test_build_queue_items_non_batch_stage_stays_flat(db_session, sample_case):
    """Docs in a per-doc stage (enrich) remain individual items even if same batch."""
    from app.services.worker_queue import _build_queue_items

    batch = IngestBatch(
        source_type=IngestBatchSourceType.EMAIL,
        received_at=datetime.now(UTC),
        case_id=sample_case.id,
        status=IngestBatchStatus.OPEN,
    )
    db_session.add(batch)
    db_session.flush()

    docs = []
    for i in range(2):
        doc = Document(
            title=f"Doc {i}",
            content="content",
            case_id=sample_case.id,
            originator_type=OriginatorType.COURT,
            ingest_batch_id=batch.id,
            pipeline_state=PipelineState.RUNNING,
        )
        db_session.add(doc)
        db_session.flush()
        db_session.add(
            DocumentPipelineStage(
                document_id=doc.id,
                stage=PipelineStage.ENRICH.value,
                status=StageStatus.RUNNING.value,
                started_at=_STARTED,
            )
        )
        docs.append(doc)
    db_session.commit()

    for doc in docs:
        db_session.refresh(doc)

    items = _build_queue_items(docs, [])

    assert len(items) == 2
    assert all(item["type"] == "doc" for item in items)


@pytest.mark.unit
def test_doc_items_carry_batch_and_doc_ids(app_client, db_session, sample_case):
    """Flat doc items expose both ids so the queue modal can badge them
    (B#<batch_id> / D#<doc_id>)."""
    from app.models.enums import OriginatorType

    batch = IngestBatch(
        source_type=IngestBatchSourceType.EMAIL,
        received_at=datetime.now(UTC),
        case_id=sample_case.id,
        status=IngestBatchStatus.OPEN,
        subject="Badge Test Email",
    )
    db_session.add(batch)
    db_session.flush()

    doc = Document(
        title="Badge Test Doc",
        content="x",
        case_id=sample_case.id,
        originator_type=OriginatorType.COURT,
        ingest_batch_id=batch.id,
        pipeline_state=PipelineState.RUNNING,
    )
    db_session.add(doc)
    db_session.flush()
    db_session.add(
        DocumentPipelineStage(
            document_id=doc.id,
            stage=PipelineStage.ENRICH.value,
            status=StageStatus.RUNNING.value,
            started_at=_STARTED,
        )
    )
    db_session.commit()
    db_session.refresh(doc)

    response = app_client.get("/api/v1/worker-queue")
    assert response.status_code == 200
    (item,) = response.json()["executing"]
    assert item["kind"] == "doc"
    assert item["doc_id"] == doc.id
    assert item["batch_id"] == batch.id
    assert item["label"] == "Badge Test Doc"


def _scan_batch(db_session, slicing: dict) -> IngestBatch:
    from app.models.database import User

    owner = db_session.query(User).filter_by(email="admin@localhost").one()
    batch = IngestBatch(
        owner_id=owner.id,
        source_type=IngestBatchSourceType.SCAN,
        subject="stack.pdf",
        status=IngestBatchStatus.AWAITING_SLICING,
        meta={"slicing": slicing},
    )
    db_session.add(batch)
    db_session.commit()
    return batch


@pytest.mark.unit
def test_scans_awaiting_slicing_appear_in_the_queue(app_client, db_session):
    """A scan being prepared is active; one ready for the user's cuts is blocked."""
    preparing = _scan_batch(
        db_session,
        {"status": "preparing", "progress": {"done": 23, "total": 69, "phase": "ocr"}},
    )
    ready = _scan_batch(db_session, {"status": "ready"})

    body = app_client.get("/api/v1/worker-queue").json()

    counts = body["counts"]
    assert (counts["executing"], counts["queued"], counts["blocked"]) == (1, 0, 1)
    (running,) = body["executing"]
    assert (running["kind"], running["batch_id"], running["stage"]) == (
        "slicing",
        preparing.id,
        None,
    )
    assert running["note"] == "Preparing (23/69)"
    (waiting,) = body["blocked"]
    assert (waiting["kind"], waiting["batch_id"]) == ("scan", ready.id)
    assert waiting["note"] == "Ready — review cuts"


@pytest.mark.unit
def test_failed_slicing_prep_is_blocked_with_a_retry_note(app_client, db_session):
    """A failed preparation waits on the user (retry)."""
    _scan_batch(db_session, {"status": "failed", "error": "boom"})

    body = app_client.get("/api/v1/worker-queue").json()

    assert body["executing"] == body["queued"] == []
    (item,) = body["blocked"]
    assert item["note"] == "Preparation failed — open to retry"
    assert item["label"] == "Scan #" + str(item["batch_id"]) + " — stack.pdf"


def _doc(db_session, case_id, title, state):
    doc = Document(
        title=title,
        content="x",
        case_id=case_id,
        originator_type=OriginatorType.COURT,
        pipeline_state=state,
    )
    db_session.add(doc)
    db_session.flush()
    return doc


def _queue_lists(app_client) -> tuple[list, list]:
    body = app_client.get("/api/v1/worker-queue").json()
    return body["executing"], body["queued"]


@pytest.mark.unit
def test_a_claimed_stage_is_queued_until_a_worker_starts_it_and_again_after_a_reset(
    app_client, db_session, sample_case
):
    doc = _doc(db_session, sample_case.id, "Claimed", PipelineState.PENDING)
    db_session.add(
        DocumentPipelineStage(
            document_id=doc.id,
            stage=PipelineStage.ENRICH.value,
            status=StageStatus.PENDING.value,
            # Left over from an earlier run: the claim must drop it.
            started_at=_STARTED,
        )
    )
    db_session.commit()
    doc_id = doc.id

    assert claim_stage_for_dispatch(doc_id, PipelineStage.ENRICH, db_session)
    executing, queued = _queue_lists(app_client)
    assert executing == []
    assert [(i["doc_id"], i["stage"]) for i in queued] == [(doc_id, "enrich")]

    mark_started(doc_id, PipelineStage.ENRICH, db_session)
    executing, queued = _queue_lists(app_client)
    assert [i["doc_id"] for i in executing] == [doc_id]
    assert queued == []

    reset_stage(doc_id, PipelineStage.ENRICH, db_session, force=True)
    assert claim_stage_for_dispatch(doc_id, PipelineStage.ENRICH, db_session)
    executing, queued = _queue_lists(app_client)
    assert executing == []
    assert [i["doc_id"] for i in queued] == [doc_id]
    assert queued[0]["started_at"] is None


@pytest.mark.unit
@pytest.mark.parametrize("any_started", [False, True])
def test_batch_analysis_is_active_once_any_document_has_started(
    app_client, db_session, sample_case, any_started
):
    batch = IngestBatch(
        source_type=IngestBatchSourceType.EMAIL,
        case_id=sample_case.id,
        status=IngestBatchStatus.OPEN,
    )
    db_session.add(batch)
    db_session.flush()
    for i, started_at in enumerate([None, _STARTED if any_started else None]):
        doc = _doc(db_session, sample_case.id, f"D{i}", PipelineState.RUNNING)
        doc.ingest_batch_id = batch.id
        db_session.add(
            DocumentPipelineStage(
                document_id=doc.id,
                stage=PipelineStage.BATCH_ANALYSIS.value,
                status=StageStatus.RUNNING.value,
                started_at=started_at,
            )
        )
    db_session.commit()

    executing, queued = _queue_lists(app_client)
    (item,) = executing if any_started else queued
    assert (item["kind"], item["doc_count"]) == ("batch", 2)
    assert (queued if any_started else executing) == []


def _email_with_a_held_pdf(db_session, held=1):
    """An email with ``held`` PDFs awaiting a split and one more attachment, all
    read, plus one attachment whose extraction has not run yet."""
    from app.models.database import User

    owner = db_session.query(User).filter_by(email="admin@localhost").one()
    batch = IngestBatch(
        owner_id=owner.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
        subject="Court post",
    )
    db_session.add(batch)
    db_session.flush()
    docs = []
    for title, is_held, extract in [
        *[(f"Packet {n}", True, "completed") for n in range(held)],
        ("Sibling", False, "completed"),
        ("Unread", False, "pending"),
    ]:
        doc = Document(
            title=title,
            content="x",
            owner_id=owner.id,
            ingest_batch_id=batch.id,
            held_for_split_at=datetime.now(UTC) if is_held else None,
        )
        db_session.add(doc)
        db_session.flush()
        initialize(doc, batched=True, db=db_session)
        db_session.query(DocumentPipelineStage).filter_by(
            document_id=doc.id, stage="extract"
        ).update({"status": extract})
        doc.pipeline_state = (
            PipelineState.PARTIAL if extract == "completed" else PipelineState.PENDING
        )
        docs.append(doc)
    db_session.commit()
    return batch, docs


@pytest.mark.unit
def test_a_held_email_is_one_blocked_row(app_client, db_session):
    batch, (packet, sibling, unread) = _email_with_a_held_pdf(db_session)

    body = app_client.get("/api/v1/worker-queue").json()

    assert body["blocked"] == [
        {
            "kind": "email",
            "batch_id": batch.id,
            "label": "Court post",
            "note": "1 PDF to split or keep as one",
            "doc_count": 2,
            "doc_id": packet.id,
        }
    ]
    assert body["counts"]["blocked"] == 1
    # The attachment still to be read goes on by itself.
    assert [i["doc_id"] for i in body["queued"]] == [unread.id]
    assert body["counts"]["queued"] == 1


@pytest.mark.unit
def test_a_document_of_a_held_email_stays_listed_while_a_stage_is_claimed(
    app_client, db_session
):
    _, (_, sibling, unread) = _email_with_a_held_pdf(db_session)
    assert claim_stage_for_dispatch(sibling.id, PipelineStage.EMBEDDINGS, db_session)

    body = app_client.get("/api/v1/worker-queue").json()

    assert {i["doc_id"] for i in body["queued"]} == {sibling.id, unread.id}
    assert body["blocked"][0]["doc_count"] == 1


@pytest.mark.unit
def test_several_held_pdfs_are_one_row_and_keep_as_one_queues_them(
    app_client, db_session
):
    batch, docs = _email_with_a_held_pdf(db_session, held=2)
    (item,) = app_client.get("/api/v1/worker-queue").json()["blocked"]
    assert item["note"] == "2 PDFs to split or keep as one"
    assert item["doc_count"] == 3
    assert item["doc_id"] in {docs[0].id, docs[1].id}

    for packet in docs[:2]:
        packet.held_for_split_at = None
    db_session.commit()

    body = app_client.get("/api/v1/worker-queue").json()
    assert body["blocked"] == []
    assert {i["doc_id"] for i in body["queued"]} == {d.id for d in docs}


@pytest.mark.unit
def test_keep_as_one_moves_the_email_back_to_the_queue(app_client, db_session):
    from unittest.mock import patch

    _, (packet, sibling, unread) = _email_with_a_held_pdf(db_session)

    with patch("app.tasks.dispatch.dispatch_task"):
        assert app_client.post(f"/api/v1/slicing/documents/{packet.id}/keep").is_success

    body = app_client.get("/api/v1/worker-queue").json()
    assert body["blocked"] == []
    assert {i["doc_id"] for i in body["queued"]} == {packet.id, sibling.id, unread.id}


@pytest.mark.unit
def test_a_dismissed_email_asks_for_no_decision(app_client, db_session):
    batch, (_, _, unread) = _email_with_a_held_pdf(db_session)
    batch.status = IngestBatchStatus.DISMISSED
    db_session.commit()

    body = app_client.get("/api/v1/worker-queue").json()

    assert body["blocked"] == []
    assert [i["doc_id"] for i in body["queued"]] == [unread.id]


@pytest.mark.unit
def test_a_blocked_row_has_no_link_for_a_user_who_may_not_decide(
    app_client, db_session, monkeypatch
):
    import app.api.v1.worker_queue as wq_route

    _email_with_a_held_pdf(db_session)
    monkeypatch.setattr(wq_route, "check_owned_or_case_access", lambda *a, **k: False)

    (item,) = app_client.get("/api/v1/worker-queue").json()["blocked"]

    assert item["doc_id"] is None


@pytest.mark.unit
def test_a_sibling_is_still_listed_when_the_held_pdf_is_not_visible(
    app_client, db_session, monkeypatch
):
    import app.services.worker_queue as wq

    batch, (packet, sibling, unread) = _email_with_a_held_pdf(db_session)
    monkeypatch.setattr(
        wq, "_visible_to", lambda query, *_: query.filter(Document.id != packet.id)
    )

    body = app_client.get("/api/v1/worker-queue").json()

    assert [i["doc_id"] for i in body["queued"]] == [unread.id]
    assert body["executing"] == []
    assert body["counts"]["blocked"] == 1
    (item,) = body["blocked"]
    assert item == {
        "kind": "email",
        "batch_id": batch.id,
        "label": "Court post",
        "note": "Waiting for a split decision on this email",
        "doc_count": 1,
        "doc_id": None,
    }


@pytest.mark.unit
def test_a_dismissed_document_of_a_held_email_is_not_counted(app_client, db_session):
    _, (_, sibling, _) = _email_with_a_held_pdf(db_session)
    sibling.status = DocumentStatus.DISMISSED
    db_session.commit()

    (item,) = app_client.get("/api/v1/worker-queue").json()["blocked"]

    assert item["doc_count"] == 1


@pytest.mark.unit
def test_a_document_waiting_for_earlier_ones_is_queued(
    app_client, db_session, sample_case
):
    doc = _doc(db_session, sample_case.id, "Later", PipelineState.PARTIAL)
    db_session.add(
        DocumentPipelineStage(
            document_id=doc.id,
            stage=PipelineStage.RELATIONSHIPS.value,
            status=StageStatus.PENDING.value,
            reason=RELATIONSHIPS_HOLD_REASON,
        )
    )
    db_session.commit()

    body = app_client.get("/api/v1/worker-queue").json()

    assert body["blocked"] == []
    assert [i["note"] for i in body["queued"]] == [
        "Waiting for earlier documents of the case"
    ]


@pytest.mark.unit
def test_failed_doc_lists_every_failed_stage_root_cause_first(
    app_client, db_session, sample_case
):
    doc = _doc(db_session, sample_case.id, "Broken", PipelineState.FAILED)
    for stage, error in (
        (PipelineStage.CLAIMS, "upstream enrich failed"),
        (PipelineStage.ENRICH, "LLM timeout after 600s " + "x" * 200),
    ):
        db_session.add(
            DocumentPipelineStage(
                document_id=doc.id,
                stage=stage.value,
                status=StageStatus.FAILED.value,
                error=error,
                attempt=3,
            )
        )
    db_session.commit()

    [failed] = app_client.get("/api/v1/worker-queue").json()["failed"]
    assert [s["stage"] for s in failed["stages"]] == ["enrich", "claims"]
    # Not truncated server-side: the full error reaches the UI.
    assert failed["stages"][0]["error"].endswith("x" * 200)
    assert failed["stages"][0]["attempt"] == 3


@pytest.mark.unit
def test_failed_count_is_true_even_when_the_list_is_capped(
    app_client, db_session, sample_case, monkeypatch
):
    import app.services.worker_queue as wq

    monkeypatch.setattr(wq, "FAILED_DOC_LIMIT", 1)
    for n in range(3):
        _doc(db_session, sample_case.id, f"F{n}", PipelineState.FAILED)
    db_session.commit()

    body = app_client.get("/api/v1/worker-queue").json()
    assert body["counts"]["failed"] == 3
    assert len(body["failed"]) == 1


@pytest.mark.unit
def test_executing_and_retrying_items_carry_timing(app_client, db_session, sample_case):
    from datetime import timedelta

    started = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=90)
    retry_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=40)
    running = _doc(db_session, sample_case.id, "Run", PipelineState.RUNNING)
    db_session.add(
        DocumentPipelineStage(
            document_id=running.id,
            stage=PipelineStage.ENRICH.value,
            status=StageStatus.RUNNING.value,
            started_at=started,
        )
    )
    retrying = _doc(db_session, sample_case.id, "Retry", PipelineState.PARTIAL)
    db_session.add(
        DocumentPipelineStage(
            document_id=retrying.id,
            stage=PipelineStage.CLAIMS.value,
            status=StageStatus.RETRYING.value,
            attempt=2,
            max_attempts=3,
            next_at=retry_at,
        )
    )
    db_session.commit()

    body = app_client.get("/api/v1/worker-queue").json()
    [run_item] = body["executing"]
    assert run_item["started_at"].endswith("Z") or "+00:00" in run_item["started_at"]
    [retry_item] = body["queued"]
    assert (retry_item["attempt"], retry_item["max_attempts"]) == (2, 3)
    assert retry_item["next_at"] is not None


@pytest.mark.unit
def test_recent_lists_completed_stages_newest_first_within_a_day(
    app_client, db_session, sample_case
):
    from datetime import timedelta

    now = datetime.now(UTC).replace(tzinfo=None)
    doc = _doc(db_session, sample_case.id, "Done", PipelineState.COMPLETED)
    for stage, ago, took in (
        (PipelineStage.EXTRACT, timedelta(hours=2), 30),
        (PipelineStage.METADATA, timedelta(minutes=5), 12),
        (PipelineStage.ENRICH, timedelta(days=3), 9),  # outside the window
    ):
        db_session.add(
            DocumentPipelineStage(
                document_id=doc.id,
                stage=stage.value,
                status=StageStatus.COMPLETED.value,
                started_at=now - ago - timedelta(seconds=took),
                completed_at=now - ago,
            )
        )
    db_session.commit()

    recent = app_client.get("/api/v1/worker-queue").json()["recent"]
    assert [r["stage"] for r in recent] == ["metadata", "extract"]
    assert recent[0]["duration_ms"] == 12_000


@pytest.mark.unit
def test_system_strip_degrades_to_nulls(app_client, monkeypatch):
    import app.api.v1.worker_queue as wq_route

    monkeypatch.setattr(
        wq_route,
        "system_snapshot",
        lambda db: {
            "workers": None,
            "queue_depth": None,
            "gpu_gate": None,
            "hosts": None,
        },
    )
    body = app_client.get("/api/v1/worker-queue").json()
    assert body["system"] == {
        "workers": None,
        "queue_depth": None,
        "gpu_gate": None,
        "hosts": None,
    }
    assert body["ai_calls"] == [] or isinstance(body["ai_calls"], list)


@pytest.mark.unit
def test_system_status_skips_worker_inspect_without_a_broker(monkeypatch):
    import redis

    from app.services import system_status

    def boom(*a, **k):
        raise redis.ConnectionError("down")

    monkeypatch.setattr(system_status.redis.Redis, "from_url", boom)
    monkeypatch.setattr(system_status, "gate_snapshot", lambda: None)
    monkeypatch.setattr(
        system_status,
        "_inspect_workers",
        lambda: pytest.fail("must not inspect workers without a broker"),
    )
    system_status._worker_cache = None
    monkeypatch.setattr(system_status, "_host_use", lambda *a: None)
    assert system_status.system_snapshot(None) == {
        "workers": None,
        "queue_depth": None,
        "gpu_gate": None,
        "hosts": None,
    }


@pytest.mark.unit
def test_worker_status_is_cached(monkeypatch):
    from app.services import system_status

    calls = []

    def fake():
        calls.append(1)
        return [{"name": "ai", "up": True, "concurrency": 2}]

    monkeypatch.setattr(system_status, "_inspect_workers", fake)
    system_status._worker_cache = None
    assert system_status.worker_status() == system_status.worker_status()
    assert len(calls) == 1
    system_status._worker_cache = None


@pytest.fixture(autouse=True)
def _reset_system_caches():
    from app.services import system_status

    system_status._worker_cache = None
    system_status._snapshot_cache = None
    yield
    system_status._worker_cache = None
    system_status._snapshot_cache = None


@pytest.mark.unit
def test_system_snapshot_is_reused_for_a_few_seconds(monkeypatch):
    from app.services import system_status

    calls = []
    monkeypatch.setattr(
        system_status,
        "_build_snapshot",
        lambda db: calls.append(1) or {"workers": None},
    )
    assert system_status.system_snapshot(None) == system_status.system_snapshot(None)
    assert len(calls) == 1


@pytest.mark.unit
def test_list_inflight_caps_entries_and_label_length(monkeypatch):
    from app.services import ai_inflight

    class FakeRedis:
        def scan_iter(self, **_):
            return iter([f"k{i}" for i in range(80)])

        def mget(self, keys):
            return ["x" * 500 for _ in keys]

    monkeypatch.setattr(ai_inflight, "_get_sync_client", lambda: FakeRedis())
    labels = ai_inflight.list_inflight()
    assert len(labels) == 50
    assert all(len(label) == 200 for label in labels)


# --- model hosts: how busy each is, and who waits for it ------------------------


@pytest.fixture(autouse=True)
def _own_provenance_scope():
    """``mark_started`` opens a scope in the test's context; Celery gives every
    task its own, so the tests do the same."""
    from app.services.intelligence import ai_provenance

    token = ai_provenance.push()
    yield
    ai_provenance.pop(token)


def _start_stage(db, doc, stage=PipelineStage.ENRICH):
    db.add(
        DocumentPipelineStage(
            document_id=doc.id, stage=stage.value, status=StageStatus.PENDING.value
        )
    )
    db.commit()
    assert claim_stage_for_dispatch(doc.id, stage, db)
    mark_started(doc.id, stage, db)


def _usage(monkeypatch, *, running=(), waiting=(), gate=()):
    from app.services import model_gate, request_slots

    monkeypatch.setattr(
        request_slots,
        "usage_snapshot",
        lambda: {"hosts": {}, "running": set(running), "waiting": set(waiting)},
    )
    monkeypatch.setattr(model_gate, "waiting_documents", lambda: set(gate))


@pytest.mark.unit
def test_a_started_document_waiting_for_a_slot_is_queued_until_its_request_runs(
    app_client, db_session, sample_case, monkeypatch
):
    doc = _doc(db_session, sample_case.id, "Waits", PipelineState.RUNNING)
    _start_stage(db_session, doc)
    doc_id = doc.id

    _usage(monkeypatch, waiting={doc_id})
    executing, queued = _queue_lists(app_client)
    assert executing == []
    assert [(i["doc_id"], i["note"]) for i in queued] == [
        (doc_id, "Waiting for a free slot")
    ]
    assert queued[0]["started_at"] is None

    _usage(monkeypatch, running={doc_id})
    executing, queued = _queue_lists(app_client)
    assert [i["doc_id"] for i in executing] == [doc_id]
    assert queued == []


@pytest.mark.unit
def test_a_document_waiting_for_the_gate_says_it_waits_for_ocr(
    app_client, db_session, sample_case, monkeypatch
):
    doc = _doc(db_session, sample_case.id, "Gate", PipelineState.RUNNING)
    _start_stage(db_session, doc)

    _usage(monkeypatch, gate={doc.id})
    _, queued = _queue_lists(app_client)
    assert [i["note"] for i in queued] == ["Waiting for OCR"]


@pytest.mark.unit
def test_a_document_with_a_running_request_stays_active_while_another_waits(
    app_client, db_session, sample_case, monkeypatch
):
    doc = _doc(db_session, sample_case.id, "Busy", PipelineState.RUNNING)
    _start_stage(db_session, doc)

    _usage(monkeypatch, running={doc.id}, waiting={doc.id})
    executing, queued = _queue_lists(app_client)
    assert [i["doc_id"] for i in executing] == [doc.id]
    assert queued == []


@pytest.mark.unit
def test_a_started_document_stays_active_when_redis_cannot_be_read(
    app_client, db_session, sample_case, monkeypatch
):
    from app.services import model_gate, request_slots

    doc = _doc(db_session, sample_case.id, "Unknown", PipelineState.RUNNING)
    _start_stage(db_session, doc)
    monkeypatch.setattr(request_slots, "usage_snapshot", lambda: None)
    monkeypatch.setattr(model_gate, "waiting_documents", lambda: None)

    executing, queued = _queue_lists(app_client)
    assert [i["doc_id"] for i in executing] == [doc.id]
    assert queued == []


def _host_settings(db, monkeypatch, hosts):
    from app.services import ai_config

    monkeypatch.setattr(ai_config, "hosts_in_use", lambda _db: hosts)


@pytest.mark.unit
def test_host_use_counts_running_requests_per_role_and_host(db_session, monkeypatch):
    from app.services import request_slots, system_status

    _host_settings(
        db_session,
        monkeypatch,
        [
            {"host": "gpu1", "roles": ["chat", "ocr"], "limit": 4},
            {"host": "box2", "roles": ["embed"], "limit": 2},
        ],
    )
    monkeypatch.setattr(
        request_slots,
        "usage_snapshot",
        lambda: {
            "hosts": {"gpu1": {"chat": 3, "ocr": 2}, "box2": {"embed": 1}},
            "running": set(),
            "waiting": set(),
        },
    )
    hosts = system_status._host_use(db_session, None, None)
    assert hosts == [
        {
            "host": "gpu1",
            "roles": ["chat", "ocr"],
            "running": 5,  # above the limit: shown as it is
            "by_role": {"chat": 3, "ocr": 2},
            "limit": 4,
            "note": None,
        },
        {
            "host": "box2",
            "roles": ["embed"],
            "running": 1,
            "by_role": {"embed": 1},
            "limit": 2,
            "note": None,
        },
    ]


@pytest.mark.unit
def test_host_use_is_unknown_not_zero_without_redis(db_session, monkeypatch):
    from app.services import request_slots, system_status

    _host_settings(
        db_session, monkeypatch, [{"host": "gpu1", "roles": ["chat"], "limit": 2}]
    )
    monkeypatch.setattr(request_slots, "usage_snapshot", lambda: None)
    [host] = system_status._host_use(db_session, None, None)
    assert host["running"] is None and host["by_role"] is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "gate, depth, expected",
    [
        (
            {
                "hosts": {
                    "gpu1": {"holders": ["chandra"], "waiting": 1, "chat_waiting": 1}
                }
            },
            {},
            "waiting for OCR",
        ),
        # one qwen call deferring for pending OCR, nothing queued on ai
        (
            {"hosts": {"gpu1": {"holders": [], "waiting": 0, "chat_waiting": 1}}},
            {"ai": 0, "ingest": 2},
            "waiting for OCR",
        ),
        # ai tasks that are not chat calls waiting (e.g. embeddings) are no reason
        (None, {"ai": 3, "ingest": 2}, None),
        (
            {"hosts": {"gpu1": {"holders": [], "waiting": 0, "chat_waiting": 1}}},
            {"ai": 1, "ingest": 0},
            None,
        ),
        (
            {"hosts": {"gpu1": {"holders": ["chandra"], "waiting": 0}}},
            {"ai": 0, "ingest": 2},
            None,  # no chat work waits
        ),
    ],
)
def test_chat_host_with_free_slots_names_ocr_as_the_reason(
    db_session, monkeypatch, gate, depth, expected
):
    from app.services import request_slots, system_status

    _host_settings(
        db_session,
        monkeypatch,
        [{"host": "gpu1", "roles": ["chat", "ocr"], "limit": 4}],
    )
    monkeypatch.setattr(
        request_slots,
        "usage_snapshot",
        lambda: {"hosts": {"gpu1": {"chat": 1}}, "running": set(), "waiting": set()},
    )
    [host] = system_status._host_use(db_session, depth, gate)
    assert host["note"] == expected


@pytest.mark.unit
def test_host_names_are_for_admins_only(db_session, monkeypatch):
    from app.api.v1.worker_queue import _system_status
    from app.models.database import User
    from app.models.enums import UserRole
    from app.services import system_status

    snapshot = {
        "workers": None,
        "queue_depth": None,
        "gpu_gate": {
            "holders": [],
            "waiting": 0,
            "hosts": {"gpu1.internal": {"holders": [], "waiting": 0}},
        },
        "hosts": [
            {
                "host": "gpu1.internal",
                "roles": ["chat"],
                "running": 1,
                "by_role": {"chat": 1},
                "limit": 2,
                "note": None,
            }
        ],
    }
    monkeypatch.setattr(system_status, "_build_snapshot", lambda db: snapshot)
    monkeypatch.setattr("app.api.v1.worker_queue.system_snapshot", lambda db: snapshot)

    admin = User(username="a", role=UserRole.ADMIN)
    other = User(username="u", role=UserRole.USER)
    assert _system_status(db_session, admin).hosts[0].host == "gpu1.internal"
    assert "gpu1.internal" in _system_status(db_session, admin).gpu_gate.hosts
    seen = _system_status(db_session, other)
    assert seen.hosts[0].host is None
    assert "gpu1.internal" not in seen.model_dump_json()
    assert seen.hosts[0].roles == ["chat"]
