"""MCP list_document_status: the filing and processing state of a whole case."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import event

from app.models.database import (
    BatchSubGroup,
    Document,
    DocumentPipelineStage,
    IngestBatch,
    Proceeding,
)
from app.models.enums import (
    DocumentRole,
    DocumentStatus,
    DocumentType,
    IngestBatchSourceType,
    OriginatorType,
    PipelineState,
    ProceedingCourtLevel,
    ProceedingStatus,
)
from app.services.timezone_service import invalidate, set_timezone

_NOW = datetime(2026, 3, 20, 10, 0, tzinfo=UTC)


def _batch(owner, case_id="A-1"):
    return IngestBatch(
        owner_id=owner.id, case_id=case_id, source_type=IngestBatchSourceType.EMAIL
    )


@pytest.fixture(autouse=True)
def _fresh_timezone():
    invalidate()
    yield
    invalidate()


@pytest.fixture
def make_doc(db_session, alice):
    def _make(title, *, case_id="A-1", day=1, **kw):
        doc = Document(
            title=title,
            owner_id=alice.id,
            case_id=case_id,
            issued_date=None if day is None else datetime(2026, 3, day, tzinfo=UTC),
            content=f"text of {title}",
            **kw,
        )
        db_session.add(doc)
        db_session.commit()
        return doc

    return _make


@pytest.fixture
def make_proceeding(db_session):
    def _make(case_id="A-1", az="3 F 1/26", level=ProceedingCourtLevel.AG):
        proc = Proceeding(
            case_id=case_id,
            court_name=f"Court {az}",
            court_level=level,
            az_court=az,
            status=ProceedingStatus.ACTIVE,
        )
        db_session.add(proc)
        db_session.commit()
        return proc

    return _make


def _ok(session, tool="list_document_status", **args):
    args.setdefault("case_id", "A-1")
    error, out = session.call(tool, **args)
    assert not error, out
    return out


def _titles(out):
    return [d["title"] for d in out["documents"]]


def test_all_fields_for_a_relay_with_an_enclosure(
    db_session, mcp_session, make_token, make_case, make_doc, make_proceeding, alice
):
    make_case("A-1", alice.id)
    proc = make_proceeding()
    batch = _batch(alice)
    db_session.add(batch)
    db_session.commit()
    cover = make_doc(
        "cover",
        day=1,
        ingest_batch_id=batch.id,
        proceeding_id=proc.id,
        court_relay=True,
        document_type=DocumentType.RELAY,
        originator_type=OriginatorType.COURT,
        role=DocumentRole.COVER_LETTER,
        az_court="3 F 1/26",
        internal_id="8124-25",
        confirmed_at=_NOW,
        pipeline_state=PipelineState.COMPLETED,
    )
    enclosure = make_doc(
        "enclosure",
        day=2,
        ingest_batch_id=batch.id,
        proceeding_id=proc.id,
        parent_id=cover.id,
        role=DocumentRole.ENCLOSURE,
        originator_type=OriginatorType.OPPOSING,
        pipeline_state=PipelineState.FAILED,
        held_for_split_at=_NOW,
        review_reasons=["ocr_pages_failed"],
    )
    db_session.add_all(
        [
            DocumentPipelineStage(
                document_id=enclosure.id, stage=stage, status="failed", error="boom"
            )
            for stage in ("enrich", "metadata")
        ]
    )
    db_session.commit()
    out = _ok(mcp_session(make_token(alice)))
    assert out["total"] == 2
    assert out["next_cursor"] is None
    brief = {"id": proc.id, "az_court": "3 F 1/26"}
    assert out["documents"] == [
        {
            "document_id": cover.id,
            "title": "cover",
            "date": "2026-03-01",
            "batch_id": batch.id,
            "role": "cover_letter",
            "document_type": "relay",
            "originator_type": "court",
            "court_relay": True,
            "reference": "8124-25",
            "az_court": "3 F 1/26",
            "proceeding": brief,
            "proceeding_source": "own",
            "parent_id": None,
            "processing_state": "completed",
            "failed_stages": [],
            "held_for_split": False,
            "confirmed": True,
            "review_reasons": [],
        },
        {
            "document_id": enclosure.id,
            "title": "enclosure",
            "date": "2026-03-02",
            "batch_id": batch.id,
            "role": "enclosure",
            "document_type": None,
            "originator_type": "opposing",
            "court_relay": False,
            "reference": None,
            "az_court": None,
            "proceeding": brief,
            "proceeding_source": "relay",
            "parent_id": cover.id,
            "processing_state": "failed",
            # pipeline order, not insertion order
            "failed_stages": ["metadata", "enrich"],
            "held_for_split": True,
            "confirmed": False,
            "review_reasons": ["ocr_pages_failed"],
        },
    ]


def test_each_filter(
    mcp_session, make_token, make_case, make_doc, make_proceeding, alice
):
    make_case("A-1", alice.id)
    proc = make_proceeding()
    other = make_proceeding(az="4 U 2/26", level=ProceedingCourtLevel.OLG)
    done = {
        "proceeding_id": proc.id,
        "pipeline_state": PipelineState.COMPLETED,
        "confirmed_at": _NOW,
    }
    make_doc("clean", day=1, **done)
    make_doc("loose", day=2, **{**done, "proceeding_id": None})
    make_doc("failed", day=3, **{**done, "pipeline_state": PipelineState.FAILED})
    make_doc("pending", day=4, **{**done, "pipeline_state": PipelineState.PENDING})
    make_doc("running", day=5, **{**done, "pipeline_state": PipelineState.RUNNING})
    make_doc("partial", day=6, **{**done, "pipeline_state": PipelineState.PARTIAL})
    make_doc("held", day=7, **done, held_for_split_at=_NOW)
    make_doc("open", day=8, **{**done, "confirmed_at": None})
    make_doc("appeal", day=9, **{**done, "proceeding_id": other.id})
    s = mcp_session(make_token(alice))
    for name, expected in {
        "no_proceeding": ["loose"],
        "failed": ["failed"],
        "unprocessed": ["pending", "running", "partial"],
        "held": ["held"],
        "unconfirmed": ["open"],
    }.items():
        out = _ok(s, filter=name)
        assert (_titles(out), out["total"]) == (expected, len(expected)), name
    out = _ok(s, proceeding_id=other.id)
    assert (_titles(out), out["total"]) == (["appeal"], 1)
    assert _ok(s, filter="failed", proceeding_id=other.id)["total"] == 0


def test_paging_is_stable_by_date_then_id(
    mcp_session, make_token, make_case, make_doc, alice
):
    make_case("A-1", alice.id)
    make_doc("undated", day=None)
    make_doc("late", day=9)
    make_doc("tie-1", day=5)
    make_doc("tie-2", day=5)
    make_doc("received", day=None, received_date=datetime(2026, 3, 2, tzinfo=UTC))
    s = mcp_session(make_token(alice))
    titles, cursor, pages = [], None, 0
    while True:
        out = _ok(s, limit=2, cursor=cursor)
        assert out["total"] == 5
        titles += _titles(out)
        cursor, pages = out["next_cursor"], pages + 1
        if cursor is None:
            break
    assert pages == 3
    assert titles == ["received", "tie-1", "tie-2", "late", "undated"]
    assert s.call("list_document_status", case_id="A-1", cursor="garbage")[0]


def test_order_follows_the_printed_date_not_the_stored_instant(
    db_session, mcp_session, make_token, make_case, make_doc, alice
):
    make_case("A-1", alice.id)
    set_timezone("Europe/Berlin", db_session)
    db_session.commit()
    # A printed calendar date, and two instants that are already the next day
    # (or still that day) in Berlin.
    make_doc("printed", day=2)
    make_doc("late evening", day=None, received_date=datetime(2026, 3, 1, 23, 30))
    make_doc("day before", day=None, received_date=datetime(2026, 3, 1, 12, 0))
    out = _ok(mcp_session(make_token(alice)))
    assert [(d["title"], d["date"]) for d in out["documents"]] == [
        ("day before", "2026-03-01"),
        ("printed", "2026-03-02"),
        ("late evening", "2026-03-02"),
    ]


def test_limit_is_capped_at_200(db_session, mcp_session, make_token, make_case, alice):
    make_case("A-1", alice.id)
    db_session.add_all(
        [Document(title=f"d{i}", owner_id=alice.id, case_id="A-1") for i in range(201)]
    )
    db_session.commit()
    out = _ok(mcp_session(make_token(alice)), limit=1000)
    assert (len(out["documents"]), out["total"]) == (200, 201)
    assert out["next_cursor"]


def test_invalid_filter_names_the_valid_ones(mcp_session, make_token, make_case, alice):
    make_case("A-1", alice.id)
    error, message = mcp_session(make_token(alice)).call(
        "list_document_status", case_id="A-1", filter="bogus"
    )
    assert error
    for name in ("no_proceeding", "failed", "unprocessed", "held", "unconfirmed"):
        assert name in message


def test_a_case_outside_the_token_is_not_found(
    mcp_session, make_token, make_case, make_doc, alice
):
    make_case("A-1", alice.id)
    make_case("A-2", alice.id)
    make_doc("secret", case_id="A-2")
    s = mcp_session(make_token(alice, all_cases=False, case_ids=["A-1"]))
    error, message = s.call("list_document_status", case_id="A-2")
    assert error and "outside this token's scope" in message


def test_proceeding_source_and_parent_match_get_document(
    db_session, mcp_session, make_token, make_case, make_doc, make_proceeding, alice
):
    """Every source, a sub-group, and relatives a scoped token cannot read."""
    make_case("A-1", alice.id)
    make_case("A-2", alice.id)
    proc = make_proceeding()
    filed = {"proceeding_id": proc.id}
    own = make_doc("own", az_court="3 F 1/26", **filed)
    make_doc("user", extraction_confidence={"proceeding_id": "user_set"}, **filed)
    make_doc("unknown", **filed)
    make_doc("none")
    make_doc("kin", parent_id=own.id, **filed)

    # A relay and a sibling in another case: unreadable to the scoped token.
    hidden_relay = make_doc("hidden relay", case_id="A-2", court_relay=True, **filed)
    make_doc("under hidden relay", parent_id=hidden_relay.id, **filed)
    bare = make_doc("bare head")
    make_doc("under bare head", parent_id=bare.id, **filed)
    make_doc("hidden sibling", case_id="A-2", parent_id=bare.id, **filed)
    relay = make_doc("relay", court_relay=True, **filed)
    child = make_doc("child", parent_id=relay.id, **filed)
    make_doc("grandchild", parent_id=child.id, **filed)

    batch = _batch(alice)
    db_session.add(batch)
    db_session.commit()
    group = BatchSubGroup(batch_id=batch.id)
    db_session.add(group)
    db_session.commit()
    head = make_doc("group head", sub_group_id=group.id, court_relay=True, **filed)
    make_doc("group member", sub_group_id=group.id, parent_id=head.id, **filed)
    make_doc("group sibling", sub_group_id=group.id, **filed)

    # A dismissed relative explains nothing and is not listed.
    alone = make_doc("dismissed kin only", **filed)
    make_doc("dismissed", parent_id=alone.id, status=DocumentStatus.DISMISSED, **filed)

    sources = {}
    for label, secret in (
        ("all", make_token(alice)),
        ("scoped", make_token(alice, all_cases=False, case_ids=["A-1"])),
    ):
        s = mcp_session(secret)
        rows = _ok(s)["documents"]
        for row in rows:
            doc = _ok_document(s, row["document_id"])
            assert row["proceeding_source"] == doc["family"]["proceeding_source"], (
                label,
                row["title"],
            )
            parent = doc["family"]["parent"]
            assert row["parent_id"] == (parent["document_id"] if parent else None)
            assert row["proceeding"] == doc["proceeding"]
        sources[label] = {r["title"]: r["proceeding_source"] for r in rows}
        parents = {r["title"]: r["parent_id"] for r in rows}
        assert parents["under hidden relay"] == (
            hidden_relay.id if label == "all" else None
        )

    assert sources["all"]["own"] == "own"
    assert sources["all"]["user"] == "user"
    assert sources["all"]["unknown"] == "unknown"
    assert sources["all"]["none"] is None
    assert sources["all"]["kin"] == "inherited"
    assert sources["all"]["grandchild"] == "relay"
    assert sources["all"]["group sibling"] == "relay"
    assert sources["all"]["under hidden relay"] == "relay"
    assert sources["scoped"]["under hidden relay"] is None
    assert sources["all"]["under bare head"] == "inherited"
    assert sources["scoped"]["under bare head"] is None
    assert sources["all"]["dismissed kin only"] == "unknown"
    assert "dismissed" not in sources["all"]


def _ok_document(session, document_id):
    error, out = session.call("get_document", document_id=document_id)
    assert not error, out
    return out


def _seed_families(db_session, owner, case_id, count):
    """``count`` documents: relays with an enclosure and grandchild, sub-groups,
    and one proceeding and batch per family, so nothing is shared."""
    for n in range(count // 5):
        proc = Proceeding(
            case_id=case_id,
            court_name=f"Court {n}",
            court_level=ProceedingCourtLevel.AG,
            az_court=f"{n} F 1/26",
            status=ProceedingStatus.ACTIVE,
        )
        batch = _batch(owner, case_id)
        db_session.add_all([proc, batch])
        db_session.flush()
        group = BatchSubGroup(batch_id=batch.id)
        db_session.add(group)
        db_session.flush()

        def add(title, batch=batch, proc=proc, **kw):
            doc = Document(
                title=title,
                owner_id=owner.id,
                case_id=case_id,
                ingest_batch_id=batch.id,
                proceeding_id=proc.id,
                extraction_confidence={"case_id": "inherited"},
                **kw,
            )
            db_session.add(doc)
            db_session.flush()
            db_session.add(
                DocumentPipelineStage(
                    document_id=doc.id, stage="enrich", status="failed"
                )
            )
            return doc

        relay = add(f"relay {n}", court_relay=True)
        child = add(f"child {n}", parent_id=relay.id)
        add(f"grandchild {n}", parent_id=child.id)
        add(f"grouped {n}", sub_group_id=group.id)
        # A parent that is neither listed nor part of the sub-group.
        gone = Document(
            title=f"dismissed {n}",
            owner_id=owner.id,
            case_id=case_id,
            status=DocumentStatus.DISMISSED,
        )
        db_session.add(gone)
        db_session.flush()
        add(f"orphan {n}", sub_group_id=group.id, parent_id=gone.id)
    db_session.commit()


def test_query_count_does_not_grow_with_the_rows(
    db_session, mcp_session, make_token, make_case, alice
):
    make_case("A-1", alice.id)
    make_case("A-2", alice.id)
    _seed_families(db_session, alice, "A-1", 5)
    _seed_families(db_session, alice, "A-2", 50)
    s = mcp_session(make_token(alice, all_cases=False, case_ids=["A-1", "A-2"]))
    engine = db_session.get_bind()

    def count(case_id):
        statements: list[str] = []

        def record(conn, cursor, statement, *args):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            out = _ok(s, case_id=case_id)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        return len(out["documents"]), len(statements)

    _ok(s)  # the token's first use writes its last-used stamp
    small, small_queries = count("A-1")
    large, large_queries = count("A-2")
    assert (small, large) == (5, 50)
    assert small_queries == large_queries
