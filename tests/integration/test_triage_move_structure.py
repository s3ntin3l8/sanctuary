"""Sorting a bundle by hand keeps parent, role and `encloses` edge in step."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.database import (
    Document,
    DocumentRelationship,
    IngestBatch,
    RejectedRelationship,
    User,
)
from app.models.enums import (
    DocumentRole,
    IngestBatchSourceType,
    IngestBatchStatus,
    PipelineState,
    RelationshipConfidence,
    RelationshipType,
)
from app.services import family_context

pytestmark = pytest.mark.integration

client = TestClient(app)

COVER = DocumentRole.COVER_LETTER
ENCLOSURE = DocumentRole.ENCLOSURE
STANDALONE = DocumentRole.STANDALONE


class Bundle:
    """The mail text, court letter A, letter B with attachment C, letter D."""

    def __init__(self, db):
        self.db = db
        owner = db.query(User).filter(User.role == "admin").first().id
        batch = IngestBatch(
            owner_id=owner,
            source_type=IngestBatchSourceType.EMAIL,
            status=IngestBatchStatus.OPEN,
            sender_email="me@example.com",
        )
        db.add(batch)
        db.flush()
        self.id = batch.id
        self.docs = {}
        for name, parent, role in [
            ("mail", None, COVER),
            ("a", "mail", ENCLOSURE),
            ("b", "mail", ENCLOSURE),
            ("c", "b", ENCLOSURE),
            ("d", "mail", ENCLOSURE),
        ]:
            doc = Document(
                title=name,
                original_filename=f"email_body_{batch.id}.txt"
                if name == "mail"
                else f"{name}.pdf",
                owner_id=owner,
                case_id="_TRIAGE",
                ingest_batch_id=batch.id,
                pipeline_state=PipelineState.COMPLETED,
                parent_id=self.docs[parent].id if parent else None,
                role=role,
            )
            db.add(doc)
            db.flush()
            self.docs[name] = doc
            if parent:
                self.edge(parent, name)
        db.commit()

    def edge(self, parent, child, confidence=RelationshipConfidence.AI_DETECTED):
        self.db.add(
            DocumentRelationship(
                from_document_id=self.docs[parent].id,
                to_document_id=self.docs[child].id,
                relationship_type=RelationshipType.ENCLOSES,
                confidence=confidence,
            )
        )
        self.db.flush()

    def _call(self, method, path, **kwargs):
        resp = client.request(
            method, f"/api/v1/triage/bundles/{self.id}{path}", **kwargs
        )
        assert resp.status_code == 200, resp.text
        self.db.expire_all()
        self.check()
        return resp.json()

    def cover(self, name):
        return self._call("PUT", "/cover", json={"doc_id": self.docs[name].id})

    def new_group(self):
        body = self._call("POST", "/groups")
        return next(g for g in body["sub_groups"] if not g["doc_ids"])["sub_group_id"]

    def order(self, group, *names):
        ids = [self.docs[n].id for n in names]
        return self._call("PUT", f"/groups/{group}/order", json={"doc_ids": ids})

    def move(self, name, group):
        """What the panel sends: the target group's documents plus the moved one."""
        members = (
            self.db.query(Document)
            .filter(Document.sub_group_id == group)
            .order_by(Document.sub_group_sort_order)
            .all()
        )
        return self.order(group, *[m.title for m in members], name)

    def delete(self, group):
        return self._call("DELETE", f"/groups/{group}")

    def group(self, name):
        return self.docs[name].sub_group_id

    def state(self):
        names = {d.id: n for n, d in self.docs.items()}
        return {n: (names.get(d.parent_id), d.role) for n, d in self.docs.items()}

    def edges(self):
        names = {d.id: n for n, d in self.docs.items()}
        return {
            (names[r.from_document_id], names[r.to_document_id])
            for r in self.db.query(DocumentRelationship).filter(
                DocumentRelationship.relationship_type == RelationshipType.ENCLOSES
            )
        }

    def family(self, name):
        return {
            d.title for d in family_context.family_members(self.db, self.docs[name])
        }

    def check(self):
        """No parent cycle, edges match parents, the mail text has no parent."""
        state = self.state()
        for name in state:
            seen, current = set(), name
            while current is not None:
                assert current not in seen, f"cycle at {current}"
                seen.add(current)
                current = state[current][0]
        assert self.edges() == {(p, n) for n, (p, _) in state.items() if p}
        assert state["mail"][0] is None
        parents = {p for p, _ in state.values()}
        for name, (parent, role) in state.items():
            if parent:
                assert role == ENCLOSURE, name
            elif name in parents:
                assert role == COVER, name
            else:
                marked = (self.docs[name].extraction_confidence or {}).get("role")
                assert role == (COVER if marked else STANDALONE), name


def test_sorting_the_example_by_hand(db_session):
    bundle = Bundle(db_session)

    bundle.cover("a")
    assert bundle.state() == {
        "a": (None, COVER),
        "b": ("a", ENCLOSURE),
        "c": ("b", ENCLOSURE),
        "d": ("a", ENCLOSURE),
        "mail": (None, STANDALONE),
    }
    home = bundle.group("a")

    mail_group = bundle.new_group()
    bundle.move("mail", mail_group)
    assert bundle.state()["mail"] == (None, STANDALONE)
    assert bundle.family("mail") == {"mail"}

    d_group = bundle.new_group()
    bundle.move("d", d_group)
    assert bundle.state()["d"] == (None, STANDALONE)
    assert bundle.state()["a"] == (None, COVER)
    assert bundle.family("d") == {"d"}
    assert bundle.family("a") == {"a", "b", "c"}

    # A letter takes its attachment along.
    bundle.move("b", d_group)
    assert bundle.state()["b"] == (None, COVER)
    assert bundle.state()["c"] == ("b", ENCLOSURE)
    assert bundle.group("c") == d_group
    assert bundle.state()["a"] == (None, COVER)  # marked, so it stays one
    assert bundle.family("c") == {"b", "c", "d"}

    bundle.move("b", home)
    bundle.move("d", home)
    assert bundle.state() == {
        "a": (None, COVER),
        "b": ("a", ENCLOSURE),
        "c": ("b", ENCLOSURE),
        "d": ("a", ENCLOSURE),
        "mail": (None, STANDALONE),
    }
    assert bundle.family("d") == {"a", "b", "c", "d"}


def test_changing_the_order_changes_no_structure(db_session):
    bundle = Bundle(db_session)
    bundle.cover("a")
    home = bundle.group("a")
    before = (bundle.state(), bundle.edges())

    bundle.order(home, "d", "c", "b", "mail", "a")

    assert (bundle.state(), bundle.edges()) == before
    assert bundle.docs["a"].sub_group_sort_order == 0


def test_a_user_created_edge_goes_with_the_move_and_is_not_rejected(db_session):
    bundle = Bundle(db_session)
    bundle.cover("a")
    db_session.query(DocumentRelationship).update(
        {"confidence": RelationshipConfidence.USER_CREATED}
    )
    db_session.commit()

    group = bundle.new_group()
    bundle.move("d", group)

    assert ("a", "d") not in bundle.edges()
    assert db_session.query(RejectedRelationship).count() == 0


def test_deleting_a_group_moves_its_documents_under_the_next_cover(db_session):
    bundle = Bundle(db_session)
    bundle.cover("a")
    group = bundle.new_group()
    bundle.move("b", group)
    bundle.move("mail", group)

    bundle.delete(group)

    assert bundle.state() == {
        "a": (None, COVER),
        "b": ("a", ENCLOSURE),
        "c": ("b", ENCLOSURE),
        "d": ("a", ENCLOSURE),
        "mail": (None, STANDALONE),
    }
    assert bundle.family("c") == {"a", "b", "c", "d", "mail"}


def test_deleting_a_group_spreads_the_target_case(db_session, sample_case):
    bundle = Bundle(db_session)
    bundle.cover("a")
    group = bundle.new_group()
    bundle.move("d", group)
    bundle.docs["a"].case_id = sample_case.id
    db_session.commit()

    bundle.delete(group)

    assert bundle.docs["d"].case_id == sample_case.id


def test_promoting_a_nested_document_keeps_its_children_and_makes_no_cycle(
    db_session,
):
    bundle = Bundle(db_session)
    bundle.cover("a")

    bundle.cover("b")
    assert bundle.state() == {
        "b": (None, COVER),
        "c": ("b", ENCLOSURE),
        "a": ("b", ENCLOSURE),
        "d": ("b", ENCLOSURE),
        "mail": (None, STANDALONE),
    }

    bundle.cover("c")
    assert bundle.state() == {
        "c": (None, COVER),
        "b": ("c", ENCLOSURE),
        "a": ("c", ENCLOSURE),
        "d": ("c", ENCLOSURE),
        "mail": (None, STANDALONE),
    }


def test_promoting_a_nested_document_with_children_keeps_them(db_session):
    bundle = Bundle(db_session)
    bundle.cover("a")
    bundle.cover("b")
    extra = Document(
        title="e",
        original_filename="e.pdf",
        owner_id=bundle.docs["a"].owner_id,
        case_id="_TRIAGE",
        ingest_batch_id=bundle.id,
        sub_group_id=bundle.docs["a"].sub_group_id,
        pipeline_state=PipelineState.COMPLETED,
        parent_id=bundle.docs["c"].id,
        role=ENCLOSURE,
    )
    db_session.add(extra)
    db_session.commit()
    bundle.docs["e"] = extra
    bundle.edge("c", "e")

    bundle.cover("c")

    state = bundle.state()
    assert state["c"] == (None, COVER)
    assert state["e"] == ("c", ENCLOSURE)
    assert state["b"] == ("c", ENCLOSURE)


def test_marking_the_mail_text_and_then_another_cover(db_session):
    bundle = Bundle(db_session)

    bundle.cover("mail")
    assert bundle.state()["mail"] == (None, COVER)

    bundle.cover("a")
    assert bundle.state()["mail"] == (None, STANDALONE)
    assert bundle.state()["b"] == ("a", ENCLOSURE)


def test_deleting_the_first_group_takes_ungrouped_documents_along(db_session):
    bundle = Bundle(db_session)
    bundle.cover("a")
    home = bundle.group("a")
    group = bundle.new_group()
    bundle.move("d", group)
    # A document added after grouping has no group: it shows in the first one.
    late = Document(
        title="late",
        owner_id=bundle.docs["a"].owner_id,
        case_id="_TRIAGE",
        ingest_batch_id=bundle.id,
        pipeline_state=PipelineState.COMPLETED,
        role=STANDALONE,
    )
    db_session.add(late)
    db_session.commit()
    bundle.docs["late"] = late

    bundle.delete(home)

    assert bundle.group("late") == group
    assert bundle.group("a") == group
