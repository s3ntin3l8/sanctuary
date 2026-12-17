"""A document does not stand alone: it sits in a family (sub-group, or a
parent/child tree). This module answers questions about that family and
propagates what one member establishes to the others.

Two rules govern the propagation:

* the **case** cascades through the family: a letter filed into a case brings
  its exhibits with it;
* the **proceeding** cascades only to members that print no Aktenzeichen of
  their own. A document's own AZ always beats an inherited proceeding
  ("observed beats inherited"): an exhibit that is a copy of an old ruling
  from another matter must not be filed into the live proceeding. The one
  exception is a family headed by a court relay: the court decides where it
  files what it forwards (a filing sent under a closed Aktenzeichen reaches us
  under the new one), so the relay's proceeding governs every member.

Where a case came from is kept in ``extraction_confidence["case_id"]``:
``"inherited"`` (set here), ``"user_set"`` (a person filed it) or absent (the
document's own reference resolved it).

Nothing here commits.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.orm import Session, defer

from app.models.database import Document, IngestBatch, Proceeding
from app.models.enums import DocumentRole, DocumentStatus, DocumentType, OriginatorType
from app.services.document_proceeding import (
    proceeding_user_set,
    set_proceeding,
    sync_derived_case,
)
from app.services.ingestion.extractors import normalize_az_court

CaseSource = Literal["own", "inherited", "user"]
ProceedingSource = Literal["user", "own", "relay", "inherited", "unknown"]

_TRIAGE = "_TRIAGE"

# What ingest names the stored text of a mail (batch_orchestrator): a file a
# person uploads under a similar name is not one.
_EMAIL_BODY_NAME = re.compile(r"email_body_\d+(?:_[\d_m]+)?\.txt")


def is_relay(doc: Document) -> bool:
    """True when the document is a court wrapper around someone else's filing.

    A relay is a pure transmission: its substance lives in what it forwards,
    so it should not own the identity of the group it heads.
    """
    return doc.document_type == DocumentType.RELAY or bool(doc.court_relay)


def is_email_body(doc: Document) -> bool:
    """True for the text of an email kept as a document (``email_body_<batch>.txt``).

    Only the user's own mail keeps its body next to attachments: it is a
    transport note to their lawyer, not a filing.
    """
    return bool(_EMAIL_BODY_NAME.fullmatch(doc.original_filename or ""))


def is_exhibit(doc: Document) -> bool:
    """An enclosure of a party's filing: evidence the party attached, not
    correspondence addressed to us. What a court relays is not an exhibit, and
    neither is what the user forwards in their own mail: the mail is a
    transport note, so its attachments keep their own standing."""
    parent = doc.parent
    return (
        doc.role == DocumentRole.ENCLOSURE
        and parent is not None
        and parent.originator_type != OriginatorType.COURT
        and not is_email_body(parent)
    )


def has_case(doc: Document) -> bool:
    return bool(doc.case_id) and doc.case_id != _TRIAGE


def case_source(doc: Document) -> CaseSource | None:
    """Where the document's case came from; None while it has none."""
    if not has_case(doc):
        return None
    marker = (doc.extraction_confidence or {}).get("case_id")
    if marker == "user_set":
        return "user"
    if marker == "inherited":
        return "inherited"
    return "own"


def mark_case(doc: Document, source: Literal["inherited", "user_set"] | None) -> None:
    """Record the provenance of ``doc.case_id``; None clears it (own reference)."""
    # Rebinding a fresh dict (not mutating in place) is what makes SQLAlchemy see
    # the JSON column change; callers must re-read ``doc.extraction_confidence``.
    conf = dict(doc.extraction_confidence or {})
    if source is None:
        conf.pop("case_id", None)
    else:
        conf["case_id"] = source
    doc.extraction_confidence = conf


def own_az(doc: Document) -> str | None:
    return normalize_az_court(doc.az_court)


def family_root(doc: Document) -> Document:
    """Follow ``parent_id`` up to the document that heads the family."""
    seen = {doc.id}
    current = doc
    while current.parent is not None and current.parent.id not in seen:
        current = current.parent
        seen.add(current.id)
    return current


def family_members(db: Session, doc: Document) -> list[Document]:
    """The documents that travel together with ``doc``: its sub-group, else the
    parent/child tree it is part of. Dismissed documents never take part."""
    root = family_root(doc)
    # A sub-group is flat: its id may sit on the root or on any descendant, and
    # the same id selects the same members whichever document we were asked about.
    anchor = root.sub_group_id or doc.sub_group_id
    if anchor is not None:
        members = (
            db.query(Document)
            .filter(
                Document.sub_group_id == anchor,
                Document.status != DocumentStatus.DISMISSED,
            )
            .order_by(Document.sub_group_sort_order, Document.id)
            .all()
        )
        if members:
            return members

    members = [root]
    seen = {root.id}
    frontier = [root.id]
    while frontier:
        children = (
            db.query(Document)
            .filter(
                Document.parent_id.in_(frontier),
                Document.status != DocumentStatus.DISMISSED,
            )
            .order_by(Document.id)
            .all()
        )
        frontier = []
        for child in children:
            if child.id not in seen:
                seen.add(child.id)
                members.append(child)
                frontier.append(child.id)
    return members


def _roots(members: list[Document]) -> list[Document]:
    ids = {m.id for m in members}
    return [m for m in members if m.parent_id is None or m.parent_id not in ids]


def families_of(db: Session, docs: list[Document]) -> dict[int, list[Document]]:
    """:func:`family_members` for many documents at once, keyed by document id,
    for read-only listings.

    The number of queries follows the depth of the family trees, not the number
    of documents. Ancestors are loaded too, so ``doc.parent`` and
    :func:`family_root` of ``docs`` cost no further query.
    """
    # Only the columns the family rules read: not the text or the AI output.
    light = (
        defer(Document.content),
        defer(Document.ai_summary),
        defer(Document.key_passages),
        defer(Document.cost_candidates),
        defer(Document.meta),
    )

    def fetch(*criteria) -> list[Document]:
        return db.query(Document).options(*light).filter(*criteria).all()

    # Holding every row here keeps it in the (weak) identity map until the
    # ``family_root`` walk below.
    loaded = {d.id: d for d in docs}
    missing = {d.parent_id for d in docs if d.parent_id} - loaded.keys()
    while missing:
        parents = fetch(Document.id.in_(missing))
        loaded.update((d.id, d) for d in parents)
        missing = {d.parent_id for d in parents if d.parent_id} - loaded.keys()

    # This walk also sets ``parent`` along each document's chain, so the
    # ancestors stay referenced by ``docs`` after this function returns.
    roots = {d.id: family_root(d) for d in docs}
    anchors = {d.id: roots[d.id].sub_group_id or d.sub_group_id for d in docs}

    # Keyed like the columns they are built from, which are nullable.
    groups: dict[int | None, list[Document]] = {}
    if wanted := {a for a in anchors.values() if a is not None}:
        for m in sorted(
            fetch(
                Document.sub_group_id.in_(wanted),
                Document.status != DocumentStatus.DISMISSED,
            ),
            key=lambda m: (
                m.sub_group_sort_order is None,
                m.sub_group_sort_order or 0,
                m.id,
            ),
        ):
            loaded[m.id] = m
            groups.setdefault(m.sub_group_id, []).append(m)

    # The parent/child trees of the documents no sub-group answers for.
    children: dict[int | None, list[Document]] = {}
    frontier = {roots[d.id].id for d in docs if anchors[d.id] not in groups}
    seen = set(frontier)
    while frontier:
        found = fetch(
            Document.parent_id.in_(frontier),
            Document.status != DocumentStatus.DISMISSED,
        )
        frontier = set()
        for child in sorted(found, key=lambda c: c.id):
            loaded[child.id] = child
            children.setdefault(child.parent_id, []).append(child)
            if child.id not in seen:
                seen.add(child.id)
                frontier.add(child.id)

    def tree(root: Document) -> list[Document]:
        members = [root]
        ids = {root.id}
        level = [root]
        while level:
            below = sorted(
                (c for m in level for c in children.get(m.id, [])), key=lambda c: c.id
            )
            level = [c for c in below if c.id not in ids]
            ids.update(c.id for c in level)
            members.extend(level)
        return members

    return {
        d.id: groups[anchors[d.id]] if anchors[d.id] in groups else tree(roots[d.id])
        for d in docs
    }


def _relay_in(members: list[Document]) -> Document | None:
    return next((r for r in _roots(members) if is_relay(r)), None)


def relay_head(db: Session, doc: Document) -> Document | None:
    """The court relay heading ``doc``'s family (its sub-group, else its parent
    tree), or None. May be ``doc`` itself."""
    return _relay_in(family_members(db, doc))


def lock_family(db: Session, doc: Document) -> list[Document]:
    """Serialise writers of one family and refresh what they read.

    Locks every member row (``FOR UPDATE``, in id order, so two writers cannot
    deadlock) and reloads them, so a change committed while this transaction
    waited (a confirmation, a proceeding) is seen, and one that arrives later
    (a single-document confirmation touching only its own row) queues behind
    this transaction instead of being overwritten. Call before the transaction
    writes anything: a row this transaction already dirtied would be locked out
    of order and invite a deadlock. Returns the refreshed members (``doc``
    included).
    """
    members = family_members(db, doc)
    ids = sorted({doc.id, family_root(doc).id, *(m.id for m in members)})
    db.query(Document.id).filter(Document.id.in_(ids)).order_by(
        Document.id
    ).with_for_update().all()
    return db.query(Document).filter(Document.id.in_(ids)).populate_existing().all()


def _family_case(members: list[Document]) -> str | None:
    """The family's case: a root's own case first, else the single case the
    members' own/user filings agree on. None when there is none, or they differ."""
    for root in _roots(members):
        if has_case(root):
            return root.case_id
    held = {
        m.case_id for m in members if has_case(m) and case_source(m) in ("own", "user")
    }
    return held.pop() if len(held) == 1 else None


def _family_proceeding(
    db: Session, members: list[Document], case_id: str
) -> Proceeding | None:
    """The proceeding the family's head is in (inside ``case_id``)."""
    for root in _roots(members):
        if root.proceeding_id is None or root.case_id != case_id:
            continue
        proc = db.get(Proceeding, root.proceeding_id)
        if proc is not None and proc.case_id == case_id:
            return proc
    return None


def members_in_reach(db: Session, doc: Document) -> list[Document]:
    """``doc`` and every family member :func:`propagate` may write when called
    for it: all but those another case holds by their own reference or a
    person's filing. A caller checks access and case on these before writing."""
    members = family_members(db, doc)
    case_id = _family_case(members)
    if case_id is None:
        return [doc]
    reach = {doc.id: doc}
    for m in members:
        if case_source(m) in ("own", "user") and m.case_id != case_id:
            continue
        reach[m.id] = m
    return list(reach.values())


def propagate(db: Session, doc: Document) -> list[Document]:
    """Spread the family's case and proceeding to the members that lack their own.

    Returns the documents that changed. Documents a person has confirmed keep
    their proceeding; a case a person or the document's own reference
    established is never overwritten.
    """
    from app.services.ingestion.service import apply_review_reasons
    from app.services.proceeding_rematch import fill_proceeding_from_az

    members = family_members(db, doc)
    case_id = _family_case(members)
    if case_id is None:
        return []

    changed: dict[int, Document] = {}

    for m in members:
        if not has_case(m) or (case_source(m) == "inherited" and m.case_id != case_id):
            m.case_id = case_id
            mark_case(m, "inherited")
            sync_derived_case(db, m)
            changed[m.id] = m

    batch = db.get(IngestBatch, doc.ingest_batch_id) if doc.ingest_batch_id else None
    if batch is not None and (not batch.case_id or batch.case_id == _TRIAGE):
        batch.case_id = case_id

    family_proc = _family_proceeding(db, members, case_id)
    root_ids = {r.id for r in _roots(members)}
    relay_headed = any(is_relay(r) for r in _roots(members))
    for m in members:
        if m.case_id != case_id:
            continue
        before = m.proceeding_id
        current = db.get(Proceeding, m.proceeding_id) if m.proceeding_id else None
        if current is not None and current.case_id != case_id:
            # A choice in another case is void once the document moved here.
            set_proceeding(db, m, None, by_user=True)
            current = None
        if proceeding_user_set(m):
            continue
        az = own_az(m)
        # Only when the relay itself has a proceeding; without one the members
        # fall through to the observed-AZ rule below.
        if relay_headed and family_proc is not None and m.id not in root_ids:
            # The relay's proceeding governs what it forwards, own AZ included
            # (``az_court`` stays as printed, so the old reference is still shown).
            if m.proceeding_id != family_proc.id and m.confirmed_at is None:
                set_proceeding(db, m, family_proc.id)
        elif az:
            # Observed beats inherited: a proceeding a member did not earn by
            # its own AZ is dropped (unless a person confirmed it), then the one
            # its AZ names is used if the case has it. A root is the source of
            # the family's proceeding, never a recipient.
            if (
                current is not None
                and m.id not in root_ids
                and current.az_court != az
                and m.confirmed_at is None
            ):
                set_proceeding(db, m, None)
            fill_proceeding_from_az(db, m)
        elif (
            family_proc is not None
            and m.proceeding_id != family_proc.id
            and m.confirmed_at is None
        ):
            set_proceeding(db, m, family_proc.id)
        if m.proceeding_id != before:
            changed[m.id] = m

    for m in changed.values():
        apply_review_reasons(m)
    db.flush()
    return list(changed.values())


def adopt_enclosures_proceeding(db: Session, doc: Document) -> bool:
    """File a cover letter that prints no Aktenzeichen under its enclosures'
    proceeding, then let the members without one follow it.

    A lawyer's cover letter often carries only the firm's file number while the
    court document it encloses prints the Aktenzeichen: the enclosure is filed,
    the head is not. The head takes the proceeding of its direct enclosures when
    it is a ``COVER_LETTER`` of type ``correspondence`` or ``relay`` (never a
    motion or statement: its exhibits may copy rulings from other matters), has
    no proceeding, no Aktenzeichen of its own and no confirmation, is in a case,
    and the enclosures that have a proceeding all name the same one, inside that
    case. Only an existing proceeding is used: nothing is created, forked or
    closed. ``doc`` may be the head or any member of its family. Returns True
    when the head was filed. Does not commit.
    """
    from app.services.ingestion.service import apply_review_reasons

    head = family_root(doc)
    if (
        head.role != DocumentRole.COVER_LETTER
        or head.document_type not in (DocumentType.CORRESPONDENCE, DocumentType.RELAY)
        or head.proceeding_id is not None
        or own_az(head)
        or head.confirmed_at is not None
        or not has_case(head)
    ):
        return False

    proceeding_ids = set()
    for m in family_members(db, head):
        if m.parent_id != head.id or m.role != DocumentRole.ENCLOSURE:
            continue
        if m.proceeding_id is not None:
            proceeding_ids.add(m.proceeding_id)
    if len(proceeding_ids) != 1:
        return False
    proc = db.get(Proceeding, proceeding_ids.pop())
    if proc is None or proc.case_id != head.case_id:
        return False

    set_proceeding(db, head, proc.id)
    db.flush()
    apply_review_reasons(head)
    propagate(db, head)
    return True


def propagate_batch(db: Session, batch_id: int) -> list[Document]:
    """Run :func:`propagate` for every family of a batch.

    Families that found no case of their own take the batch's case when the
    families that did all agree on one; two letters filed into two cases leave
    the rest alone. Then draft proceedings that only an exhibit's own AZ had
    seeded are removed, and the bundle follows its documents.
    """
    from app.services.ingestion.service import apply_review_reasons
    from app.services.proceeding_rematch import is_unused_draft, sync_batch_proceeding

    batch = db.get(IngestBatch, batch_id)
    docs = (
        db.query(Document)
        .filter(
            Document.ingest_batch_id == batch_id,
            Document.status != DocumentStatus.DISMISSED,
        )
        .order_by(Document.id)
        .all()
    )
    if batch is None or not docs:
        return []

    changed: dict[int, Document] = {}
    families: dict[int, list[Document]] = {}
    done: set[int] = set()
    for d in docs:
        if d.id in done:
            continue
        members = family_members(db, d)
        done.update(m.id for m in members)
        families[d.id] = members
        for m in propagate(db, d):
            changed[m.id] = m

    cases = {_family_case(members) for members in families.values()} - {None}
    if len(cases) == 1:
        (case_id,) = cases
        for members in families.values():
            if _family_case(members) is not None:
                continue
            for m in members:
                if not has_case(m):
                    m.case_id = case_id
                    mark_case(m, "inherited")
                    sync_derived_case(db, m)
                    changed[m.id] = m
            # Now that the family is in a case, its members can be filed under
            # the proceeding their own Aktenzeichen names.
            for m in propagate(db, members[0]):
                changed[m.id] = m
        if not batch.case_id or batch.case_id == _TRIAGE:
            batch.case_id = case_id

    # An exhibit's own AZ may have seeded a draft proceeding at METADATA time,
    # before the exhibit was known to be one. The exhibit loses it only when
    # the draft is really deleted: anything else that uses it (the cover
    # letter, another bundle, an action item, a cost) keeps it for the exhibit.
    seeded: dict[int, tuple[Proceeding, list[Document]]] = {}
    for d in docs:
        if (
            d.proceeding_id is None
            or not is_exhibit(d)
            or d.confirmed_at
            or proceeding_user_set(d)
        ):
            continue
        proc = db.get(Proceeding, d.proceeding_id)
        if proc is not None and proc.is_draft and proc.az_court == own_az(d):
            seeded.setdefault(proc.id, (proc, []))[1].append(d)
    for proc, exhibits in seeded.values():
        for d in exhibits:
            set_proceeding(db, d, None)
        db.flush()
        if is_unused_draft(proc, db, batch_id):
            if batch.proceeding_id == proc.id:
                batch.proceeding_id = None
            db.delete(proc)
            for d in exhibits:
                changed[d.id] = d
        else:
            for d in exhibits:
                set_proceeding(db, d, proc.id)
            db.flush()

    for m in changed.values():
        apply_review_reasons(m)
    db.flush()
    sync_batch_proceeding(db, batch)
    return list(changed.values())


@dataclass(frozen=True)
class ResolvedFamily:
    """Where a document's case and proceeding come from, for display."""

    case_id: str | None
    case_source: CaseSource | None
    proceeding: Proceeding | None
    az_source: Literal["own", "inherited"] | None
    inherited_from: Document | None
    exhibit_to: Document | None
    proceeding_source: ProceedingSource | None


def _proceeding_source(
    doc: Document,
    proc: Proceeding,
    az_named: bool,
    members: Callable[[], list[Document]],
) -> ProceedingSource:
    """Why ``doc`` is in ``proc``, strongest reason first."""
    if proceeding_user_set(doc):
        return "user"
    if az_named:
        return "own"
    family = members()
    relay = _relay_in(family)
    if relay is not None and relay.id != doc.id and relay.proceeding_id == proc.id:
        return "relay"
    if any(m.id != doc.id and m.proceeding_id == proc.id for m in family):
        return "inherited"
    return "unknown"


def resolve(
    db: Session, doc: Document, members: list[Document] | None = None
) -> ResolvedFamily:
    """Read-only: the document's case and proceeding with their provenance.

    ``Document.internal_id`` / ``az_court`` always mean "what this page says";
    what the family supplies on top of that is reported here, never copied in.
    ``members`` is the family when the caller already has it (:func:`families_of`).
    """

    def family() -> list[Document]:
        return family_members(db, doc) if members is None else members

    source = case_source(doc)
    inherited_from = None
    if source == "inherited":
        relatives = family()
        root_ids = {r.id for r in _roots(relatives)}
        # The head of the family is the natural source, as in ``_family_case``.
        inherited_from = next(
            iter(
                sorted(
                    (
                        m
                        for m in relatives
                        if m.id != doc.id
                        and m.case_id == doc.case_id
                        and case_source(m) in ("own", "user")
                    ),
                    key=lambda m: m.id not in root_ids,
                )
            ),
            None,
        )
    proc = db.get(Proceeding, doc.proceeding_id) if doc.proceeding_id else None
    # Both sides go through ``normalize_az_court``: a proceeding's AZ typed by a
    # person may carry spacing or zero-padding the page's AZ does not.
    az = own_az(doc)
    proc_az = normalize_az_court(proc.az_court) if proc is not None else None
    az_named = bool(az) and az == proc_az
    return ResolvedFamily(
        case_id=doc.case_id if has_case(doc) else None,
        case_source=source,
        proceeding=proc,
        az_source=None if proc is None else ("own" if az_named else "inherited"),
        inherited_from=inherited_from,
        exhibit_to=doc.parent if is_exhibit(doc) else None,
        proceeding_source=(
            None if proc is None else _proceeding_source(doc, proc, az_named, family)
        ),
    )


def readable_proceeding_source(
    doc: Document,
    source: ProceedingSource | None,
    members: list[Document],
    readable: Callable[[Document], bool],
) -> ProceedingSource | None:
    """``source`` as a caller who may not read every document can be told it:
    null when the document that explains it is one they cannot read."""
    if source == "relay":
        relay = _relay_in(members)
        if relay is None or not readable(relay):
            return None
    if source == "inherited" and not any(
        m.id != doc.id and m.proceeding_id == doc.proceeding_id and readable(m)
        for m in members
    ):
        return None
    return source


def _one_line(text: str, limit: int = 120) -> str:
    return " ".join(text.split())[:limit]


def filing_context(db: Session, doc: Document) -> str:
    """Prompt block saying where the document was filed — not what it says.

    Without it the model reads a stored proceeding AZ as a reference the page
    should carry and reports the mismatch as a contradiction. Empty when the
    document is not filed anywhere yet.
    """
    resolved = resolve(db, doc)
    lines = []
    if resolved.case_id:
        lines.append(f"Case: {resolved.case_id}")
    if resolved.proceeding is not None and resolved.proceeding.az_court:
        lines.append(f"Proceeding Aktenzeichen: {resolved.proceeding.az_court}")
    parent = doc.parent
    if parent is not None and parent.title:
        who = (
            f" ({parent.originator_type.value})"
            if parent.originator_type
            and parent.originator_type != OriginatorType.UNKNOWN
            else ""
        )
        # Truncate the title, not the originator that follows it.
        lines.append(f"Enclosed in: '{_one_line(parent.title, 120 - len(who))}'{who}")
    if not lines:
        return ""
    return (
        "### Filing context (where this document was filed — not its own reference):\n"
        + "\n".join(lines)
        + "\nThis document may print a different Aktenzeichen or none at all; "
        "that is expected and is not a contradiction.\n"
    )
