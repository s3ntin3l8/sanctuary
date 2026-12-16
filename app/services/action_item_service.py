"""Action-item (deadline / court date) changes and read-time hints."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from app.models.database import ActionItem, Document, DocumentRelationship
from app.models.enums import (
    ActionItemStatus,
    ActionItemType,
    DocumentStatus,
    OriginatorType,
    RelationshipType,
)
from app.schemas.case_detail import ResolutionHint
from app.services import family_context
from app.services.timezone_service import local_day, local_today

# What a reply of the user's side can answer. A payment is not answered by a
# letter, and a court date passes instead.
_ANSWERABLE = (
    ActionItemType.RESPONSE_REQUIRED,
    ActionItemType.FILING_REQUIRED,
    ActionItemType.DEADLINE,
)

# (owner_id, case_id) of a document -> may the reader see it?
CanRead = Callable[[int | None, str | None], bool]


class ActionItemClash(Exception):
    """Another item of the same type already falls on that date."""


def set_status(db: Session, item: ActionItem, status: ActionItemStatus) -> ActionItem:
    """Move ``item`` to ``status`` and commit. Access checks are the caller's job."""
    item.status = status
    db.commit()
    db.refresh(item)
    return item


def update(
    db: Session,
    item: ActionItem,
    *,
    title: str | None = None,
    due_date: datetime | None = None,
) -> ActionItem:
    """Correct the title and/or due date and commit; a due date that collides
    with another item of the same type raises :class:`ActionItemClash`."""
    try:
        with db.begin_nested():
            if title is not None:
                item.title = title
            if due_date is not None:
                item.due_date = due_date
    except IntegrityError:
        raise ActionItemClash from None
    db.commit()
    db.refresh(item)
    return item


def is_past_due(item: ActionItem) -> bool:
    """Open, and its day is before today on the reader's calendar."""
    return (
        item.status == ActionItemStatus.OPEN
        and item.due_date is not None
        and local_day(item.due_date) < local_today()
    )


def _document_day(issued: datetime | None, received: datetime | None) -> date | None:
    when = issued or received
    return local_day(when) if when else None


def resolution_hints(
    db: Session, items: Iterable[ActionItem], *, can_read: CanRead
) -> dict[int, ResolutionHint]:
    """What has happened since, for the open items in the past (by item id).

    A hint is information only: nothing is stored and the item stays open. Only
    documents ``can_read`` allows are considered, so a hint never names (or
    rests on) one the reader cannot see. An item without proof gets no hint: a
    reply needs a ``replies_to`` link and a date on both sides.
    """
    hints: dict[int, ResolutionHint] = {}
    answerable: list[ActionItem] = []
    for item in items:
        if not is_past_due(item):
            continue
        if item.action_type == ActionItemType.COURT_DATE:
            hints[item.id] = ResolutionHint(kind="event_passed")
        elif (
            item.action_type in _ANSWERABLE
            and item.addressee in (None, "user")
            and item.source_document_id is not None
        ):
            answerable.append(item)
    if not answerable:
        return hints

    sources = (
        db.query(Document)
        .options(defer(Document.content), defer(Document.ai_summary))
        .filter(Document.id.in_({i.source_document_id for i in answerable}))
        .all()
    )
    families = {
        doc_id: {doc_id, *(m.id for m in members)}
        for doc_id, members in family_context.families_of(db, sources).items()
    }
    source_days = {d.id: _document_day(d.issued_date, d.received_date) for d in sources}

    replies = (
        db.query(
            DocumentRelationship.to_document_id,
            Document.id,
            Document.title,
            Document.issued_date,
            Document.received_date,
            Document.owner_id,
            Document.case_id,
        )
        .join(Document, Document.id == DocumentRelationship.from_document_id)
        .filter(
            DocumentRelationship.relationship_type == RelationshipType.REPLIES_TO,
            DocumentRelationship.to_document_id.in_(
                {m for members in families.values() for m in members}
            ),
            Document.originator_type == OriginatorType.OWN,
            Document.status != DocumentStatus.DISMISSED,
        )
        .all()
    )

    for item in answerable:
        source_id = item.source_document_id
        since = source_days.get(source_id) if source_id is not None else None
        if source_id is None or since is None:
            continue
        candidates = [
            (day, row.id, row)
            for row in replies
            if row.to_document_id in families[source_id]
            and row.id != source_id
            and (day := _document_day(row.issued_date, row.received_date))
            and day >= since
            and can_read(row.owner_id, row.case_id)
        ]
        if not candidates:
            continue
        # The earliest reply: the one that shows whether the period was kept.
        day, _, reply = min(candidates, key=lambda c: c[:2])
        hints[item.id] = ResolutionHint(
            kind="answered",
            document_id=reply.id,
            document_title=reply.title,
            document_date=reply.issued_date or reply.received_date,
            late=day > local_day(item.due_date),
        )
    return hints
