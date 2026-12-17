"""Splitting a court packet: a covering letter, what it forwards, their attachments.

Driven through both confirm endpoints (a scanned batch and an existing PDF document).
"""

from datetime import datetime

import pytest

from app.models.database import (
    Document,
    DocumentRelationship,
    IngestBatch,
    Proceeding,
    User,
)
from app.models.enums import (
    DocumentRole,
    IngestBatchSourceType,
    IngestBatchStatus,
    OriginatorType,
    ProceedingCourtLevel,
    ProceedingStatus,
    RelationshipType,
)
from app.services import family_context
from app.services.pipeline_status import initialize

PAGES = 5
NEW_AZ = "3 F 100/26"
OLD_AZ = "3 F 200/23"

# Court letter | forwarded p2 | its attachment p3 | forwarded p4 (+ p5)
PACKET = [(1, "forwarded"), (2, "attachment"), (3, "forwarded")]


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setattr("app.tasks.dispatch.dispatch_task", lambda *a, **kw: None)
    return TestClient(app, raise_server_exceptions=False)


def _pdf(path):
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument.new()
    for _ in range(PAGES):
        pdf.new_page(200, 300)
    pdf.save(str(path))
    pdf.close()


def _owner(db) -> int:
    return db.query(User).filter_by(email="admin@localhost").one().id


def _split_scan(db, tmp_path, client, cuts, discard=()):
    pdf = tmp_path / "original.pdf"
    _pdf(pdf)
    batch = IngestBatch(
        owner_id=_owner(db),
        source_type=IngestBatchSourceType.SCAN,
        subject="packet.pdf",
        raw_source_path=str(pdf),
        status=IngestBatchStatus.AWAITING_SLICING,
        meta={"slicing": {"status": "ready", "page_count": PAGES}},
    )
    db.add(batch)
    db.commit()
    return batch.id, _confirm(client, f"/api/v1/slicing/{batch.id}", cuts, discard)


def _split_document(db, tmp_path, client, cuts, discard=()):
    batch = IngestBatch(
        owner_id=_owner(db),
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
    )
    db.add(batch)
    db.flush()
    pdf = tmp_path / f"{batch.id}_packet.pdf"
    _pdf(pdf)
    source = Document(
        title="Packet",
        owner_id=batch.owner_id,
        case_id="_TRIAGE",
        ingest_batch_id=batch.id,
        file_path=str(pdf),
        original_filename="packet.pdf",
        page_count=PAGES,
        meta={"slicing": {"status": "ready", "page_count": PAGES}},
    )
    db.add(source)
    db.flush()
    initialize(source, batched=True, db=db)
    db.commit()
    url = f"/api/v1/slicing/documents/{source.id}"
    return batch.id, _confirm(client, url, cuts, discard)


SPLITS = pytest.mark.parametrize(
    "split", [_split_scan, _split_document], ids=["scan", "document"]
)


def _confirm(client, url, cuts, discard):
    resp = client.post(
        f"{url}/confirm",
        json={
            "cuts": [{"page": p, "kind": k} for p, k in cuts],
            "discard": list(discard),
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["document_ids"]


def _load(db, ids):
    db.expire_all()
    return [db.get(Document, i) for i in ids]


def _edges(db):
    return {
        (e.from_document_id, e.to_document_id)
        for e in db.query(DocumentRelationship).filter_by(
            relationship_type=RelationshipType.ENCLOSES
        )
    }


@pytest.mark.unit
@SPLITS
def test_a_court_packet_keeps_three_levels(db_session, tmp_path, client, split):
    batch_id, ids = split(db_session, tmp_path, client, PACKET)
    court, first, annex, second = _load(db_session, ids)

    assert [d.role for d in (court, first, annex, second)] == [
        DocumentRole.COVER_LETTER,
        DocumentRole.ENCLOSURE,
        DocumentRole.ENCLOSURE,
        DocumentRole.ENCLOSURE,
    ]
    assert [d.parent_id for d in (court, first, annex, second)] == [
        None,
        court.id,
        first.id,
        court.id,
    ]
    assert _edges(db_session) == {
        (court.id, first.id),
        (first.id, annex.id),
        (court.id, second.id),
    }
    assert court.sub_group_id is not None
    assert {d.sub_group_id for d in (first, annex, second)} == {court.sub_group_id}

    # The triage bundle tree shows the depth, in page order.
    bundle = client.get(f"/api/v1/triage/bundles/{batch_id}").json()
    (group,) = bundle["sub_groups"]
    depth = {d["id"]: d["depth"] for d in bundle["documents"]}
    assert [(i, depth[i]) for i in group["doc_ids"]] == [
        (court.id, 0),
        (first.id, 1),
        (annex.id, 2),
        (second.id, 1),
    ]


@pytest.mark.unit
@SPLITS
def test_letters_and_attachments_alone_are_unchanged(
    db_session, tmp_path, client, split
):
    cuts = [(1, "attachment"), (2, "letter"), (3, "attachment")]
    _, ids = split(db_session, tmp_path, client, cuts)
    first, a1, second, a2 = _load(db_session, ids)

    assert [d.parent_id for d in (first, a1, second, a2)] == [
        None,
        first.id,
        None,
        second.id,
    ]
    assert [d.role for d in (first, second)] == [DocumentRole.COVER_LETTER] * 2
    assert _edges(db_session) == {(first.id, a1.id), (second.id, a2.id)}


@pytest.mark.unit
@SPLITS
def test_a_discarded_covering_part_carries_its_kind_on(
    db_session, tmp_path, client, split
):
    # p2 (forwarded) is dropped: its attachment becomes the forwarded letter.
    # p4 (a new letter) is dropped: the forwarded part after it opens a bundle.
    cuts = [(1, "forwarded"), (2, "attachment"), (3, "letter"), (4, "forwarded")]
    _, ids = split(db_session, tmp_path, client, cuts, discard=(2, 4))
    court, moved, opener = _load(db_session, ids)

    assert moved.parent_id == court.id
    assert opener.parent_id is None and opener.role == DocumentRole.STANDALONE
    assert _edges(db_session) == {(court.id, moved.id)}


@pytest.mark.unit
@SPLITS
def test_the_relay_governs_the_forwarded_letter_and_its_annex_is_an_exhibit(
    db_session, tmp_path, client, sample_case, split
):
    _, ids = split(db_session, tmp_path, client, PACKET)
    court, first, annex, second = _load(db_session, ids)

    def proceeding(az):
        proc = Proceeding(
            case_id=sample_case.id,
            court_name="AG",
            court_level=ProceedingCourtLevel.AG,
            az_court=az,
            status=ProceedingStatus.ACTIVE,
            ingest_date=datetime(2026, 1, 1),
        )
        db_session.add(proc)
        db_session.flush()
        return proc

    live, _old = proceeding(NEW_AZ), proceeding(OLD_AZ)
    court.case_id, court.proceeding_id = sample_case.id, live.id
    court.court_relay = True
    court.originator_type = OriginatorType.COURT
    first.originator_type = OriginatorType.OPPOSING
    second.az_court = OLD_AZ
    db_session.flush()

    family_context.propagate(db_session, court)

    assert second.proceeding_id == live.id
    assert second.az_court == OLD_AZ
    assert family_context.is_exhibit(annex)
    assert not family_context.is_exhibit(first)
