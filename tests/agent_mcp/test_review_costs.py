"""Second opinions on booked costs: recorded over MCP, applied only on confirm."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.mcp.tools_review import _question
from app.models.database import AiReviewFinding, Case, Document, LegalCost
from app.models.enums import (
    ApiTokenAccess,
    CostCategory,
    CostStatus,
    ReviewFindingStatus,
)
from app.services.case_service import recompute_total_cost_exposure

RW = ApiTokenAccess.READ_WRITE


def _cost(db_session, case_id="A-1", **fields):
    values = {
        "title": "Rechnung Kanzlei",
        "category": CostCategory.SONSTIGES,
        "status": CostStatus.OFFEN,
        "amount_net": 100.0,
        "vat_rate": 0.19,
        "amount_gross": 119.0,
        "auto_created": True,
        "due_at": datetime(2026, 4, 1),
    } | fields
    cost = LegalCost(case_id=case_id, **values)
    db_session.add(cost)
    db_session.commit()
    recompute_total_cost_exposure(case_id, db_session)
    return cost


@pytest.fixture
def cost(db_session, make_case, alice):
    make_case("A-1", alice.id)
    doc = Document(title="Rechnung", owner_id=alice.id, case_id="A-1")
    db_session.add(doc)
    db_session.commit()
    return _cost(db_session, source_document_id=doc.id)


@pytest.fixture
def session(mcp_session, make_token, alice):
    return mcp_session(make_token(alice, access=RW))


def _review(session, cost_id, field, proposed, verdict="disagree"):
    args = {
        "target_kind": "legal_cost",
        "target_id": cost_id,
        "field": field,
        "verdict": verdict,
        "rationale": "The invoice says otherwise.",
    }
    if verdict == "disagree":
        args["proposed_value"] = proposed
    return session.call("review_output", **args)


def _ledger(db_session, cost_id):
    db_session.expire_all()
    c = db_session.get(LegalCost, cost_id)
    case = db_session.get(Case, c.case_id)
    return (
        c.amount_net,
        c.vat_rate,
        c.amount_gross,
        c.category,
        c.due_at,
        c.user_edited,
        c.dismissed_at is None,
        case.total_cost_exposure,
    )


def _resolve(mcp_client, finding_id, decision="confirm"):
    return mcp_client.post(f"/api/v1/review-findings/{finding_id}/{decision}")


def test_amounts(mcp_client, session, db_session, cost):
    before = _ledger(db_session, cost.id)
    error, out = _review(
        session, cost.id, "amounts", {"amount_net": 200, "vat_rate": 0.07}
    )
    assert not error, out
    assert out["target"] == "Booked cost amounts: Rechnung Kanzlei"
    assert out["document_id"] == cost.source_document_id
    assert out["proposed_value"]["amount_gross"] == 214.0
    assert _ledger(db_session, cost.id) == before  # nothing moves before confirm

    resp = _resolve(mcp_client, out["finding_id"])
    assert resp.status_code == 200, resp.text
    net, vat, gross, _, _, edited, _, exposure = _ledger(db_session, cost.id)
    assert (net, vat, gross, edited) == (200.0, 0.07, 214.0, True)
    assert exposure == 21400


def test_category(mcp_client, session, db_session, cost):
    error, out = _review(session, cost.id, "category", "vorschuss")
    assert not error, out
    assert _resolve(mcp_client, out["finding_id"]).status_code == 200
    ledger = _ledger(db_session, cost.id)
    assert ledger[3] == CostCategory.VORSCHUSS and ledger[5]


@pytest.mark.parametrize(
    ("proposed", "stored"),
    [("2026-05-15", datetime(2026, 5, 15, tzinfo=UTC)), (None, None)],
)
def test_due_at(mcp_client, session, db_session, cost, proposed, stored):
    error, out = _review(session, cost.id, "due_at", proposed)
    assert not error, out
    assert _resolve(mcp_client, out["finding_id"]).status_code == 200
    ledger = _ledger(db_session, cost.id)
    assert ledger[4] == stored and ledger[5]


@pytest.mark.parametrize("duplicate", [True, False])
def test_existence(mcp_client, session, db_session, cost, duplicate):
    other = _cost(db_session, title="Same invoice again")
    proposed = {"duplicate_of": other.id} if duplicate else None
    error, out = _review(session, cost.id, "existence", proposed)
    assert not error, out
    assert _ledger(db_session, cost.id)[6]

    resp = _resolve(mcp_client, out["finding_id"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["duplicate_of_title"] == (
        "Same invoice again" if duplicate else None
    )
    ledger = _ledger(db_session, cost.id)
    assert not ledger[6]  # a tombstone, so re-enrichment does not book it again
    assert ledger[7] == 11900  # only the other row is left


def test_two_fields_of_one_row_both_confirm(mcp_client, session, db_session, cost):
    _, category = _review(session, cost.id, "category", "vorschuss")
    _, due = _review(session, cost.id, "due_at", "2026-05-15")
    assert _resolve(mcp_client, category["finding_id"]).status_code == 200
    assert _resolve(mcp_client, due["finding_id"]).status_code == 200


def test_dismiss_changes_nothing(mcp_client, session, db_session, cost):
    before = _ledger(db_session, cost.id)
    _, out = _review(session, cost.id, "existence", None)
    assert _resolve(mcp_client, out["finding_id"], "dismiss").status_code == 200
    assert _ledger(db_session, cost.id) == before


@pytest.mark.parametrize(
    ("state", "message"),
    [
        ({"user_edited": True}, "has edited"),
        ({"auto_created": False}, "entered by hand"),
        ({"dismissed_at": datetime(2026, 4, 2)}, "removed from the ledger"),
    ],
)
@pytest.mark.parametrize("verdict", ["disagree", "agree"])
def test_the_users_own_rows_are_refused(
    session, db_session, cost, state, message, verdict
):
    for name, value in state.items():
        setattr(cost, name, value)
    db_session.commit()
    error, out = _review(session, cost.id, "category", "vorschuss", verdict)
    assert error and message in out
    assert db_session.query(AiReviewFinding).count() == 0


@pytest.mark.parametrize(
    ("field", "proposed"),
    [
        ("amounts", {"amount_net": -1, "vat_rate": 0.19}),
        ("amounts", {"amount_net": 10, "vat_rate": 1}),
        ("amounts", {"amount_net": True, "vat_rate": 0}),
        ("amounts", {"amount_net": "10", "vat_rate": 0}),
        ("amounts", {"amount_net": 10}),
        ("amounts", {"amount_net": 10**400, "vat_rate": 0}),
        ("category", "lunch"),
        ("due_at", "soon"),
        ("existence", {"duplicate_of": 999999}),
        ("title", "x"),
    ],
)
def test_bad_proposals_are_refused(session, db_session, cost, field, proposed):
    error, out = _review(session, cost.id, field, proposed)
    assert error, out
    assert db_session.query(AiReviewFinding).count() == 0


def test_duplicate_of_itself_a_removed_or_another_cases_row_is_refused(
    session, db_session, make_case, alice, cost
):
    make_case("A-2", alice.id)
    elsewhere = _cost(db_session, case_id="A-2")
    removed = _cost(db_session, dismissed_at=datetime(2026, 4, 2))
    for other in (cost.id, elsewhere.id, removed.id):
        error, out = _review(session, cost.id, "existence", {"duplicate_of": other})
        assert error and "same case" in out
    assert db_session.query(AiReviewFinding).count() == 0


def test_token_without_the_costs_case_learns_nothing(
    mcp_session, make_token, make_case, db_session, alice, cost
):
    make_case("A-2", alice.id)
    cost.user_edited = True
    db_session.commit()
    token = make_token(alice, access=RW, all_cases=False, case_ids=["A-2"])
    error, out = _review(mcp_session(token), cost.id, "category", "vorschuss")
    assert error and "Not found" in out


def test_source_document_in_reach_does_not_open_another_cases_cost(
    mcp_session, make_token, make_case, db_session, alice, cost
):
    make_case("A-2", alice.id)
    db_session.get(Document, cost.source_document_id).case_id = "A-2"
    db_session.commit()
    token = make_token(alice, access=RW, all_cases=False, case_ids=["A-2"])
    error, out = _review(mcp_session(token), cost.id, "category", "vorschuss")
    assert error, out
    assert db_session.query(AiReviewFinding).count() == 0


def test_cost_without_source_document(mcp_client, session, db_session, cost):
    orphan = _cost(db_session, title="No document")
    error, out = _review(session, orphan.id, "category", "vorschuss")
    assert not error, out
    assert out["document_id"] is None
    assert _resolve(mcp_client, out["finding_id"]).status_code == 200


@pytest.mark.parametrize(
    ("field", "proposed", "change"),
    [
        ("amounts", {"amount_net": 1, "vat_rate": 0}, {"amount_net": 101.0}),
        ("existence", None, {"title": "Renamed"}),
        ("category", "vorschuss", {"dismissed_at": datetime(2026, 4, 2)}),
    ],
)
def test_stale_after_an_edit(
    mcp_client, session, db_session, cost, field, proposed, change
):
    _, out = _review(session, cost.id, field, proposed)
    for name, value in change.items():
        setattr(cost, name, value)
    db_session.commit()
    resp = _resolve(mcp_client, out["finding_id"])
    assert resp.status_code == 409 and resp.json()["code"] == "stale"
    db_session.expire_all()
    assert db_session.query(AiReviewFinding).one().status == ReviewFindingStatus.STALE


def test_stale_when_the_kept_duplicate_was_removed(
    mcp_client, session, db_session, cost
):
    other = _cost(db_session)
    _, out = _review(session, cost.id, "existence", {"duplicate_of": other.id})
    other.dismissed_at = datetime(2026, 4, 2)
    db_session.commit()
    assert _resolve(mcp_client, out["finding_id"]).status_code == 409
    assert _ledger(db_session, cost.id)[6]


def test_confirm_form_says_the_row_is_removed(session, db_session, cost, alice):
    _, out = _review(session, cost.id, "existence", None)
    principal = SimpleNamespace(
        can_write=True,
        require_case=lambda *a, **k: None,
        require_document=lambda *a, **k: None,
    )
    question, _form = _question(db_session, principal, out["finding_id"])
    assert "remove from the ledger: not a cost" in question


def test_confirm_form_says_the_due_date_is_cleared(session, db_session, cost, alice):
    cost.due_at = datetime(2026, 5, 1)
    db_session.commit()
    _, out = _review(session, cost.id, "due_at", None)
    principal = SimpleNamespace(
        can_write=True,
        require_case=lambda *a, **k: None,
        require_document=lambda *a, **k: None,
    )
    question, _form = _question(db_session, principal, out["finding_id"])
    assert "Proposed: clear the due date" in question
