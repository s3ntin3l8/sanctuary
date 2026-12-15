"""Change the proceeding of an existing document and move what ENRICH derived from it.

ENRICH copies ``doc.proceeding_id`` into the cost signal, the auto-booked
ledger row and the action items it creates. A document filed (or re-filed)
afterwards would leave them behind, and the cost view skips a signal without
a proceeding. ``set_proceeding`` is the one place that assigns the value.
"""

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.database import ActionItem, CostSignal, Document, LegalCost, Proceeding


def sync_derived_case(db: Session, doc: Document) -> None:
    """Move the rows derived from ``doc`` to the document's case.

    A document filed out of the triage inbox leaves its cost signal, auto-booked
    ledger row and action items under ``_TRIAGE``, and the case views filter by
    case. Call wherever ``doc.case_id`` changes on an existing document, with or
    without a proceeding. Manual costs stay. Does not commit.
    """
    if doc.id is None or not doc.case_id:
        return
    for model, extra in (
        (CostSignal, []),
        (LegalCost, [LegalCost.auto_created.is_(True)]),
    ):
        db.query(model).filter(
            model.source_document_id == doc.id,
            model.case_id != doc.case_id,
            *extra,
        ).update({"case_id": doc.case_id}, synchronize_session="fetch")
    _move_action_items(db, doc)


def _move_action_items(db: Session, doc: Document) -> None:
    """Move the document's action items; a duplicate of one the case has is dropped.

    ``uq_action_items_case_due_type`` allows one item per (case, due date, type).
    A derived item whose twin already sits in the destination case is the same
    deadline noticed twice: it goes, unless an agent wrote it (then it stays).
    """
    case_id = doc.case_id
    if not case_id:
        return
    items = (
        db.query(ActionItem)
        .filter(
            ActionItem.source_document_id == doc.id,
            ActionItem.case_id != case_id,
        )
        .all()
    )
    if not items:
        return
    taken = {
        (d, t)
        for d, t in db.query(ActionItem.due_date, ActionItem.action_type).filter(
            ActionItem.case_id == case_id
        )
    }
    for item in items:
        key = (item.due_date, item.action_type)
        if key in taken:
            if item.agent_token_id is None:
                db.delete(item)
            continue
        # A concurrent filing may have taken the key since ``taken`` was read: the
        # unique index decides, in a savepoint so the routing itself survives.
        try:
            with db.begin_nested():
                item.case_id = case_id
                db.flush()
        except IntegrityError:
            if item.agent_token_id is None:
                db.delete(item)
            continue
        taken.add(key)
    db.flush()


def set_proceeding(db: Session, doc: Document, new_id: int | None) -> None:
    """Set ``doc.proceeding_id`` and move the rows derived from the document.

    A row follows only when its proceeding is empty or the document's previous
    one; a proceeding somebody chose by hand stays. Costs follow only when
    ``auto_created`` (a manually booked cost is never touched). Does not commit.
    """
    old_id = doc.proceeding_id
    sync_derived_case(db, doc)
    if old_id == new_id:
        return
    doc.proceeding_id = new_id
    if doc.id is None:
        return  # not flushed yet: nothing derived from it exists
    values: dict = {"proceeding_id": new_id}

    for model, extra in (
        (CostSignal, []),
        (LegalCost, [LegalCost.auto_created.is_(True)]),
        (ActionItem, []),
    ):
        follows = (
            model.proceeding_id.is_(None)
            if old_id is None
            else or_(model.proceeding_id.is_(None), model.proceeding_id == old_id)
        )
        db.query(model).filter(
            model.source_document_id == doc.id, follows, *extra
        ).update(values, synchronize_session="fetch")

    # A draft proceeding deleted next must not cascade over a stale collection.
    if old_id is not None:
        old = db.get(Proceeding, old_id)
        if old is not None:
            db.expire(old, ["cost_signals"])
