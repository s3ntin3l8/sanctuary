"""Family context: the case cascades through a family, the proceeding only to
members that print no Aktenzeichen of their own."""

from datetime import UTC, datetime

import pytest

from app.models.database import (
    BatchSubGroup,
    Case,
    Document,
    IngestBatch,
    Proceeding,
    User,
)
from app.models.enums import (
    CaseStatus,
    DocumentRole,
    DocumentType,
    IngestBatchSourceType,
    IngestBatchStatus,
    OriginatorType,
    ProceedingCourtLevel,
    ProceedingStatus,
)
from app.services import family_context as fc
from app.services.document_proceeding import mark_proceeding

pytestmark = pytest.mark.unit

AZ = "3 F 1221/26"
OTHER_AZ = "2 K 92/25"


@pytest.fixture
def env(db_session):
    owner = db_session.query(User).filter_by(email="admin@localhost").one()
    for case_id in ("FC-1", "FC-2"):
        db_session.add(
            Case(id=case_id, title=case_id, status=CaseStatus.INTAKE, owner_id=owner.id)
        )
    batch = IngestBatch(
        owner_id=owner.id,
        source_type=IngestBatchSourceType.SCAN,
        status=IngestBatchStatus.OPEN,
        received_at=datetime(2026, 10, 9, tzinfo=UTC),
    )
    db_session.add(batch)
    db_session.flush()

    def proc(case_id="FC-1", az=AZ, draft=False):
        p = Proceeding(
            case_id=case_id,
            court_name="Amtsgericht Ingolstadt",
            court_level=ProceedingCourtLevel.AG,
            az_court=az,
            status=ProceedingStatus.ACTIVE,
            is_draft=draft,
        )
        db_session.add(p)
        db_session.flush()
        return p

    def doc(
        title,
        *,
        case_id="_TRIAGE",
        parent=None,
        az=None,
        proceeding=None,
        role=None,
        sub_group=None,
        originator=OriginatorType.OPPOSING,
        **kw,
    ):
        d = Document(
            title=title,
            owner_id=owner.id,
            case_id=case_id,
            ingest_batch_id=batch.id,
            parent_id=parent.id if parent else None,
            role=role
            or (DocumentRole.ENCLOSURE if parent else DocumentRole.STANDALONE),
            originator_type=originator,
            az_court=az,
            proceeding_id=proceeding.id if proceeding else None,
            sub_group_id=sub_group.id if sub_group else None,
            **kw,
        )
        db_session.add(d)
        db_session.flush()
        return d

    return db_session, batch, proc, doc


def test_case_source_and_marker(env):
    db, _batch, _proc, doc = env
    d = doc("d", case_id="FC-1")
    assert fc.case_source(d) == "own"
    fc.mark_case(d, "inherited")
    assert fc.case_source(d) == "inherited"
    fc.mark_case(d, "user_set")
    assert fc.case_source(d) == "user"
    fc.mark_case(d, None)
    assert fc.case_source(d) == "own"
    assert fc.case_source(doc("loose")) is None


def test_is_exhibit_depends_on_who_wrote_the_parent(env):
    db, _batch, _proc, doc = env
    motion = doc("motion", role=DocumentRole.COVER_LETTER)
    relay = doc(
        "relay",
        role=DocumentRole.COVER_LETTER,
        originator=OriginatorType.COURT,
        document_type=DocumentType.RELAY,
    )
    exhibit = doc("exhibit", parent=motion)
    relayed = doc("relayed filing", parent=relay)
    assert fc.is_exhibit(exhibit)
    assert not fc.is_exhibit(relayed)
    assert not fc.is_exhibit(motion)


def test_attachment_of_an_email_body_is_not_an_exhibit(env):
    db, _batch, _proc, doc = env
    body = doc(
        "own mail", role=DocumentRole.COVER_LETTER, originator=OriginatorType.OWN
    )
    body.original_filename = "email_body_41.txt"
    forwarded = doc("forwarded court letter", parent=body)
    assert fc.is_email_body(body)
    assert not fc.is_email_body(forwarded)
    assert not fc.is_exhibit(forwarded)
    # Only the name ingest writes counts: a file a person uploads is not a mail.
    body.original_filename = "email_body_notes.txt"
    assert not fc.is_email_body(body)
    assert fc.is_exhibit(forwarded)


def test_case_cascades_from_the_root_to_its_children(env):
    db, batch, proc, doc = env
    root = doc("motion", case_id="FC-1", role=DocumentRole.COVER_LETTER)
    child = doc("exhibit", parent=root)
    grandchild = doc("page of exhibit", parent=child)

    changed = fc.propagate(db, grandchild)

    assert {d.id for d in changed} == {child.id, grandchild.id}
    for d in (child, grandchild):
        assert d.case_id == "FC-1"
        assert fc.case_source(d) == "inherited"
    assert fc.case_source(root) == "own"
    assert batch.case_id == "FC-1"


def test_a_child_that_resolved_first_pulls_its_root_in(env):
    db, _batch, _proc, doc = env
    root = doc("motion", role=DocumentRole.COVER_LETTER)
    child = doc("exhibit", parent=root, case_id="FC-1")

    fc.propagate(db, child)

    assert root.case_id == "FC-1"
    assert fc.case_source(root) == "inherited"


def test_an_own_case_is_never_overwritten(env):
    db, _batch, _proc, doc = env
    root = doc("motion", case_id="FC-1", role=DocumentRole.COVER_LETTER)
    elsewhere = doc("exhibit", parent=root, case_id="FC-2")
    user_filed = doc("exhibit 2", parent=root, case_id="FC-2")
    fc.mark_case(user_filed, "user_set")

    fc.propagate(db, root)

    assert elsewhere.case_id == "FC-2"
    assert user_filed.case_id == "FC-2"


def test_an_inherited_case_follows_the_family_when_it_moves(env):
    db, _batch, _proc, doc = env
    root = doc("motion", case_id="FC-1", role=DocumentRole.COVER_LETTER)
    child = doc("exhibit", parent=root)
    fc.propagate(db, root)
    assert child.case_id == "FC-1"

    root.case_id = "FC-2"
    fc.propagate(db, root)

    assert child.case_id == "FC-2"


def test_proceeding_goes_only_to_members_without_their_own_az(env):
    db, _batch, proc, doc = env
    live = proc(az=AZ)
    root = doc(
        "motion", case_id="FC-1", az=AZ, proceeding=live, role=DocumentRole.COVER_LETTER
    )
    plain = doc("declaration", parent=root)
    copy_of_ruling = doc("old ruling", parent=root, az=OTHER_AZ)

    fc.propagate(db, root)

    assert plain.proceeding_id == live.id
    assert copy_of_ruling.proceeding_id is None


def test_observed_az_beats_an_inherited_proceeding(env):
    db, _batch, proc, doc = env
    live = proc(az=AZ)
    other = proc(az=OTHER_AZ)
    root = doc(
        "motion", case_id="FC-1", az=AZ, proceeding=live, role=DocumentRole.COVER_LETTER
    )
    # Wrongly given the live proceeding earlier (what the old batch-wide rewrite did).
    exhibit = doc("old ruling", parent=root, az=OTHER_AZ, proceeding=live)

    fc.propagate(db, root)

    assert exhibit.proceeding_id == other.id


def test_a_confirmed_member_keeps_its_proceeding(env):
    db, _batch, proc, doc = env
    live = proc(az=AZ)
    other = proc(az=OTHER_AZ)
    root = doc(
        "motion", case_id="FC-1", az=AZ, proceeding=live, role=DocumentRole.COVER_LETTER
    )
    kept = doc(
        "ruling", parent=root, az=OTHER_AZ, proceeding=live, confirmed_at=datetime.now()
    )
    plain = doc(
        "declaration", parent=root, proceeding=other, confirmed_at=datetime.now()
    )

    fc.propagate(db, root)

    assert kept.proceeding_id == live.id
    assert plain.proceeding_id == other.id


def test_a_roots_proceeding_is_never_reset_by_its_own_stored_az(env):
    db, _batch, proc, doc = env
    new_instance = proc(az="22 T 342/26")
    root = doc(
        "appeal",
        case_id="FC-1",
        az=AZ,  # stale: the proceeding was forked to the new instance
        proceeding=new_instance,
        role=DocumentRole.COVER_LETTER,
    )
    child = doc("annex", parent=root)

    fc.propagate(db, root)

    assert root.proceeding_id == new_instance.id
    assert child.proceeding_id == new_instance.id


def test_a_manual_sub_group_is_one_family_without_parent_links(env):
    db, batch, proc, doc = env
    group = BatchSubGroup(batch_id=batch.id, label=None, sort_order=0)
    db.add(group)
    db.flush()
    a = doc("a", case_id="FC-1", sub_group=group, sub_group_sort_order=0)
    b = doc("b", sub_group=group, sub_group_sort_order=1)
    outsider = doc("outsider")

    fc.propagate(db, a)

    assert b.case_id == "FC-1"
    assert outsider.case_id == "_TRIAGE"


def test_batch_fallback_needs_the_families_to_agree(env):
    db, batch, _proc, doc = env
    first = doc("first letter", case_id="FC-1")
    loose = doc("loose page")

    fc.propagate_batch(db, batch.id)
    assert loose.case_id == "FC-1"
    assert fc.case_source(loose) == "inherited"
    assert batch.case_id == "FC-1"

    # Two letters filed into two cases: nothing is guessed for the rest.
    loose.case_id = "_TRIAGE"
    fc.mark_case(loose, None)
    doc("second letter", case_id="FC-2")
    fc.propagate_batch(db, batch.id)
    assert loose.case_id == "_TRIAGE"
    assert first.case_id == "FC-1"


def test_batch_removes_a_draft_proceeding_only_an_exhibit_seeded(env):
    db, batch, proc, doc = env
    live = proc(az=AZ)
    draft = proc(az=OTHER_AZ, draft=True)
    root = doc(
        "motion", case_id="FC-1", az=AZ, proceeding=live, role=DocumentRole.COVER_LETTER
    )
    exhibit = doc("old ruling", parent=root, az=OTHER_AZ, proceeding=draft)
    batch.proceeding_id = draft.id
    db.flush()

    fc.propagate_batch(db, batch.id)
    db.flush()

    assert exhibit.proceeding_id is None
    assert db.get(Proceeding, draft.id) is None
    assert batch.proceeding_id == live.id


def test_the_sub_group_anchor_may_sit_on_any_descendant(env):
    """The root has no sub-group; a descendant does. Asking about that
    descendant selects its sub-group, siblings included."""
    db, batch, _proc, doc = env
    group = BatchSubGroup(batch_id=batch.id, label=None, sort_order=0)
    db.add(group)
    db.flush()
    root = doc("root", case_id="FC-1")
    child = doc("child", parent=root, sub_group=group, sub_group_sort_order=0)
    sibling = doc("sibling", sub_group=group, sub_group_sort_order=1)

    members = fc.family_members(db, child)

    assert {m.id for m in members} == {child.id, sibling.id}


def test_a_draft_another_bundle_still_points_at_survives_the_exhibit_cleanup(env):
    db, batch, proc, doc = env
    live = proc(az=AZ)
    draft = proc(az=OTHER_AZ, draft=True)
    root = doc(
        "motion", case_id="FC-1", az=AZ, proceeding=live, role=DocumentRole.COVER_LETTER
    )
    exhibit = doc("old ruling", parent=root, az=OTHER_AZ, proceeding=draft)
    other_batch = IngestBatch(
        owner_id=batch.owner_id,
        source_type=IngestBatchSourceType.SCAN,
        status=IngestBatchStatus.OPEN,
        received_at=datetime(2026, 10, 9, tzinfo=UTC),
        proceeding_id=draft.id,
    )
    db.add(other_batch)
    db.flush()

    fc.propagate_batch(db, batch.id)
    db.flush()

    assert db.get(Proceeding, draft.id) is not None
    assert exhibit.proceeding_id == draft.id


def test_an_exhibit_keeps_a_draft_its_cover_letter_shares(env):
    db, batch, proc, doc = env
    draft = proc(az=AZ, draft=True)
    root = doc(
        "letter",
        case_id="FC-1",
        az=AZ,
        proceeding=draft,
        role=DocumentRole.COVER_LETTER,
    )
    exhibit = doc("order", parent=root, az=AZ, proceeding=draft)
    db.flush()

    for _ in range(2):
        fc.propagate_batch(db, batch.id)
        db.flush()
        assert exhibit.proceeding_id == draft.id
        assert root.proceeding_id == draft.id
        assert db.get(Proceeding, draft.id) is not None


def test_an_exhibit_keeps_a_draft_a_document_of_another_batch_uses(env):
    db, batch, proc, doc = env
    live = proc(az=AZ)
    draft = proc(az=OTHER_AZ, draft=True)
    root = doc(
        "motion", case_id="FC-1", az=AZ, proceeding=live, role=DocumentRole.COVER_LETTER
    )
    exhibit = doc("old ruling", parent=root, az=OTHER_AZ, proceeding=draft)
    other_batch = IngestBatch(
        owner_id=batch.owner_id,
        source_type=IngestBatchSourceType.SCAN,
        status=IngestBatchStatus.OPEN,
        received_at=datetime(2026, 10, 9, tzinfo=UTC),
    )
    db.add(other_batch)
    db.flush()
    db.add(
        Document(
            title="elsewhere",
            owner_id=batch.owner_id,
            case_id="FC-1",
            ingest_batch_id=other_batch.id,
            proceeding_id=draft.id,
        )
    )
    db.flush()

    fc.propagate_batch(db, batch.id)
    db.flush()

    assert exhibit.proceeding_id == draft.id
    assert db.get(Proceeding, draft.id) is not None


def test_a_draft_two_exhibits_alone_share_is_removed(env):
    db, batch, proc, doc = env
    live = proc(az=AZ)
    draft = proc(az=OTHER_AZ, draft=True)
    root = doc(
        "motion", case_id="FC-1", az=AZ, proceeding=live, role=DocumentRole.COVER_LETTER
    )
    first = doc("ruling 1", parent=root, az=OTHER_AZ, proceeding=draft)
    second = doc("ruling 2", parent=root, az=OTHER_AZ, proceeding=draft)
    db.flush()

    fc.propagate_batch(db, batch.id)
    db.flush()

    assert first.proceeding_id is None
    assert second.proceeding_id is None
    assert db.get(Proceeding, draft.id) is None


def test_resolve_compares_azs_through_the_normaliser(env):
    db, _batch, proc, doc = env
    typed = proc(az=AZ)
    typed.az_court = "3  F 1221/26"  # as a person might have typed it
    d = doc("motion", case_id="FC-1", az="003 F 1221/26", proceeding=typed)

    assert fc.resolve(db, d).az_source == "own"
    assert fc.resolve(db, doc("other", case_id="FC-1", proceeding=typed)).az_source == (
        "inherited"
    )


def test_resolve_names_the_family_head_as_the_source(env):
    db, batch, _proc, doc = env
    group = BatchSubGroup(batch_id=batch.id, label=None, sort_order=0)
    db.add(group)
    db.flush()
    root = doc(
        "motion",
        case_id="FC-1",
        role=DocumentRole.COVER_LETTER,
        sub_group=group,
        sub_group_sort_order=0,
    )
    side = doc("side letter", case_id="FC-1", sub_group=group, sub_group_sort_order=1)
    child = doc("exhibit", case_id="FC-1", parent=root, sub_group=group)
    fc.mark_case(child, "inherited")

    assert fc.resolve(db, child).inherited_from.id == root.id
    assert side.id != root.id


def test_filing_context_keeps_the_originator_when_the_title_is_long(env):
    db, _batch, _proc, doc = env
    parent = doc("x" * 300, case_id="FC-1", role=DocumentRole.COVER_LETTER)
    child = doc("exhibit", case_id="FC-1", parent=parent)

    block = fc.filing_context(db, child)

    assert "(opposing)" in block
    assert len(block.split("Enclosed in: ")[1].splitlines()[0]) <= 140


def test_a_letter_that_only_got_the_batch_case_is_still_filed_by_its_own_az(env):
    """A standalone letter takes the batch's case through the fallback; its own
    Aktenzeichen must then still find the proceeding of that case."""
    db, batch, proc, doc = env
    live = proc(az=AZ)
    resolved = doc("motion", case_id="FC-1", az=AZ, proceeding=live)
    standalone = doc("later letter", az=AZ)

    fc.propagate_batch(db, batch.id)

    assert resolved.proceeding_id == live.id
    assert standalone.case_id == "FC-1"
    assert standalone.proceeding_id == live.id


def test_a_relays_proceeding_governs_what_it_forwards_even_under_another_az(env):
    db, _batch, proc, doc = env
    live = proc(az=AZ)
    old = proc(az="3 F 2022/23")
    relay = doc(
        "Bekanntgabe Antragsschrift",
        case_id="FC-1",
        az=AZ,
        proceeding=live,
        role=DocumentRole.COVER_LETTER,
        originator=OriginatorType.COURT,
        court_relay=True,
    )
    motion = doc("motion filed under the closed AZ", parent=relay, az="3 F 2022/23")
    kept = doc(
        "confirmed",
        parent=relay,
        az="3 F 2022/23",
        proceeding=old,
        confirmed_at=datetime.now(),
    )

    fc.propagate(db, relay)

    assert motion.proceeding_id == live.id
    assert motion.az_court == "3 F 2022/23"  # observed, still shown
    assert kept.proceeding_id == old.id  # a person's decision stands
    assert db.query(Proceeding).count() == 2  # nothing created, forked or closed


def test_a_partys_filing_still_keeps_its_exhibits_own_proceeding(env):
    db, _batch, proc, doc = env
    live = proc(az=AZ)
    other = proc(az=OTHER_AZ)
    motion = doc(
        "motion", case_id="FC-1", az=AZ, proceeding=live, role=DocumentRole.COVER_LETTER
    )
    ruling = doc("copied ruling", parent=motion, az=OTHER_AZ)

    fc.propagate(db, motion)

    assert ruling.proceeding_id == other.id


def test_proceeding_source_is_null_without_a_proceeding(env):
    db, _batch, _proc, doc = env

    assert fc.resolve(db, doc("letter", case_id="FC-1")).proceeding_source is None


def test_proceeding_source_user_wins_over_the_own_az(env):
    db, _batch, proc, doc = env
    d = doc("motion", case_id="FC-1", az=AZ, proceeding=proc())
    mark_proceeding(d, True)

    assert fc.resolve(db, d).proceeding_source == "user"


def test_proceeding_source_under_a_relay(env):
    db, _batch, proc, doc = env
    live = proc()
    relay = doc(
        "cover",
        case_id="FC-1",
        proceeding=live,
        role=DocumentRole.COVER_LETTER,
        court_relay=True,
    )
    named = doc("named", case_id="FC-1", parent=relay, az=AZ, proceeding=live)
    old_az = doc("old az", case_id="FC-1", parent=relay, az=OTHER_AZ, proceeding=live)

    # Its own AZ names the proceeding: that beats the relay.
    assert fc.resolve(db, named).proceeding_source == "own"
    assert fc.resolve(db, old_az).proceeding_source == "relay"
    # The relay is not its own reason; another member is in the proceeding.
    assert fc.resolve(db, relay).proceeding_source == "inherited"


def test_proceeding_source_inherited_or_unknown(env):
    db, _batch, proc, doc = env
    live = proc()
    head = doc(
        "motion", case_id="FC-1", proceeding=live, role=DocumentRole.COVER_LETTER
    )
    child = doc("exhibit", case_id="FC-1", parent=head, proceeding=live)
    alone = doc("alone", case_id="FC-1", proceeding=live)

    assert fc.resolve(db, child).proceeding_source == "inherited"
    assert fc.resolve(db, alone).proceeding_source == "unknown"
