"""Rows derived from a document follow it when its proceeding changes."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.database import (
    ActionItem,
    Case,
    CostSignal,
    Document,
    LegalCost,
    Proceeding,
    User,
)
from app.models.enums import (
    ActionItemStatus,
    ActionItemType,
    CaseStatus,
    CostCategory,
    CostSignalType,
    CostStatus,
    DocumentRole,
    Jurisdiction,
    OriginatorType,
    ProceedingCourtLevel,
    ProceedingStatus,
)
from app.services.proceeding_rematch import rematch_proceeding

client = TestClient(app)


@pytest.fixture
def filed(db_session):
    admin = db_session.query(User).filter_by(email="admin@localhost").one()
    case = Case(
        id="FOLLOW-001",
        title="Follow",
        status=CaseStatus.DISCOVERY,
        jurisdiction=Jurisdiction.DE,
        owner_id=admin.id,
    )
    db_session.add(case)
    db_session.flush()
    p1 = Proceeding(
        case_id=case.id,
        court_name="AG Hamburg",
        court_level=ProceedingCourtLevel.AG,
        az_court="3 F 1/26",
        status=ProceedingStatus.ACTIVE,
    )
    p2 = Proceeding(
        case_id=case.id,
        court_name="OLG Hamburg",
        court_level=ProceedingCourtLevel.OLG,
        az_court="2 UF 9/26",
        status=ProceedingStatus.ACTIVE,
    )
    db_session.add_all([p1, p2])
    db_session.flush()
    doc = Document(
        title="Streitwertbeschluss",
        content="Der Streitwert wird auf 5000 EUR festgesetzt.",
        case_id=case.id,
        proceeding_id=None,
        owner_id=admin.id,
        originator_type=OriginatorType.COURT,
        role=DocumentRole.STANDALONE,
        issued_date=datetime(2026, 1, 10, tzinfo=UTC),
        ingest_date=datetime(2026, 1, 11, tzinfo=UTC),
    )
    db_session.add(doc)
    db_session.flush()
    signal = CostSignal(
        case_id=case.id,
        proceeding_id=None,
        source_document_id=doc.id,
        signal_type=CostSignalType.STREITWERT,
        amount=5000.0,
        issued_at=datetime(2026, 1, 10, tzinfo=UTC),
    )
    db_session.add(signal)
    db_session.commit()
    return {"case": case, "p1": p1, "p2": p2, "doc": doc, "signal": signal}


def _cost(db, case, doc, proc, *, auto):
    row = LegalCost(
        case_id=case.id,
        proceeding_id=proc,
        source_document_id=doc.id,
        category=CostCategory.ANWALTSKOSTEN,
        status=CostStatus.OFFEN,
        title="Rechnung",
        amount_net=100.0,
        vat_rate=0.19,
        amount_gross=119.0,
        auto_created=auto,
    )
    db.add(row)
    return row


def _item(db, case, doc, proc):
    item = ActionItem(
        case_id=case.id,
        proceeding_id=proc,
        source_document_id=doc.id,
        title="Frist",
        due_date=datetime(2026, 3, 1, tzinfo=UTC),
        action_type=ActionItemType.DEADLINE,
        status=ActionItemStatus.OPEN,
    )
    db.add(item)
    return item


@pytest.mark.integration
def test_assigning_a_proceeding_moves_the_streitwert_to_the_financials(
    db_session, filed
):
    p1, doc = filed["p1"], filed["doc"]
    resp = client.post(
        "/api/v1/triage/confirm",
        json={
            "doc_id": doc.id,
            "action": "assign_case",
            "case_id": "FOLLOW-001",
            "proceeding_id": p1.id,
        },
    )
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(CostSignal, filed["signal"].id).proceeding_id == p1.id

    fin = client.get("/api/v1/cases/FOLLOW-001/financials")
    assert fin.status_code == 200, fin.text
    inst = next(i for i in fin.json()["instances"] if i["court_name"] == "AG Hamburg")
    assert inst["streitwert"] == 5000.0


@pytest.mark.integration
def test_correcting_the_aktenzeichen_moves_all_three_kinds(db_session, filed):
    case, p1, p2, doc = filed["case"], filed["p1"], filed["p2"], filed["doc"]
    doc.proceeding_id = p1.id
    doc.az_court = p2.az_court
    filed["signal"].proceeding_id = p1.id
    auto = _cost(db_session, case, doc, p1.id, auto=True)
    item = _item(db_session, case, doc, None)
    db_session.commit()

    rematch_proceeding(doc, db_session)
    db_session.commit()
    db_session.expire_all()

    assert doc.proceeding_id == p2.id
    assert db_session.get(CostSignal, filed["signal"].id).proceeding_id == p2.id
    assert db_session.get(LegalCost, auto.id).proceeding_id == p2.id
    assert db_session.get(ActionItem, item.id).proceeding_id == p2.id


@pytest.mark.integration
def test_what_the_user_chose_stays(db_session, filed):
    case, p1, p2, doc = filed["case"], filed["p1"], filed["p2"], filed["doc"]
    other = Proceeding(
        case_id=case.id,
        court_name="BGH",
        court_level=ProceedingCourtLevel.BGH,
        az_court="XII ZB 1/26",
        status=ProceedingStatus.ACTIVE,
    )
    db_session.add(other)
    db_session.flush()
    doc.proceeding_id = p1.id
    doc.az_court = p2.az_court
    chosen_cost = _cost(db_session, case, doc, other.id, auto=True)
    manual = _cost(db_session, case, doc, p1.id, auto=False)
    chosen_item = _item(db_session, case, doc, other.id)
    db_session.commit()

    rematch_proceeding(doc, db_session)
    db_session.commit()
    db_session.expire_all()

    assert db_session.get(LegalCost, chosen_cost.id).proceeding_id == other.id
    assert db_session.get(LegalCost, manual.id).proceeding_id == p1.id
    assert db_session.get(ActionItem, chosen_item.id).proceeding_id == other.id


@pytest.mark.integration
def test_signal_survives_the_deletion_of_the_unused_draft(db_session, filed):
    case, p2, doc = filed["case"], filed["p2"], filed["doc"]
    draft = Proceeding(
        case_id=case.id,
        court_name="Unknown Court",
        court_level=ProceedingCourtLevel.AG,
        az_court="9 F 9/26",
        status=ProceedingStatus.ACTIVE,
        is_draft=True,
    )
    db_session.add(draft)
    db_session.flush()
    doc.proceeding_id = draft.id
    doc.az_court = p2.az_court
    filed["signal"].proceeding_id = draft.id
    db_session.commit()
    draft_id, signal_id = draft.id, filed["signal"].id

    rematch_proceeding(doc, db_session)
    db_session.commit()
    db_session.expire_all()

    assert db_session.get(Proceeding, draft_id) is None
    signal = db_session.get(CostSignal, signal_id)
    assert signal is not None and signal.proceeding_id == p2.id


@pytest.mark.integration
def test_filing_a_triage_document_drops_an_action_item_the_case_already_has(
    db_session, filed
):
    from app.services.document_proceeding import sync_derived_case

    case, doc = filed["case"], filed["doc"]
    twin = _item(db_session, case, doc, None)
    twin.source_document_id = None  # the case's own earlier item
    mine = _item(db_session, case, doc, None)
    mine.case_id = "_TRIAGE"
    db_session.flush()
    mine_id = mine.id

    sync_derived_case(db_session, doc)
    db_session.commit()

    assert db_session.get(ActionItem, mine_id) is None
    assert db_session.get(ActionItem, twin.id) is not None
