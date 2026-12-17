import pytest

from app.models.database import Case, CaseShare, Document, User
from app.models.enums import CaseAccessLevel, UserRole
from app.services.access_service import visible_case_ids, visible_document_filter


def _user(db, email, role=UserRole.USER):
    user = User(email=email, password_hash="x", role=role)
    db.add(user)
    db.flush()
    return user


@pytest.mark.unit
def test_visible_document_filter_truth_table(db_session):
    me = _user(db_session, "vdf-me@example.com")
    other = _user(db_session, "vdf-other@example.com")
    admin = _user(db_session, "vdf-admin@example.com", UserRole.ADMIN)
    db_session.add_all(
        [
            Case(id="VDF-SHARED", title="s", owner_id=other.id),
            Case(id="VDF-PRIVATE", title="p", owner_id=other.id),
        ]
    )
    db_session.flush()
    db_session.add(
        CaseShare(
            case_id="VDF-SHARED", user_id=me.id, permission=CaseAccessLevel.VIEWER
        )
    )
    docs = {
        "own_untriaged": Document(title="a", owner_id=me.id),
        "own_triage": Document(title="b", owner_id=me.id, case_id="_TRIAGE"),
        "other_untriaged": Document(title="c", owner_id=other.id),
        "other_triage": Document(title="d", owner_id=other.id, case_id="_TRIAGE"),
        "shared": Document(title="e", owner_id=other.id, case_id="VDF-SHARED"),
        "private": Document(title="f", owner_id=other.id, case_id="VDF-PRIVATE"),
    }
    db_session.add_all(docs.values())
    db_session.commit()

    assert visible_document_filter(admin, visible_case_ids(db_session, admin)) is None

    cond = visible_document_filter(me, visible_case_ids(db_session, me))
    found = {
        d.title
        for d in db_session.query(Document).filter(
            cond, Document.title.in_(list("abcdef"))
        )
    }
    assert found == {"a", "b", "e"}
