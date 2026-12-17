"""MCP suggest_split: an agent proposes the cuts, the user's review opens with them."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.core.timezone import now_utc
from app.models.database import AuditLog, Document, IngestBatch, User
from app.models.enums import (
    ApiTokenAccess,
    AuditEventType,
    IngestBatchSourceType,
    IngestBatchStatus,
)
from app.services.ingestion import service, slicer

PAGES = 4
CUTS = [
    {"page": 3, "kind": "letter", "note": "new letterhead"},
    {"page": 2, "kind": "attachment"},
]
STORED = [(2, "attachment", "high", None), (3, "letter", "high", "new letterhead")]


@pytest.fixture
def dispatched(monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        "app.tasks.dispatch.dispatch_task",
        lambda task, *args, **kw: calls.append((task.name, args)),
    )
    return calls


@pytest.fixture
def owner(db_session):
    # Auth is off in tests, so the REST review acts as this user too.
    return db_session.query(User).filter_by(email="admin@localhost").one()


@pytest.fixture
def make_doc(db_session, owner, tmp_path):
    def _make(pages=PAGES, held=False, **slicing):
        import pypdfium2 as pdfium

        batch = IngestBatch(
            owner_id=owner.id,
            source_type=IngestBatchSourceType.EMAIL,
            status=IngestBatchStatus.OPEN,
        )
        db_session.add(batch)
        db_session.flush()
        path = tmp_path / f"{batch.id}_packet.pdf"
        pdf = pdfium.PdfDocument.new()
        for _ in range(pages):
            pdf.new_page(200, 300)
        pdf.save(str(path))
        pdf.close()
        doc = Document(
            title="Packet",
            owner_id=owner.id,
            case_id="_TRIAGE",
            ingest_batch_id=batch.id,
            file_path=str(path),
            original_filename="packet.pdf",
            page_count=pages,
            meta={"slicing": slicing} if slicing else {},
            held_for_split_at=now_utc() if held else None,
        )
        db_session.add(doc)
        db_session.commit()
        return doc

    return _make


@pytest.fixture
def agent(owner, make_token, mcp_session):
    return mcp_session(make_token(owner, access=ApiTokenAccess.READ_WRITE))


@pytest.fixture
def model(monkeypatch):
    """The local model's cut judgment: records each call, proposes page 4."""
    calls: list = []

    async def judge(candidates, _model):
        calls.append(candidates)
        return {4: {"is_new_document": True, "confidence": "high"}}

    async def outline(_prompt, _n_parts, _model):
        return {}

    monkeypatch.setattr(slicer, "_ai_cut_judgments", judge)
    monkeypatch.setattr(slicer, "_ai_outline", outline)
    monkeypatch.setattr(slicer, "_ocr_page_text", lambda _img: "")
    return calls


def _cuts(view):
    return [
        (c["page"], c["kind"], c["confidence"], c["notes"])
        for c in view["proposed_cuts"]
    ]


def _view(client, doc):
    return client.get(f"/api/v1/slicing/documents/{doc.id}").json()


@pytest.mark.unit
def test_a_stored_suggestion_opens_the_review_without_a_model_call(
    db_session, mcp_client, agent, make_doc, model, dispatched
):
    doc = make_doc(held=True)

    error, out = agent.call("suggest_split", document_id=doc.id, cuts=CUTS)

    assert not error, out
    assert out["pages"] == [2, 3]
    assert dispatched == []
    error, shown = agent.call("get_document", document_id=doc.id)
    assert not error and shown["split_suggested"] is True
    audit = (
        db_session.query(AuditLog)
        .filter_by(event_type=AuditEventType.MCP_WRITE, target_id=str(doc.id))
        .one()
    )
    assert audit.payload["tool"] == "suggest_split"
    assert audit.payload["cuts"] == [
        {"page": 3, "kind": "letter"},
        {"page": 2, "kind": "attachment"},
    ]
    assert "letterhead" not in str(audit.payload)

    assert mcp_client.post(f"/api/v1/slicing/documents/{doc.id}").status_code == 200
    slicer.prepare_document(doc.id)

    view = _view(mcp_client, doc)
    assert view["status"] == "ready" and view["suggested_by_agent"] is True
    assert _cuts(view) == STORED
    assert model == []
    assert len(view["pages"]) == PAGES
    db_session.refresh(doc)
    assert doc.held_for_split_at is not None
    assert db_session.query(Document).count() == 1


@pytest.mark.unit
def test_a_ready_review_takes_the_new_cuts_and_a_rerun_drops_them(
    db_session, mcp_client, agent, make_doc, model, dispatched
):
    doc = make_doc(held=True)
    mcp_client.post(f"/api/v1/slicing/documents/{doc.id}")
    slicer.prepare_document(doc.id)
    assert _view(mcp_client, doc)["suggested_by_agent"] is False
    model.clear()
    dispatched.clear()
    db_session.refresh(doc)
    doc.meta = {**doc.meta, "slicing": {**doc.meta["slicing"], "ai_failed": 2}}
    db_session.commit()

    agent.call(
        "suggest_split", document_id=doc.id, cuts=[{"page": 4, "kind": "letter"}]
    )
    error, out = agent.call("suggest_split", document_id=doc.id, cuts=CUTS)

    assert not error, out
    view = _view(mcp_client, doc)
    assert view["suggested_by_agent"] is True and _cuts(view) == STORED
    assert view["ai_failed"] == 0
    assert dispatched == []

    resp = mcp_client.post(f"/api/v1/slicing/documents/{doc.id}/retry")
    assert resp.status_code == 200
    db_session.refresh(doc)
    assert "split_suggestion" not in doc.meta
    slicer.prepare_document(doc.id)

    view = _view(mcp_client, doc)
    assert view["suggested_by_agent"] is False
    assert [c["page"] for c in view["proposed_cuts"]] == [4]
    assert len(model) == 1
    db_session.refresh(doc)
    assert doc.held_for_split_at is not None


@pytest.mark.unit
def test_retrying_a_failed_preparation_keeps_the_suggestion(
    db_session, mcp_client, agent, make_doc, dispatched
):
    doc = make_doc(status="failed", error="boom")
    agent.call("suggest_split", document_id=doc.id, cuts=CUTS)

    mcp_client.post(f"/api/v1/slicing/documents/{doc.id}/retry")

    db_session.refresh(doc)
    assert doc.meta["split_suggestion"]["cuts"][0]["page"] == 2


@pytest.mark.unit
def test_a_review_being_prepared_refuses_a_suggestion(db_session, agent, make_doc):
    doc = make_doc(status="preparing", dispatched_at=now_utc().isoformat())

    error, message = agent.call("suggest_split", document_id=doc.id, cuts=CUTS)

    assert error and "try again later" in message
    db_session.refresh(doc)
    assert "split_suggestion" not in doc.meta


@pytest.mark.unit
@pytest.mark.parametrize(
    "cuts",
    [
        [{"page": 1, "kind": "letter"}],
        [{"page": PAGES + 1, "kind": "letter"}],
        [{"page": 2, "kind": "letter"}, {"page": 2, "kind": "attachment"}],
        [],
        [{"page": 2, "kind": "letter", "note": "x" * 201}],
        [{"page": 2, "kind": "cover"}],
    ],
)
def test_bad_cuts_are_refused(db_session, agent, make_doc, cuts):
    doc = make_doc()

    error, _ = agent.call("suggest_split", document_id=doc.id, cuts=cuts)

    assert error
    db_session.refresh(doc)
    assert doc.meta == {}


@pytest.mark.unit
def test_only_a_multi_page_pdf_and_a_writing_token(
    db_session, owner, make_token, mcp_session, agent, make_doc
):
    single = make_doc(pages=1)
    error, message = agent.call(
        "suggest_split", document_id=single.id, cuts=[{"page": 2, "kind": "letter"}]
    )
    assert error and "more than one page" in message

    doc = make_doc()
    reader = mcp_session(make_token(owner))
    error, message = reader.call("suggest_split", document_id=doc.id, cuts=CUTS)
    assert error and "read-only" in message.lower()
    db_session.refresh(doc)
    assert doc.meta == {}


@pytest.mark.unit
@pytest.mark.parametrize(("new_pages", "kept"), [(PAGES, True), (PAGES - 1, False)])
def test_a_re_extraction_keeps_a_suggestion_for_the_same_pages(
    db_session, agent, make_doc, monkeypatch, new_pages, kept
):
    doc = make_doc()

    def convert(*_a, **_kw):
        # The agent writes while the extraction is running.
        error, out = agent.call("suggest_split", document_id=doc.id, cuts=CUTS)
        assert not error, out
        return {
            "content": "Text der Seite, lang genug für eine Extraktion. " * 5,
            "metadata": {"pages": new_pages},
        }

    monkeypatch.setattr(service, "convert_file", convert)
    service.process_uploaded_document(doc, db_session)

    db_session.refresh(doc)
    assert ("split_suggestion" in doc.meta) is kept


def _is_locked(session_factory, doc_id) -> bool:
    """Whether another transaction's plain ``meta`` update has to wait for the row."""
    other = session_factory()
    try:
        other.execute(text("SET LOCAL lock_timeout = '200ms'"))
        other.execute(
            text("UPDATE documents SET meta = meta WHERE id = :id"), {"id": doc_id}
        )
        return False
    except OperationalError:
        return True
    finally:
        other.rollback()
        other.close()


@pytest.mark.unit
def test_the_preparation_lock_excludes_other_meta_writers(
    db_session, db_session_factory, make_doc
):
    doc = make_doc()

    slicer._lock_row(db_session, doc)

    assert _is_locked(db_session_factory, doc.id)
    db_session.rollback()


@pytest.mark.unit
def test_a_re_extraction_locks_out_other_meta_writers(
    db_session, db_session_factory, make_doc, monkeypatch
):
    doc = make_doc()
    locked: list[bool] = []
    monkeypatch.setattr(
        service,
        "convert_file",
        lambda *_a, **_kw: {"content": "Text der Seite. " * 20, "metadata": {}},
    )
    monkeypatch.setattr(
        service,
        "_flag_packet",
        lambda d: locked.append(_is_locked(db_session_factory, d.id)),
    )

    service.process_uploaded_document(doc, db_session)

    assert locked == [True]


@pytest.mark.unit
def test_a_failed_audit_row_stores_no_suggestion(
    db_session, agent, make_doc, monkeypatch
):
    doc = make_doc()

    def fail(*_a, **_kw):
        raise RuntimeError("audit down")

    monkeypatch.setattr("app.services.audit_service.record", fail)

    error, _ = agent.call("suggest_split", document_id=doc.id, cuts=CUTS)

    assert error
    db_session.refresh(doc)
    assert doc.meta == {}


@pytest.mark.unit
def test_a_suggestion_may_mark_a_forwarded_letter(
    db_session, mcp_client, agent, make_doc, model, dispatched
):
    doc = make_doc()

    error, out = agent.call(
        "suggest_split", document_id=doc.id, cuts=[{"page": 2, "kind": "forwarded"}]
    )

    assert not error, out
    mcp_client.post(f"/api/v1/slicing/documents/{doc.id}")
    slicer.prepare_document(doc.id)
    assert _cuts(_view(mcp_client, doc)) == [(2, "forwarded", "high", None)]
