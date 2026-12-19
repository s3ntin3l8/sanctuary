"""Triage sub-group CRUD + cover-letter management.

Free-function module (no class). Owns the batch sub-group lifecycle:
- ensure_sub_groups_initialized: lazy materialisation on first user mutation
- create/rename/reorder/delete/reset sub-groups
- set_cover_letter (lives here because cover-letter is a sub-group-scoped role)

A document's parent, role and `encloses` edge are one fact: `_set_parent` is
the only writer here, so they never disagree. A cover letter the user marked
carries ``extraction_confidence["role"] = "user_set"`` and keeps its role
without children.

Sub-groups are explicit BatchSubGroup rows that override the automatic
grouping when the user manually reorganises a bundle. The lazy initialisation
pattern means: until the user touches a bundle, it stays in "auto mode" (no
rows); the first mutation materialises rows mirroring the automatic layout
(see `app.services.triage_grouping`), then subsequent mutations operate on
the explicit rows.
"""

from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.models.database import (
    BatchSubGroup,
    Document,
    DocumentRelationship,
    IngestBatch,
    RejectedRelationship,
)
from app.models.enums import (
    DocumentRole,
    DocumentStatus,
    RelationshipConfidence,
    RelationshipType,
)
from app.repositories.document_relationship import insert_edge_if_absent
from app.services import family_context
from app.services.ingestion.service import apply_review_reasons
from app.services.triage_grouping import (
    document_sort_key,
    group_bundle_documents,
    group_roots,
)


def ensure_sub_groups_initialized(db: Session, batch_id: int) -> list[BatchSubGroup]:
    """Materialize BatchSubGroup rows for a batch on first user mutation.

    Idempotent: if rows already exist, returns them as-is. On first call,
    mirrors the automatic grouping into explicit BatchSubGroup rows and
    assigns each doc its sub_group_id + sub_group_sort_order. The mirror is
    exact — the same grouping rules the automatic view uses — so the layout
    does not shift when the user first touches the bundle.
    """
    existing = (
        db.query(BatchSubGroup)
        .filter(BatchSubGroup.batch_id == batch_id)
        .order_by(BatchSubGroup.sort_order)
        .all()
    )
    if existing:
        return existing

    batch = db.query(IngestBatch).filter(IngestBatch.id == batch_id).first()
    if not batch:
        return []

    docs = (
        db.query(Document)
        .filter(
            Document.ingest_batch_id == batch_id,
            Document.status != DocumentStatus.DISMISSED,
        )
        .all()
    )
    # The automatic view orders a bundle by significance; mirror it here so
    # both modes show the documents in the same order.
    docs.sort(key=document_sort_key)

    sub_groups: list[BatchSubGroup] = []
    # Always at least one group: a batch whose documents are all dismissed
    # still gets one (empty) group, so a group id always exists.
    groups = group_bundle_documents(docs) or [[]]
    for group_idx, group in enumerate(groups):
        sg = BatchSubGroup(batch_id=batch_id, label=None, sort_order=group_idx)
        db.add(sg)
        db.flush()
        for order, (_depth, doc) in enumerate(group):
            doc.sub_group_id = sg.id
            doc.sub_group_sort_order = order
        db.flush()
        sub_groups.append(sg)

    db.flush()
    return sub_groups


def set_cover_letter(db: Session, doc_id: int, batch_id: int) -> Document:
    """Mark doc_id as COVER_LETTER in its sub-group; clear previous cover in the same group."""
    settle_source_group(db, batch_id)
    ensure_sub_groups_initialized(db, batch_id)

    doc = (
        db.query(Document)
        .filter(Document.id == doc_id, Document.ingest_batch_id == batch_id)
        .first()
    )
    if not doc:
        raise ValueError(f"Document {doc_id} not in batch {batch_id}")

    if doc.sub_group_id is not None:
        group = Document.sub_group_id == doc.sub_group_id
    else:
        group = (Document.ingest_batch_id == batch_id) & Document.sub_group_id.is_(None)
    members = (
        db.query(Document)
        .filter(group, Document.status != DocumentStatus.DISMISSED)
        .all()
    )
    previous = _group_heading(members)
    # Only the top level and the old cover's own enclosures follow the new
    # cover; deeper levels stay with their letter. The new cover is detached
    # first, so no cycle can arise.
    followers = {m.id for m in group_roots(members)}
    if previous is not None:
        followers.update(m.id for m in members if m.parent_id == previous.id)
    followers.discard(doc.id)

    for m in members:
        _mark_user_cover(m, m.id == doc.id)
    doc.role = DocumentRole.COVER_LETTER
    _set_parent(db, doc, None)
    for m in members:
        if family_context.is_email_body(m):
            _set_parent(db, m, None)
        elif m.id in followers:
            _set_parent(db, m, doc)
    for m in members:
        _sync_role(db, m)
    db.flush()
    # The promoted cover heads its group: it takes the first slot, the rest
    # keep their relative order, so the demoted cover lands right below it.
    # Without this the group would still list the old cover on top and the
    # rendered hierarchy would contradict the tree.
    ordered = sorted(members, key=lambda m: (m.sub_group_sort_order or 0, m.id))
    leading = [m for m in ordered if m.id == doc.id]
    rest = [m for m in ordered if m.id != doc.id]
    for order, m in enumerate([*leading, *rest]):
        m.sub_group_sort_order = order
    db.flush()
    for m in members:
        apply_review_reasons(m)
    # The new structure may put a member next to a document with a case.
    family_context.propagate_batch(db, batch_id)
    db.flush()
    return doc


class ParentRefused(Exception):
    """The chosen parent would break the bundle's structure (HTTP 409)."""


# Cover letter, letter, attachment.
MAX_LEVELS = 3


def set_document_parent(
    db: Session, batch_id: int, doc_id: int, parent_id: int | None
) -> Document:
    """Make ``doc_id`` belong to ``parent_id`` (None: the top level of its bundle).

    The document takes everything below it along and is placed right after the
    new parent's other children. Refused with `ParentRefused`: a parent in
    another bundle, the document itself or one below it, the text of a mail on
    either side, and more than `MAX_LEVELS` levels. The batch's documents are
    locked first (always in id order), so two requests cannot together close
    a cycle.
    """
    settle_source_group(db, batch_id)
    ensure_sub_groups_initialized(db, batch_id)
    live = (
        db.query(Document)
        .filter(
            Document.ingest_batch_id == batch_id,
            Document.status != DocumentStatus.DISMISSED,
        )
        .order_by(Document.id)
        .populate_existing()
        .with_for_update()
        .all()
    )
    by_id = {d.id: d for d in live}
    doc = by_id.get(doc_id)
    if doc is None:
        raise LookupError(f"Document {doc_id} not in batch {batch_id}")
    parent = None
    if parent_id is not None:
        parent = by_id.get(parent_id)
        if parent is None:
            raise ParentRefused("The letter is not in this bundle.")
        if parent.sub_group_id != doc.sub_group_id:
            raise ParentRefused(
                "A document can only belong to a letter of its own bundle; "
                "move it there first."
            )
        if family_context.is_email_body(parent) or family_context.is_email_body(doc):
            raise ParentRefused("The text of a mail cannot take part in a hierarchy.")

    children: dict[int, list[Document]] = {}
    for d in live:
        if d.parent_id in by_id:
            children.setdefault(d.parent_id, []).append(d)

    def subtree(root: Document) -> list[Document]:
        out, seen, queue = [], {root.id}, [root]
        while queue:
            node = queue.pop(0)
            out.append(node)
            for c in children.get(node.id, []):
                if c.id not in seen:
                    seen.add(c.id)
                    queue.append(c)
        return out

    moving = subtree(doc)
    if parent is not None:
        if parent.id in {d.id for d in moving}:
            raise ParentRefused(
                "A document cannot belong to itself or to one below it."
            )
        height, level_nodes = 0, [doc]
        while level_nodes:
            height += 1
            level_nodes = [c for n in level_nodes for c in children.get(n.id, [])]
        above, node, seen_up = 1, parent, {parent.id}
        while node.parent_id in by_id and node.parent_id not in seen_up:
            node = by_id[node.parent_id]
            seen_up.add(node.id)
            above += 1
        if above + height > MAX_LEVELS:
            raise ParentRefused(
                f"A bundle has at most {MAX_LEVELS} levels: cover letter, letter, "
                "attachment."
            )

    _set_parent(db, doc, parent)
    # The structure changed, so the order does too: the document and what is
    # below it follow the new parent's other children.
    members = sorted(
        (d for d in live if d.sub_group_id == doc.sub_group_id),
        key=lambda d: (d.sub_group_sort_order or 0, d.id),
    )
    moving_ids = {d.id for d in moving}
    rest = [d for d in members if d.id not in moving_ids]
    block = [d for d in members if d.id in moving_ids]
    block.sort(key=lambda d: d.id != doc.id)
    if parent is None:
        insert_at = len(rest)
    else:
        family = {d.id for d in subtree(parent)} - moving_ids
        insert_at = max(i for i, d in enumerate(rest) if d.id in family) + 1
    for order, d in enumerate([*rest[:insert_at], *block, *rest[insert_at:]]):
        d.sub_group_sort_order = order
    db.flush()
    for d in block:
        apply_review_reasons(d)
    family_context.propagate_batch(db, batch_id)
    db.flush()
    return doc


def create_sub_group(db: Session, batch_id: int) -> BatchSubGroup:
    """Create a new empty sub-group at the end of the batch's group list."""
    ensure_sub_groups_initialized(db, batch_id)

    max_order = (
        db.query(func.max(BatchSubGroup.sort_order))
        .filter(BatchSubGroup.batch_id == batch_id)
        .scalar()
    ) or 0

    sg = BatchSubGroup(batch_id=batch_id, label=None, sort_order=max_order + 1)
    db.add(sg)
    db.flush()
    return sg


def rename_sub_group(
    db: Session,
    sub_group_id: int | None,
    batch_id: int,
    label: str,
    lead_doc_id: int | None = None,
) -> BatchSubGroup:
    """Set explicit label on a sub-group. Empty string clears to auto-derived.

    When sub_group_id is None (auto mode), lazy-initializes BatchSubGroup rows
    and identifies the target group via lead_doc_id.
    """
    if sub_group_id is not None:
        sg = (
            db.query(BatchSubGroup)
            .filter(
                BatchSubGroup.id == sub_group_id, BatchSubGroup.batch_id == batch_id
            )
            .first()
        )
        if not sg:
            raise ValueError(f"SubGroup {sub_group_id} not found in batch {batch_id}")
    else:
        ensure_sub_groups_initialized(db, batch_id)
        sg = None
        if lead_doc_id is not None:
            doc = db.get(Document, lead_doc_id)
            if doc and doc.sub_group_id:
                sg = (
                    db.query(BatchSubGroup)
                    .filter(
                        BatchSubGroup.id == doc.sub_group_id,
                        BatchSubGroup.batch_id == batch_id,
                    )
                    .first()
                )
        if not sg:
            raise ValueError(f"Cannot identify sub-group in batch {batch_id}")
    sg.label = label.strip() or None
    db.flush()
    return sg


def reorder_documents(
    db: Session,
    batch_id: int,
    ordered_doc_ids: list[int],
    target_sub_group_id: int | None,
    lead_doc_id: int | None = None,
) -> None:
    """Assign docs to target_sub_group_id with sequential sub_group_sort_order.

    Called once per sub-group after drag-drop completes. The frontend sends
    each sub-group's current doc order as a separate POST.
    When target_sub_group_id is None (auto mode), lazy-initializes BatchSubGroup
    rows and identifies the target via lead_doc_id.
    """
    settle_source_group(db, batch_id)
    groups = ensure_sub_groups_initialized(db, batch_id)

    if target_sub_group_id is not None:
        sg = next((g for g in groups if g.id == target_sub_group_id), None)
        if not sg:
            raise ValueError(f"SubGroup {target_sub_group_id} not in batch {batch_id}")
    else:
        if lead_doc_id is not None:
            doc = db.get(Document, lead_doc_id)
            # Only trust the doc's sub-group if it belongs to *this* batch —
            # lead_doc_id comes from the client.
            if (
                doc
                and doc.ingest_batch_id == batch_id
                and doc.sub_group_id in {g.id for g in groups}
            ):
                target_sub_group_id = doc.sub_group_id
        if target_sub_group_id is None:
            target_sub_group_id = groups[0].id if groups else None
        if not target_sub_group_id:
            raise ValueError(f"No sub-groups in batch {batch_id}")

    listed = {
        d.id: d
        for d in db.query(Document).filter(
            Document.id.in_(ordered_doc_ids), Document.ingest_batch_id == batch_id
        )
    }
    ordered = [listed[i] for i in dict.fromkeys(ordered_doc_ids) if i in listed]
    # A document without a group is shown in the first one (see `triage_view`).
    moving = [
        d for d in ordered if (d.sub_group_id or groups[0].id) != target_sub_group_id
    ]
    moved = _move_into_group(db, batch_id, moving, target_sub_group_id)
    ordered += [d for d in moved if d.id not in listed]

    for d in ordered:
        d.sub_group_id = target_sub_group_id
    db.flush()
    # The group's heading — its cover letter — always leads the list, so the
    # stored order mirrors the tree and the rendered hierarchy stays true.
    heading = _group_heading(_group_documents(db, target_sub_group_id))
    if heading is not None:
        ordered.sort(key=lambda d: d.id != heading.id)
    for order, d in enumerate(ordered):
        d.sub_group_sort_order = order

    db.flush()
    for d in moved:
        apply_review_reasons(d)
    # A document moved into a group takes that group's case.
    family_context.propagate_batch(db, batch_id)
    db.flush()


def _move_into_group(
    db: Session, batch_id: int, docs: list[Document], target_id: int
) -> list[Document]:
    """Move ``docs`` and everything below them into the group ``target_id``.

    The structure among the moved documents stays. The topmost ones become
    enclosures of the group's cover letter when it has one, else they have no
    parent. Returns the moved documents; their sort order is the caller's.
    """
    heading = _group_heading(_group_documents(db, target_id))
    moved = {d.id: d for d in docs}
    frontier = list(moved)
    seen = set(frontier)
    while frontier:
        children = (
            db.query(Document)
            .filter(
                Document.parent_id.in_(frontier),
                Document.ingest_batch_id == batch_id,
            )
            .order_by(Document.sub_group_sort_order, Document.id)
            .all()
        )
        frontier = [c.id for c in children if c.id not in seen]
        seen.update(frontier)
        moved.update({c.id: c for c in children if c.sub_group_id != target_id})

    tops = {d.id for d in moved.values() if d.parent_id not in moved}
    for d in moved.values():
        d.sub_group_id = target_id
    db.flush()
    for d in moved.values():
        if family_context.is_email_body(d):
            _set_parent(db, d, None)
        elif d.id in tops:
            _set_parent(db, d, heading)
    for d in moved.values():
        _sync_role(db, d)
    return list(moved.values())


SOURCE_GROUP_REASON = "unresolved_source_group"


def settle_source_group(db: Session, batch_id: int | None) -> None:
    """Drop ``unresolved_source_group`` from the batch: the user has grouped it.

    The other source reasons stay. Takes the batch row lock, so every writer
    calls it first, before it touches a document (the batch row, then the
    documents: the order `set_document_parent` has always used).
    """
    if batch_id is None:
        return
    batch = (
        db.query(IngestBatch)
        .filter(IngestBatch.id == batch_id)
        .with_for_update()
        .first()
    )
    reasons = list(batch.source_review_reasons or []) if batch else []
    if batch is not None and SOURCE_GROUP_REASON in reasons:
        batch.source_review_reasons = [r for r in reasons if r != SOURCE_GROUP_REASON]
        flag_modified(batch, "source_review_reasons")


def _set_parent(db: Session, doc: Document, parent: Document | None) -> None:
    """Set or clear ``doc``'s parent, with its `encloses` edge and the roles.

    Edges from any other document of the bundle go, also a user-created one:
    the user has just changed the structure. That is not a rejection. The mail
    text never gets a parent, and a parent below ``doc`` is refused.
    """
    if family_context.is_email_body(doc):
        parent = None
    ancestor, seen = parent, set()
    while ancestor is not None and ancestor.id not in seen:
        if ancestor.id == doc.id:
            parent = None
            break
        seen.add(ancestor.id)
        ancestor = db.get(Document, ancestor.parent_id) if ancestor.parent_id else None

    old = db.get(Document, doc.parent_id) if doc.parent_id else None
    # The column, never the relationship: `children` cascades delete-orphan.
    doc.parent_id = parent.id if parent else None
    stale = db.query(DocumentRelationship).filter(
        DocumentRelationship.relationship_type == RelationshipType.ENCLOSES,
        DocumentRelationship.to_document_id == doc.id,
        DocumentRelationship.from_document_id.in_(
            db.query(Document.id).filter(
                Document.ingest_batch_id == doc.ingest_batch_id
            )
        ),
    )
    if parent is not None:
        stale = stale.filter(DocumentRelationship.from_document_id != parent.id)
    stale.delete(synchronize_session=False)
    if parent is not None:
        # Placed under another cover, it is no longer the cover the user
        # marked: the mark goes, so moving it out again does not restore it.
        _mark_user_cover(doc, False)
        # The user chose this structure, so an earlier rejection of the very
        # same edge no longer stands and a detected one becomes theirs.
        db.query(RejectedRelationship).filter(
            RejectedRelationship.from_document_id == parent.id,
            RejectedRelationship.to_document_id == doc.id,
            RejectedRelationship.relationship_type == RelationshipType.ENCLOSES,
        ).delete(synchronize_session=False)
        insert_edge_if_absent(
            db,
            from_document_id=parent.id,
            to_document_id=doc.id,
            relationship_type=RelationshipType.ENCLOSES,
            confidence=RelationshipConfidence.USER_CREATED,
            notes="user-chosen parent",
        )
        db.query(DocumentRelationship).filter(
            DocumentRelationship.relationship_type == RelationshipType.ENCLOSES,
            DocumentRelationship.from_document_id == parent.id,
            DocumentRelationship.to_document_id == doc.id,
            DocumentRelationship.confidence != RelationshipConfidence.USER_CREATED,
        ).update(
            {"confidence": RelationshipConfidence.USER_CREATED},
            synchronize_session=False,
        )
    db.flush()
    db.expire(doc, ["parent"])
    for d in (doc, parent, old):
        if d is not None:
            _sync_role(db, d)
    if old is not None:
        apply_review_reasons(old)


def _sync_role(db: Session, doc: Document) -> None:
    """The role follows the structure."""
    if doc.parent_id:
        doc.role = DocumentRole.ENCLOSURE
        return
    has_children = (
        db.query(Document.id)
        .filter(
            Document.parent_id == doc.id,
            Document.status != DocumentStatus.DISMISSED,
        )
        .first()
        is not None
    )
    marked = (doc.extraction_confidence or {}).get("role") == "user_set"
    if has_children:
        doc.role = DocumentRole.COVER_LETTER
    elif not (marked and doc.role == DocumentRole.COVER_LETTER):
        doc.role = DocumentRole.STANDALONE


def _mark_user_cover(doc: Document, marked: bool) -> None:
    """Record or drop that the user chose this document as a cover letter."""
    # A fresh dict, so SQLAlchemy sees the JSON column change.
    conf = dict(doc.extraction_confidence or {})
    if marked:
        conf["role"] = "user_set"
    elif conf.pop("role", None) is None:
        return
    doc.extraction_confidence = conf


def _group_documents(db: Session, sub_group_id: int | None) -> list[Document]:
    """The documents in a group."""
    if sub_group_id is None:
        return []
    return (
        db.query(Document)
        .filter(
            Document.sub_group_id == sub_group_id,
            Document.status != DocumentStatus.DISMISSED,
        )
        .all()
    )


def _group_heading(docs: list[Document]) -> Document | None:
    """The cover letter that heads a group, if the group has one.

    Which documents head a group is `group_roots`' rule; a cover letter is
    the one that leads it.
    """
    return next(
        (
            d
            for d in sorted(
                group_roots(docs), key=lambda d: (d.sub_group_sort_order or 0, d.id)
            )
            if d.role == DocumentRole.COVER_LETTER
        ),
        None,
    )


def delete_sub_group(
    db: Session,
    sub_group_id: int | None,
    batch_id: int,
    lead_doc_id: int | None = None,
) -> None:
    """Delete a sub-group; reassign its docs to the next remaining sub-group.

    When sub_group_id is None (auto mode), lazy-initializes BatchSubGroup rows
    and identifies the target group via lead_doc_id. If no other sub-groups
    remain, docs' sub_group_id falls back to NULL via the SET NULL cascade
    and the batch reverts to auto mode.
    """
    settle_source_group(db, batch_id)
    groups = ensure_sub_groups_initialized(db, batch_id)

    if sub_group_id is not None:
        sg = next((g for g in groups if g.id == sub_group_id), None)
    else:
        sg = None
        if lead_doc_id is not None:
            doc = db.get(Document, lead_doc_id)
            if doc and doc.sub_group_id:
                sg = next((g for g in groups if g.id == doc.sub_group_id), None)
    if not sg:
        raise ValueError(f"Cannot identify sub-group to delete in batch {batch_id}")

    remaining = sorted((g for g in groups if g.id != sg.id), key=lambda g: g.sort_order)
    target = remaining[0] if remaining else None
    moved: list[Document] = []
    if target is not None:
        max_row = (
            db.query(Document.sub_group_sort_order)
            .filter(Document.sub_group_id == target.id)
            .order_by(Document.sub_group_sort_order.desc())
            .first()
        )
        next_order = (max_row[0] + 1) if max_row and max_row[0] is not None else 0
        in_group = Document.sub_group_id == sg.id
        # A document without a group is shown in the first one (see `triage_view`).
        if sg.id == groups[0].id:
            in_group |= Document.sub_group_id.is_(None) & (
                Document.status != DocumentStatus.DISMISSED
            )
        docs = (
            db.query(Document)
            .filter(Document.ingest_batch_id == batch_id, in_group)
            .order_by(Document.sub_group_sort_order, Document.id)
            .all()
        )
        moved = _move_into_group(db, batch_id, docs, target.id)
        for offset, doc in enumerate(moved):
            doc.sub_group_sort_order = next_order + offset
        db.flush()

    db.delete(sg)
    db.flush()
    for doc in moved:
        apply_review_reasons(doc)
    family_context.propagate_batch(db, batch_id)
    db.flush()


def reset_sub_groups(db: Session, batch_id: int) -> None:
    """Remove all BatchSubGroup rows for this batch, reverting to auto mode.

    Clears sub_group_id and sub_group_sort_order from all docs in the batch.
    The batch_sub_groups rows are cascade-deleted when the BatchSubGroup ORM
    objects are deleted.
    """
    db.query(Document).filter(Document.ingest_batch_id == batch_id).update(
        {"sub_group_id": None, "sub_group_sort_order": None}
    )
    db.query(BatchSubGroup).filter(BatchSubGroup.batch_id == batch_id).delete()
    db.flush()
