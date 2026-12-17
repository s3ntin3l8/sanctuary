"""MCP ingest tools: upload_document, assign_to_case and file_under_proceeding."""

import base64
from unittest.mock import patch

import pytest

from app import config
from app.mcp.principal import NOT_FOUND
from app.models.database import AuditLog, Document, IngestBatch, Proceeding
from app.models.enums import (
    ApiTokenAccess,
    AuditEventType,
    DocumentStatus,
    IngestBatchSourceType,
    ProceedingCourtLevel,
)

RW = ApiTokenAccess.READ_WRITE
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


def b64(data: bytes = PDF) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture(autouse=True)
def no_dispatch():
    with patch("app.tasks.dispatch.dispatch_task") as dispatch:
        yield dispatch


@pytest.fixture
def triage_doc(db_session):
    def _make(owner, title="Loose letter", case_id="_TRIAGE"):
        doc = Document(title=title, owner_id=owner.id, case_id=case_id)
        db_session.add(doc)
        db_session.commit()
        return doc

    return _make


# --- upload_document -----------------------------------------------------------


def test_per_case_token_uploads_into_its_case(
    mcp_session, make_token, make_case, alice, db_session, no_dispatch
):
    make_case("A-1", alice.id)
    s = mcp_session(make_token(alice, access=RW, all_cases=False, case_ids=["A-1"]))
    error, out = s.call(
        "upload_document", filename="letter.pdf", content_base64=b64(), case_id="A-1"
    )
    assert not error, out
    assert out["case_id"] == "A-1" and out["status"] == "queued"
    doc = db_session.get(Document, out["document_id"])
    assert doc.owner_id == alice.id and doc.case_id == "A-1"
    batch = db_session.get(IngestBatch, out["ingest_batch_id"])
    assert batch.agent_token_id is not None
    no_dispatch.assert_called_once()


def test_uploading_into_a_draft_proceeding_makes_it_real(
    mcp_session, make_token, make_case, alice, db_session
):
    make_case("A-1", alice.id)
    proc = Proceeding(
        case_id="A-1",
        court_name="AG Berlin",
        court_level=ProceedingCourtLevel.AG,
        is_draft=True,
    )
    db_session.add(proc)
    db_session.commit()
    s = mcp_session(make_token(alice, access=RW))
    error, out = s.call(
        "upload_document",
        filename="a.pdf",
        content_base64=b64(),
        case_id="A-1",
        proceeding_id=proc.id,
    )
    assert not error, out
    db_session.expire_all()
    assert db_session.get(Proceeding, proc.id).is_draft is False
    assert db_session.get(Document, out["document_id"]).proceeding_id == proc.id


def test_per_case_token_must_name_a_writable_case(
    mcp_session, make_token, make_case, alice
):
    make_case("A-1", alice.id)
    make_case("A-2", alice.id)
    s = mcp_session(make_token(alice, access=RW, all_cases=False, case_ids=["A-1"]))
    error, msg = s.call("upload_document", filename="a.pdf", content_base64=b64())
    assert error and "case_id is required" in msg
    error, msg = s.call(
        "upload_document", filename="a.pdf", content_base64=b64(), case_id="A-2"
    )
    assert error and "outside this token's scope" in msg


def test_all_cases_token_without_a_case_lands_in_triage(
    mcp_session, make_token, alice, db_session
):
    s = mcp_session(make_token(alice, access=RW))
    error, out = s.call("upload_document", filename="a.pdf", content_base64=b64())
    assert not error, out
    assert out["case_id"] is None
    doc = db_session.get(Document, out["document_id"])
    assert doc.case_id == "_TRIAGE" and doc.owner_id == alice.id


def test_read_only_token_cannot_upload(mcp_session, make_token, alice):
    s = mcp_session(make_token(alice))
    error, msg = s.call("upload_document", filename="a.pdf", content_base64=b64())
    assert error and "read-only" in msg


@pytest.mark.parametrize(
    "kwargs, fragment",
    [
        ({"filename": "evil.exe", "content_base64": b64()}, "Unsupported file type"),
        ({"filename": "mail.eml", "content_base64": b64()}, "Gmail import"),
        ({"filename": "a.pdf", "content_base64": "not base64!!"}, "not valid base64"),
        ({"filename": "a.pdf", "content_base64": ""}, "empty"),
    ],
)
def test_bad_uploads_are_rejected(mcp_session, make_token, alice, kwargs, fragment):
    s = mcp_session(make_token(alice, access=RW))
    error, msg = s.call("upload_document", **kwargs)
    assert error and fragment in msg


def test_oversize_upload_is_rejected(mcp_session, make_token, alice, monkeypatch):
    monkeypatch.setattr(config, "MCP_MAX_UPLOAD_MB", 1)
    s = mcp_session(make_token(alice, access=RW))
    big = b64(PDF + b"0" * (1024 * 1024 + 1))
    error, msg = s.call("upload_document", filename="big.pdf", content_base64=big)
    assert error and "too large" in msg


def test_upload_audit_has_metadata_but_no_content(
    mcp_session, make_token, alice, db_session
):
    s = mcp_session(make_token(alice, access=RW))
    error, out = s.call("upload_document", filename="a.pdf", content_base64=b64())
    assert not error, out
    row = (
        db_session.query(AuditLog).filter_by(event_type=AuditEventType.MCP_UPLOAD).one()
    )
    assert row.actor_label == "mcp:agent"
    assert row.payload["size_bytes"] == len(PDF) and len(row.payload["sha256"]) == 64
    assert b64() not in str(row.payload) and "PDF" not in str(row.payload)


def test_duplicate_upload_reports_the_conflict(mcp_session, make_token, alice):
    s = mcp_session(make_token(alice, access=RW))
    assert not s.call("upload_document", filename="a.pdf", content_base64=b64())[0]
    error, msg = s.call("upload_document", filename="b.pdf", content_base64=b64())
    assert error and msg


# --- assign_to_case ------------------------------------------------------------


def test_assign_document_moves_it_into_the_case(
    mcp_session, make_token, make_case, alice, triage_doc, db_session
):
    make_case("A-1", alice.id)
    doc = triage_doc(alice)
    s = mcp_session(make_token(alice, access=RW))
    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        error, out = s.call("assign_to_case", case_id="A-1", document_id=doc.id)
    assert not error, out
    assert out["case_id"] == "A-1" and out["document_ids"] == [doc.id]
    db_session.expire_all()
    assert db_session.get(Document, doc.id).case_id == "A-1"
    audit = (
        db_session.query(AuditLog).filter_by(event_type=AuditEventType.MCP_WRITE).one()
    )
    assert audit.payload["tool"] == "assign_to_case"
    assert audit.payload["api_token_id"] is not None
    assert audit.actor_user_id == alice.id
    assert audit.actor_label == "mcp:agent"


def test_assign_batch_moves_its_triage_documents(
    mcp_session, make_token, make_case, alice, db_session
):
    make_case("A-1", alice.id)
    batch = IngestBatch(
        owner_id=alice.id, case_id="_TRIAGE", source_type=IngestBatchSourceType.MANUAL
    )
    db_session.add(batch)
    db_session.flush()
    doc = Document(
        title="In bundle",
        owner_id=alice.id,
        case_id="_TRIAGE",
        ingest_batch_id=batch.id,
    )
    db_session.add(doc)
    db_session.commit()
    s = mcp_session(make_token(alice, access=RW))
    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        error, out = s.call("assign_to_case", case_id="A-1", batch_id=batch.id)
    assert not error, out
    db_session.expire_all()
    assert db_session.get(Document, doc.id).case_id == "A-1"


def test_assign_rejects_per_case_and_read_only_tokens(
    mcp_session, make_token, make_case, alice, triage_doc
):
    make_case("A-1", alice.id)
    doc = triage_doc(alice)
    per_case = mcp_session(
        make_token(alice, access=RW, all_cases=False, case_ids=["A-1"])
    )
    error, msg = per_case.call("assign_to_case", case_id="A-1", document_id=doc.id)
    assert error and "all-cases" in msg
    read_only = mcp_session(make_token(alice))
    error, msg = read_only.call("assign_to_case", case_id="A-1", document_id=doc.id)
    assert error and "read-only" in msg


def test_assign_rejects_foreign_assigned_and_ambiguous_targets(
    mcp_session, make_token, make_case, alice, bob, triage_doc
):
    make_case("A-1", alice.id)
    make_case("A-2", alice.id)
    foreign = triage_doc(bob, "Bob's")
    filed = triage_doc(alice, "Filed", case_id="A-2")
    mine = triage_doc(alice)
    s = mcp_session(make_token(alice, access=RW))
    error, msg = s.call("assign_to_case", case_id="A-1", document_id=foreign.id)
    assert error and "outside this token's scope" in msg
    error, msg = s.call("assign_to_case", case_id="A-1", document_id=filed.id)
    assert error and "already filed" in msg
    error, msg = s.call("assign_to_case", case_id="A-1")
    assert error and "exactly one" in msg
    error, msg = s.call(
        "assign_to_case", case_id="A-1", document_id=mine.id, batch_id=1
    )
    assert error and "exactly one" in msg


def test_assign_requires_a_case_the_owner_can_edit(
    mcp_session, make_token, make_case, alice, bob, triage_doc
):
    make_case("B-1", bob.id)
    doc = triage_doc(alice)
    s = mcp_session(make_token(alice, access=RW))
    error, msg = s.call("assign_to_case", case_id="B-1", document_id=doc.id)
    assert error and "outside this token's scope" in msg


# --- file_under_proceeding -----------------------------------------------------

AZ = "3 F 426/25"
OTHER_AZ = "7 F 11/22"


@pytest.fixture
def make_proc(db_session):
    def _make(case_id, az=AZ):
        proc = Proceeding(
            case_id=case_id,
            court_name="AG Berlin",
            court_level=ProceedingCourtLevel.AG,
            az_court=az,
        )
        db_session.add(proc)
        db_session.commit()
        return proc

    return _make


@pytest.fixture
def make_batch(db_session):
    def _make(owner, case_id="A-1"):
        batch = IngestBatch(
            owner_id=owner.id,
            case_id=case_id,
            source_type=IngestBatchSourceType.MANUAL,
        )
        db_session.add(batch)
        db_session.commit()
        return batch

    return _make


@pytest.fixture
def make_doc(db_session):
    def _make(owner, batch, title, case_id="A-1", **kwargs):
        doc = Document(
            title=title,
            owner_id=owner.id,
            case_id=case_id,
            ingest_batch_id=batch.id,
            **kwargs,
        )
        db_session.add(doc)
        db_session.commit()
        return doc

    return _make


def _snapshot(db_session, batch, docs):
    db_session.expire_all()
    return (
        batch.case_id,
        batch.proceeding_id,
        [(d.case_id, d.proceeding_id, d.extraction_confidence) for d in docs],
    )


def _assert_refused(s, db_session, batch, docs, **kwargs):
    before = _snapshot(db_session, batch, docs)
    error, msg = s.call("file_under_proceeding", **kwargs)
    assert error, msg
    assert _snapshot(db_session, batch, docs) == before
    assert (
        db_session.query(AuditLog)
        .filter_by(event_type=AuditEventType.MCP_WRITE)
        .count()
        == 0
    )
    return msg


def test_file_one_document_takes_its_family_along(
    mcp_session,
    make_token,
    make_case,
    make_proc,
    make_batch,
    make_doc,
    alice,
    db_session,
):
    make_case("A-1", alice.id)
    proc = make_proc("A-1")
    batch = make_batch(alice)
    lead = make_doc(alice, batch, "Letter", az_court=OTHER_AZ)
    exhibit = make_doc(alice, batch, "Exhibit", parent_id=lead.id)
    other = make_doc(alice, batch, "Unrelated")
    s = mcp_session(make_token(alice, access=RW, all_cases=False, case_ids=["A-1"]))
    error, out = s.call(
        "file_under_proceeding", proceeding_id=proc.id, document_id=lead.id
    )
    assert not error, out
    assert out["document_ids"] == [lead.id, exhibit.id]
    assert (out["filed"], out["kept_own"], out["total"]) == (None, None, None)
    db_session.expire_all()
    assert lead.proceeding_id == exhibit.proceeding_id == proc.id
    assert lead.az_court == OTHER_AZ
    assert lead.extraction_confidence["proceeding_id"] == "user_set"
    assert lead.confirmed_at is None and other.proceeding_id is None
    audit = (
        db_session.query(AuditLog).filter_by(event_type=AuditEventType.MCP_WRITE).one()
    )
    assert audit.payload["tool"] == "file_under_proceeding"
    assert audit.payload["proceeding_id"] == proc.id
    assert audit.payload["document_ids"] == [lead.id, exhibit.id]

    # The first filing left the same mark a choice in the app leaves.
    second = make_proc("A-1", az="9 F 1/25")
    error, msg = s.call(
        "file_under_proceeding", proceeding_id=second.id, document_id=lead.id
    )
    assert error and str(lead.id) in msg and "in the app" in msg


def test_file_bundle_keeps_a_document_with_another_file_number(
    mcp_session,
    make_token,
    make_case,
    make_proc,
    make_batch,
    make_doc,
    alice,
    db_session,
):
    make_case("A-1", alice.id)
    proc = make_proc("A-1")
    old = make_proc("A-1", az=OTHER_AZ)
    batch = make_batch(alice)
    inherited = {"case_id": "inherited"}
    plain = make_doc(alice, batch, "Letter", extraction_confidence=inherited)
    copy = make_doc(alice, batch, "Old ruling", az_court=OTHER_AZ)
    gone = make_doc(alice, batch, "Gone", status=DocumentStatus.DISMISSED)
    s = mcp_session(make_token(alice, access=RW))
    error, out = s.call(
        "file_under_proceeding", proceeding_id=proc.id, batch_id=batch.id
    )
    assert not error, out
    assert (out["filed"], out["kept_own"], out["total"]) == (1, 1, 2)
    assert out["document_ids"] == [plain.id]
    db_session.expire_all()
    assert plain.proceeding_id == proc.id and copy.proceeding_id == old.id
    assert gone.proceeding_id is None
    assert plain.confirmed_at is None and copy.confirmed_at is None
    # Filing under a proceeding chooses no case.
    assert plain.extraction_confidence["case_id"] == "inherited"
    assert "case_id" not in (copy.extraction_confidence or {})
    audit = (
        db_session.query(AuditLog).filter_by(event_type=AuditEventType.MCP_WRITE).one()
    )
    assert audit.payload["document_ids"] == [plain.id]
    assert audit.payload["concerned_ids"] == [plain.id, copy.id]


@pytest.mark.parametrize("by", ["document", "batch"])
def test_file_refuses_a_proceeding_of_another_case(
    mcp_session,
    make_token,
    make_case,
    make_proc,
    make_batch,
    make_doc,
    alice,
    db_session,
    by,
):
    make_case("A-1", alice.id)
    make_case("A-2", alice.id)
    proc = make_proc("A-2")
    batch = make_batch(alice)
    doc = make_doc(alice, batch, "Letter")
    s = mcp_session(make_token(alice, access=RW))
    kwargs = {"document_id": doc.id} if by == "document" else {"batch_id": batch.id}
    msg = _assert_refused(s, db_session, batch, [doc], proceeding_id=proc.id, **kwargs)
    assert "another case" in msg


def test_file_refuses_a_dismissed_document(
    mcp_session,
    make_token,
    make_case,
    make_proc,
    make_batch,
    make_doc,
    alice,
    db_session,
):
    make_case("A-1", alice.id)
    proc = make_proc("A-1")
    batch = make_batch(alice)
    gone = make_doc(alice, batch, "Gone", status=DocumentStatus.DISMISSED)
    s = mcp_session(make_token(alice, access=RW))
    msg = _assert_refused(
        s, db_session, batch, [gone], proceeding_id=proc.id, document_id=gone.id
    )
    assert "dismissed" in msg


@pytest.mark.parametrize("by", ["document", "batch"])
def test_file_refuses_a_triage_item(
    mcp_session,
    make_token,
    make_case,
    make_proc,
    make_batch,
    make_doc,
    alice,
    db_session,
    by,
):
    make_case("A-1", alice.id)
    proc = make_proc("A-1")
    batch = make_batch(alice)
    filed = make_doc(alice, batch, "Filed")
    loose = make_doc(alice, batch, "Loose", case_id="_TRIAGE")
    s = mcp_session(make_token(alice, access=RW))
    kwargs = {"document_id": loose.id} if by == "document" else {"batch_id": batch.id}
    msg = _assert_refused(
        s, db_session, batch, [filed, loose], proceeding_id=proc.id, **kwargs
    )
    assert "assign_to_case" in msg


def test_file_refuses_to_pull_a_triage_family_member_into_the_case(
    mcp_session,
    make_token,
    make_case,
    make_proc,
    make_batch,
    make_doc,
    alice,
    db_session,
):
    make_case("A-1", alice.id)
    proc = make_proc("A-1")
    batch = make_batch(alice)
    lead = make_doc(alice, batch, "Letter")
    loose = make_doc(alice, batch, "Exhibit", case_id="_TRIAGE", parent_id=lead.id)
    s = mcp_session(make_token(alice, access=RW))
    msg = _assert_refused(
        s,
        db_session,
        batch,
        [lead, loose],
        proceeding_id=proc.id,
        document_id=lead.id,
    )
    assert "assign_to_case" in msg


@pytest.mark.parametrize("by", ["document", "batch"])
def test_file_refuses_a_document_the_user_filed(
    mcp_session,
    make_token,
    make_case,
    make_proc,
    make_batch,
    make_doc,
    alice,
    db_session,
    by,
):
    make_case("A-1", alice.id)
    mine = make_proc("A-1", az=OTHER_AZ)
    proc = make_proc("A-1")
    batch = make_batch(alice)
    other = make_doc(alice, batch, "Letter")
    chosen = make_doc(
        alice,
        batch,
        "Chosen",
        proceeding_id=mine.id,
        extraction_confidence={"proceeding_id": "user_set"},
    )
    s = mcp_session(make_token(alice, access=RW))
    kwargs = {"document_id": chosen.id} if by == "document" else {"batch_id": batch.id}
    msg = _assert_refused(
        s, db_session, batch, [other, chosen], proceeding_id=proc.id, **kwargs
    )
    assert f"document(s) {chosen.id} " in msg and "in the app" in msg


def test_file_refuses_a_read_only_token(
    mcp_session,
    make_token,
    make_case,
    make_proc,
    make_batch,
    make_doc,
    alice,
    db_session,
):
    make_case("A-1", alice.id)
    proc = make_proc("A-1")
    batch = make_batch(alice)
    doc = make_doc(alice, batch, "Letter")
    s = mcp_session(make_token(alice))
    msg = _assert_refused(
        s, db_session, batch, [doc], proceeding_id=proc.id, document_id=doc.id
    )
    assert "read-only" in msg


@pytest.mark.parametrize("by", ["document", "batch"])
def test_file_refuses_when_one_document_is_out_of_scope(
    mcp_session,
    make_token,
    make_case,
    make_proc,
    make_batch,
    make_doc,
    alice,
    db_session,
    by,
):
    make_case("A-1", alice.id)
    make_case("A-2", alice.id)
    proc = make_proc("A-1")
    batch = make_batch(alice)
    mine = make_doc(alice, batch, "Letter")
    # Inherited, so it would follow its parent and counts as concerned.
    hidden = make_doc(
        alice,
        batch,
        "Elsewhere",
        case_id="A-2",
        parent_id=mine.id,
        extraction_confidence={"case_id": "inherited"},
    )
    s = mcp_session(make_token(alice, access=RW, all_cases=False, case_ids=["A-1"]))
    kwargs = {"document_id": mine.id} if by == "document" else {"batch_id": batch.id}
    msg = _assert_refused(
        s, db_session, batch, [mine, hidden], proceeding_id=proc.id, **kwargs
    )
    assert msg.endswith(NOT_FOUND)


def test_file_refuses_a_foreign_bundle_and_ambiguous_targets(
    mcp_session, make_token, make_case, make_proc, make_batch, alice, bob
):
    make_case("A-1", alice.id)
    proc = make_proc("A-1")
    foreign = make_batch(bob)
    s = mcp_session(make_token(alice, access=RW))
    error, msg = s.call(
        "file_under_proceeding", proceeding_id=proc.id, batch_id=foreign.id
    )
    assert error and msg.endswith(NOT_FOUND)
    error, msg = s.call("file_under_proceeding", proceeding_id=proc.id)
    assert error and "exactly one" in msg


def test_file_one_document_leaves_a_member_the_user_filed(
    mcp_session,
    make_token,
    make_case,
    make_proc,
    make_batch,
    make_doc,
    alice,
    db_session,
):
    make_case("A-1", alice.id)
    mine = make_proc("A-1", az=OTHER_AZ)
    proc = make_proc("A-1")
    batch = make_batch(alice)
    lead = make_doc(alice, batch, "Letter")
    chosen = make_doc(
        alice,
        batch,
        "Chosen",
        parent_id=lead.id,
        proceeding_id=mine.id,
        extraction_confidence={"proceeding_id": "user_set"},
    )
    s = mcp_session(make_token(alice, access=RW))
    error, out = s.call(
        "file_under_proceeding", proceeding_id=proc.id, document_id=lead.id
    )
    assert not error, out
    assert out["document_ids"] == [lead.id]
    db_session.expire_all()
    assert chosen.proceeding_id == mine.id
    assert chosen.extraction_confidence["proceeding_id"] == "user_set"
