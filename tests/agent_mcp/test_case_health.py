"""MCP check_case: filing, processing and cost problems of a case in one call."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import event

from app.models.database import (
    CostSignal,
    Document,
    DocumentPipelineStage,
    IngestBatch,
    LegalCost,
    Proceeding,
)
from app.models.enums import (
    CostCategory,
    CostSignalType,
    DocumentStatus,
    DocumentType,
    IngestBatchSourceType,
    PipelineState,
    ProceedingCourtLevel,
    ProceedingStatus,
)
from app.services.case_health_service import CHECKS

_NOW = datetime(2026, 3, 20, 10, 0, tzinfo=UTC)


@pytest.fixture
def case(make_case, alice):
    return make_case("A-1", alice.id)


@pytest.fixture
def add(db_session):
    def _add(row):
        db_session.add(row)
        db_session.commit()
        return row

    return _add


@pytest.fixture
def make_doc(add, alice, case):
    def _make(title, **kw):
        kw.setdefault("case_id", case.id)
        kw.setdefault("pipeline_state", PipelineState.COMPLETED)
        return add(Document(title=title, owner_id=alice.id, **kw))

    return _make


@pytest.fixture
def make_batch(add, alice, case):
    def _make(source=IngestBatchSourceType.EMAIL, received=_NOW):
        return add(
            IngestBatch(
                owner_id=alice.id,
                case_id=case.id,
                source_type=source,
                received_at=received,
            )
        )

    return _make


@pytest.fixture
def make_proceeding(add, case):
    def _make(az="3 F 1/26"):
        return add(
            Proceeding(
                case_id=case.id,
                court_name=f"Court {az}",
                court_level=ProceedingCourtLevel.AG,
                az_court=az,
                status=ProceedingStatus.ACTIVE,
            )
        )

    return _make


@pytest.fixture
def make_cost(add, case):
    def _make(title, gross=100.0, category=CostCategory.GERICHTSKOSTEN, **kw):
        kw.setdefault("case_id", case.id)
        return add(
            LegalCost(
                title=title,
                category=category,
                amount_net=gross,
                amount_gross=gross,
                **kw,
            )
        )

    return _make


@pytest.fixture
def check(mcp_session, make_token, alice):
    def _check(secret=None, case_id="A-1"):
        session = mcp_session(secret or make_token(alice))
        error, out = session.call("check_case", case_id=case_id)
        assert not error, out
        return {c["check"]: c for c in out["checks"]}

    return _check


def _titles(check):
    return [i["title"] for i in check["items"]]


def test_a_clean_case_lists_every_check_with_zero(
    make_token, mcp_session, make_doc, alice
):
    make_doc("clean")
    session = mcp_session(make_token(alice))
    error, out = session.call("check_case", case_id="A-1")
    assert not error, out
    assert "hints to verify" in out["note"]
    assert [c["check"] for c in out["checks"]] == list(CHECKS)
    for c in out["checks"]:
        assert (c["count"], c["items"], c["truncated"]) == (0, [], False), c
        assert c["explanation"]


def test_processing_checks(make_doc, check):
    make_doc("done")
    failed = make_doc("failed", pipeline_state=PipelineState.FAILED)
    make_doc("partial", pipeline_state=PipelineState.PARTIAL)
    make_doc("held", held_for_split_at=_NOW)
    make_doc(
        "dismissed",
        pipeline_state=PipelineState.FAILED,
        held_for_split_at=_NOW,
        status=DocumentStatus.DISMISSED,
    )
    out = check()
    assert _titles(out["failed_stages"]) == ["failed"]
    assert out["failed_stages"]["items"][0] == {
        "title": "failed",
        "document_id": failed.id,
        "cost_id": None,
        "cost_signal_id": None,
    }
    assert _titles(out["unprocessed"]) == ["partial"]
    assert _titles(out["held_for_split"]) == ["held"]


def test_no_proceeding_is_the_review_reason(make_doc, check):
    make_doc("flagged", review_reasons=["missing_proceeding"])
    # Without a proceeding, but the pipeline did not raise the reason.
    make_doc("out of court", review_reasons=["missing_sender"])
    assert _titles(check()["no_proceeding"]) == ["flagged"]


def test_az_conflict(make_doc, make_batch, check):
    bundle, other = make_batch(), make_batch()
    make_doc("two", az_court="2 F 2022/23", ingest_batch_id=bundle.id)
    make_doc("three", az_court="3 F 2022/23", ingest_batch_id=bundle.id)
    make_doc("other year", az_court="3 F 2022/24", ingest_batch_id=bundle.id)
    make_doc("other bundle", az_court="4 F 2022/23", ingest_batch_id=other.id)
    assert _titles(check()["az_conflict"]) == ["two", "three"]


def test_issued_date_suspect(make_doc, make_batch, check):
    mail = make_batch()
    make_doc("after arrival", issued_date=datetime(2026, 4, 1), ingest_batch_id=mail.id)
    make_doc(
        "the day after", issued_date=datetime(2026, 3, 21), ingest_batch_id=mail.id
    )
    scan = make_batch(IngestBatchSourceType.SCAN)
    cover = make_doc(
        "cover", issued_date=datetime(2026, 3, 19), ingest_batch_id=scan.id
    )
    # A scan: only the cover letter says how old the bundle is.
    make_doc(
        "stale enclosure",
        issued_date=datetime(2016, 1, 5),
        ingest_batch_id=scan.id,
        parent_id=cover.id,
    )
    make_doc("old scan", issued_date=datetime(2016, 1, 5), ingest_batch_id=scan.id)
    assert _titles(check()["issued_date_suspect"]) == [
        "after arrival",
        "stale enclosure",
    ]


def test_ocr_problems(make_doc, check):
    make_doc("failed page", meta={"page_failures": [2]})
    make_doc("unverified page", meta={"ocr_unverified_pages": [1]})
    make_doc(
        "read and acknowledged",
        meta={"page_failures": [], "ocr_unverified_acknowledged": [1]},
    )
    make_doc("no meta")
    assert _titles(check()["ocr_problems"]) == ["failed page", "unverified page"]


def test_possible_duplicate_costs(make_doc, make_cost, check):
    first, second = make_doc("first"), make_doc("second")

    def pair(name, gross, a, b, **second_kw):
        make_cost(f"{name} a", gross, source_document_id=a)
        make_cost(
            f"{name} b",
            second_kw.pop("gross2", gross),
            source_document_id=b,
            **second_kw,
        )

    pair("twice", 100.0, first.id, second.id)
    pair(
        "other category",
        200.0,
        first.id,
        second.id,
        category=CostCategory.SACHVERSTAENDIGER,
    )
    pair("one cent apart", 300.0, first.id, second.id, gross2=300.01)
    pair("same document", 400.0, first.id, first.id)
    pair("by hand", 500.0, first.id, None)
    pair("removed", 600.0, first.id, second.id, dismissed_at=_NOW)
    found = check()["possible_duplicate_costs"]
    assert _titles(found) == ["twice a", "twice b"]
    assert [i["document_id"] for i in found["items"]] == [first.id, second.id]
    assert all(i["cost_id"] for i in found["items"])


def test_invoice_without_cost(add, make_doc, make_cost, check):
    def invoice(title, status="completed", **kw):
        kw.setdefault("document_type", DocumentType.INVOICE)
        doc = make_doc(title, **kw)
        add(DocumentPipelineStage(document_id=doc.id, stage="enrich", status=status))
        return doc

    invoice("unbooked")
    invoice("not enriched", status="failed")
    invoice("a letter", document_type=DocumentType.CORRESPONDENCE)
    make_cost("booked", source_document_id=invoice("booked").id)
    make_cost(
        "removed",
        source_document_id=invoice("removed by the user").id,
        dismissed_at=_NOW,
    )
    assert _titles(check()["invoice_without_cost"]) == ["unbooked"]


def test_cost_outside_proceeding(add, make_doc, make_cost, make_proceeding, check):
    here, there = make_proceeding(), make_proceeding("4 F 2/26")
    doc = make_doc("ruling", proceeding_id=here.id)

    def cost(title, proceeding_id, auto=True, **kw):
        return make_cost(
            title,
            proceeding_id=proceeding_id,
            source_document_id=doc.id,
            auto_created=auto,
            **kw,
        )

    cost("aligned", here.id)
    cost("by hand", there.id, auto=False)
    cost("removed", there.id, dismissed_at=_NOW)
    other = cost("elsewhere", there.id)
    nowhere = cost("nowhere", None)

    def signal(signal_type, proceeding_id):
        return add(
            CostSignal(
                case_id="A-1",
                source_document_id=doc.id,
                signal_type=signal_type,
                proceeding_id=proceeding_id,
            )
        )

    signal(CostSignalType.STREITWERT, here.id)
    stray = signal(CostSignalType.COST_RULING, there.id)
    items = check()["cost_outside_proceeding"]["items"]
    assert [(i["cost_id"], i["cost_signal_id"]) for i in items] == [
        (other.id, None),
        (nowhere.id, None),
        (None, stray.id),
    ]


def test_more_than_25_hits_are_truncated(db_session, alice, case, check):
    db_session.add_all(
        [
            Document(
                title=f"d{i:02}",
                owner_id=alice.id,
                case_id=case.id,
                pipeline_state=PipelineState.FAILED,
            )
            for i in range(26)
        ]
    )
    db_session.commit()
    found = check()["failed_stages"]
    assert (found["count"], len(found["items"]), found["truncated"]) == (26, 25, True)


def test_a_case_outside_the_token_is_refused(
    mcp_session, make_token, make_case, case, alice
):
    make_case("A-2", alice.id)
    session = mcp_session(make_token(alice, all_cases=False, case_ids=["A-1"]))
    error, message = session.call("check_case", case_id="A-2")
    assert error and "outside this token's scope" in message


def test_a_source_document_outside_the_token_is_not_named(
    make_token, make_case, make_doc, make_cost, make_proceeding, check, alice
):
    make_case("A-2", alice.id)
    proc = make_proceeding()
    mine = make_doc("mine")
    hidden = make_doc("hidden", case_id="A-2")
    for doc in (mine, hidden):
        make_cost(
            f"from {doc.title}",
            source_document_id=doc.id,
            proceeding_id=proc.id,
            auto_created=True,
        )
    out = check(make_token(alice, all_cases=False, case_ids=["A-1"]))
    duplicates = out["possible_duplicate_costs"]["items"]
    assert [i["document_id"] for i in duplicates] == [mine.id, None]
    assert _titles(out["cost_outside_proceeding"]) == ["from mine"]


def test_query_count_does_not_grow_with_the_documents(
    db_session, mcp_session, make_token, make_case, alice
):
    def seed(case_id, count):
        for n in range(count):
            batch = IngestBatch(
                owner_id=alice.id,
                case_id=case_id,
                source_type=IngestBatchSourceType.EMAIL,
                received_at=_NOW,
            )
            db_session.add(batch)
            db_session.flush()
            common = {
                "owner_id": alice.id,
                "case_id": case_id,
                "ingest_batch_id": batch.id,
                "issued_date": datetime(2026, 3, 19),
                "document_type": DocumentType.INVOICE,
            }
            # The parent sits outside the case, so it needs its own lookup.
            lead = Document(title=f"lead {n}", **{**common, "case_id": "X-1"})
            db_session.add(lead)
            db_session.flush()
            for az in ("2 F 2022/23", "3 F 2022/23"):
                doc = Document(title=az, parent_id=lead.id, az_court=az, **common)
                db_session.add(doc)
                db_session.flush()
                db_session.add_all(
                    [
                        DocumentPipelineStage(
                            document_id=doc.id, stage="enrich", status="completed"
                        ),
                        LegalCost(
                            case_id=case_id,
                            title=az,
                            category=CostCategory.GERICHTSKOSTEN,
                            amount_net=1.0,
                            amount_gross=1.0,
                            auto_created=True,
                            source_document_id=doc.id,
                        ),
                    ]
                )
        db_session.commit()

    for case_id in ("A-1", "A-2", "X-1"):
        make_case(case_id, alice.id)
    seed("A-1", 2)
    seed("A-2", 12)
    session = mcp_session(make_token(alice))
    statements: list[str] = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    def queries(case_id):
        statements.clear()
        error, out = session.call("check_case", case_id=case_id)
        assert not error, out
        return len(statements), {c["check"]: c["count"] for c in out["checks"]}

    bind = db_session.get_bind()
    event.listen(bind, "before_cursor_execute", count)
    try:
        # The token's first call also records its use.
        queries("A-1")
        small, small_counts = queries("A-1")
        big, big_counts = queries("A-2")
    finally:
        event.remove(bind, "before_cursor_execute", count)
    assert (small_counts["az_conflict"], big_counts["az_conflict"]) == (4, 24)
    assert small == big
