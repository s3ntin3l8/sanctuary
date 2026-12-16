"""Read-time hints for overdue action items (answered / hearing passed)."""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.timezone import now_utc
from app.main import app
from app.models.database import (
    ActionItem,
    Case,
    Document,
    DocumentRelationship,
    User,
)
from app.models.enums import (
    ActionItemStatus,
    ActionItemType,
    CaseStatus,
    DocumentRole,
    DocumentStatus,
    Jurisdiction,
    OriginatorType,
    RelationshipType,
)
from app.services import action_item_service

client = TestClient(app)

ORDER_DAY = datetime(2025, 3, 1)
DUE = datetime(2025, 3, 15)


def _allow(owner_id, case_id):
    return True


@pytest.fixture
def world(db_session):
    admin = db_session.query(User).filter_by(email="admin@localhost").one()
    case = Case(
        id="HINT-001",
        title="Hints",
        status=CaseStatus.DISCOVERY,
        jurisdiction=Jurisdiction.DE,
        owner_id=admin.id,
    )
    db_session.add(case)
    db_session.flush()

    def doc(title, day, originator=OriginatorType.COURT, **kw):
        d = Document(
            title=title,
            case_id=case.id,
            owner_id=admin.id,
            originator_type=originator,
            issued_date=day,
            **kw,
        )
        db_session.add(d)
        db_session.flush()
        return d

    def item(source, action_type=ActionItemType.DEADLINE, due=DUE, **kw):
        a = ActionItem(
            case_id=case.id,
            source_document_id=source.id if source else None,
            title=f"{action_type.value} {due:%d.%m.}",
            due_date=due,
            action_type=action_type,
            status=kw.pop("status", ActionItemStatus.OPEN),
            **kw,
        )
        db_session.add(a)
        db_session.flush()
        return a

    def reply(to, day, originator=OriginatorType.OWN, **kw):
        d = doc("Reply", day, originator, **kw)
        db_session.add(
            DocumentRelationship(
                from_document_id=d.id,
                to_document_id=to.id,
                relationship_type=RelationshipType.REPLIES_TO,
            )
        )
        db_session.flush()
        return d

    order = doc("Order", ORDER_DAY)
    return {"case": case, "doc": doc, "item": item, "reply": reply, "order": order}


def _hints(db, *items, can_read=_allow):
    return action_item_service.resolution_hints(db, items, can_read=can_read)


@pytest.mark.parametrize(
    "action_type",
    [
        ActionItemType.DEADLINE,
        ActionItemType.RESPONSE_REQUIRED,
        ActionItemType.FILING_REQUIRED,
    ],
)
def test_reply_answers_the_item(db_session, world, action_type):
    item = world["item"](world["order"], action_type, addressee="user")
    reply = world["reply"](world["order"], datetime(2025, 3, 10))
    hint = _hints(db_session, item)[item.id]
    assert (hint.kind, hint.document_id, hint.document_title, hint.late) == (
        "answered",
        reply.id,
        "Reply",
        False,
    )
    assert hint.document_date.replace(tzinfo=None) == datetime(2025, 3, 10)
    assert item.status == ActionItemStatus.OPEN


def test_late_reply_and_earliest_of_several(db_session, world):
    item = world["item"](world["order"])
    world["reply"](world["order"], datetime(2025, 4, 20))
    first = world["reply"](world["order"], datetime(2025, 3, 20))
    hint = _hints(db_session, item)[item.id]
    assert (hint.document_id, hint.late) == (first.id, True)


def test_received_date_stands_in_for_a_missing_issued_date(db_session, world):
    item = world["item"](world["order"])
    world["reply"](world["order"], None, received_date=datetime(2025, 3, 2))
    assert item.id in _hints(db_session, item)


@pytest.mark.parametrize(
    "day,originator,kw",
    [
        (datetime(2025, 3, 10), OriginatorType.OPPOSING, {}),
        (datetime(2025, 2, 20), OriginatorType.OWN, {}),  # older than the order
        (None, OriginatorType.OWN, {}),  # undated: nothing shows when
        (
            datetime(2025, 3, 10),
            OriginatorType.OWN,
            {"status": DocumentStatus.DISMISSED},
        ),
    ],
)
def test_no_hint_without_a_qualifying_reply(db_session, world, day, originator, kw):
    item = world["item"](world["order"])
    world["reply"](world["order"], day, originator, **kw)
    assert _hints(db_session, item) == {}


def test_no_hint_without_a_replies_to_link(db_session, world):
    item = world["item"](world["order"])
    later = world["doc"]("Unlinked", datetime(2025, 3, 10), OriginatorType.OWN)
    db_session.add(
        DocumentRelationship(
            from_document_id=later.id,
            to_document_id=world["order"].id,
            relationship_type=RelationshipType.REFERENCES,
        )
    )
    db_session.flush()
    assert _hints(db_session, item) == {}


def test_reply_to_another_member_of_the_family(db_session, world):
    enclosure = world["doc"](
        "Enclosure",
        ORDER_DAY,
        parent_id=world["order"].id,
        role=DocumentRole.ENCLOSURE,
    )
    item = world["item"](world["order"])
    reply = world["reply"](enclosure, datetime(2025, 3, 10))
    assert _hints(db_session, item)[item.id].document_id == reply.id


def test_only_open_items_of_the_user_in_the_past(db_session, world):
    order = world["order"]
    world["reply"](order, datetime(2025, 3, 10))
    items = [
        world["item"](order, addressee="opposing"),
        world["item"](order, ActionItemType.PAYMENT_DUE),
        world["item"](order, due=now_utc().replace(tzinfo=None) + timedelta(days=9)),
        world["item"](
            order, due=DUE + timedelta(days=1), status=ActionItemStatus.COMPLETED
        ),
        world["item"](None, due=DUE + timedelta(days=2)),
    ]
    assert _hints(db_session, *items) == {}


def test_court_date_in_the_past_has_passed(db_session, world):
    past = world["item"](world["order"], ActionItemType.COURT_DATE)
    future = world["item"](
        world["order"],
        ActionItemType.COURT_DATE,
        due=now_utc().replace(tzinfo=None) + timedelta(days=9),
    )
    hints = _hints(db_session, past, future)
    assert list(hints) == [past.id]
    assert hints[past.id].kind == "event_passed"


def test_unreadable_reply_is_not_used(db_session, world):
    item = world["item"](world["order"])
    world["reply"](world["order"], datetime(2025, 3, 10))
    assert _hints(db_session, item, can_read=lambda owner, case: False) == {}


def test_case_detail_returns_the_hint_and_leaves_the_item_open(db_session, world):
    item = world["item"](world["order"])
    reply = world["reply"](world["order"], datetime(2025, 3, 10))
    db_session.commit()
    body = client.get("/api/v1/cases/HINT-001").json()
    (row,) = body["action_items"]
    assert row["status"] == "open" and row["is_overdue"] is True
    assert row["resolution_hint"]["kind"] == "answered"
    assert row["resolution_hint"]["document_id"] == reply.id
    db_session.refresh(item)
    assert item.status == ActionItemStatus.OPEN
