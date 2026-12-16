"""ENRICH sides a cost ruling whose winner it left out (``cost_ruling_sider``),
after its own write session is closed, without touching what a user decided."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import pytest

from app.models.database import Case, CostSignal, Document, Proceeding
from app.models.enums import (
    CostSignalType,
    OriginatorType,
    ProceedingCourtLevel,
    ProceedingStatus,
    SignificanceTier,
)
from app.services.cost_service import set_client_role
from app.services.intelligence import ai_provenance, cost_ruling_sider
from app.services.intelligence.cost_ruling_sider import CostRulingSide
from app.services.intelligence.document_enricher import enrich


@pytest.fixture
def ruling(db_session, sample_case):
    proc = Proceeding(
        case_id=sample_case.id,
        court_name="Amtsgericht Hamburg",
        court_level=ProceedingCourtLevel.AG,
        status=ProceedingStatus.ACTIVE,
    )
    db_session.add(proc)
    db_session.flush()
    sw_doc = Document(
        title="Streitwert",
        case_id=sample_case.id,
        proceeding_id=proc.id,
        originator_type=OriginatorType.COURT,
    )
    doc = Document(
        title="Beschluss",
        content="Die Kosten des Verfahrens trägt der Antragsgegner. " * 5,
        case_id=sample_case.id,
        proceeding_id=proc.id,
        significance_tier=SignificanceTier.SIGNIFICANT,
        originator_type=OriginatorType.COURT,
        issued_date=datetime(2026, 9, 1),
    )
    db_session.add_all([sw_doc, doc])
    db_session.flush()
    db_session.add(
        CostSignal(
            case_id=sample_case.id,
            proceeding_id=proc.id,
            source_document_id=sw_doc.id,
            signal_type=CostSignalType.STREITWERT,
            amount=10_000,
        )
    )
    sample_case.total_cost_exposure = 0
    db_session.commit()
    return doc


def _result(allocation):
    return {
        "document_type": "ruling",
        "significance_tier": "significant",
        "cost_delta": {
            "kind": "cost_ruling",
            "direction": "outgoing",
            "description": "Kostenentscheidung",
            "allocation": allocation,
        },
    }


def _enrich(db_session, doc, result, verdict="winner", raises=False):
    def fake_call(**kwargs):
        ai_provenance.note("sider-model", "ollama", "sider-prompt")
        if raises:
            raise RuntimeError("model unreachable")
        return CostRulingSide(client_role=verdict, rationale="Antragsgegner trägt")

    with (
        patch("app.config.SessionLocal", return_value=db_session),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.document_enricher._call_enricher_sync",
            return_value=result,
        ),
        patch.object(cost_ruling_sider, "call_json_ai", side_effect=fake_call),
    ):
        enrich(doc.id)
    db_session.expire_all()


def _signal(db_session, doc):
    return (
        db_session.query(CostSignal)
        .filter(
            CostSignal.source_document_id == doc.id,
            CostSignal.signal_type == CostSignalType.COST_RULING,
        )
        .one()
    )


def _exposure(db_session, case_id):
    return db_session.get(Case, case_id).total_cost_exposure


@pytest.mark.unit
def test_ruling_without_role_gets_winner_and_exposure_drops(
    db_session, sample_case, ruling
):
    _enrich(db_session, ruling, _result({"loser": 1.0}), verdict="winner")
    alloc = _signal(db_session, ruling).allocation
    assert alloc["client_role"] == "winner"
    assert alloc["auto_detected"] is True
    # own counsel only (a loser would owe 477600 cents, see the rollup tests)
    assert _exposure(db_session, sample_case.id) == pytest.approx(196350, abs=1)


@pytest.mark.unit
def test_empty_allocation_is_sided_too(db_session, ruling):
    _enrich(db_session, ruling, _result(None))
    assert _signal(db_session, ruling).allocation["client_role"] == "winner"


@pytest.mark.unit
def test_unknown_leaves_the_signal_as_it_is(db_session, sample_case, ruling):
    _enrich(db_session, ruling, _result({"loser": 1.0}), verdict="unknown")
    assert _signal(db_session, ruling).allocation == {"loser": 1.0}


@pytest.mark.unit
def test_failing_sider_does_not_fail_enrich(db_session, ruling):
    _enrich(db_session, ruling, _result({"loser": 1.0}), raises=True)
    assert _signal(db_session, ruling).allocation == {"loser": 1.0}
    assert db_session.get(Document, ruling.id).document_type is not None


@pytest.mark.unit
def test_role_and_each_own_are_left_alone(db_session, ruling):
    _enrich(
        db_session, ruling, _result({"loser": 1.0, "client_role": "loser"}), "winner"
    )
    assert _signal(db_session, ruling).allocation["client_role"] == "loser"
    _enrich(db_session, ruling, _result({"each_own": True}), "winner")
    assert "client_role" not in _signal(db_session, ruling).allocation


@pytest.mark.unit
def test_user_set_role_survives_reenrichment(db_session, ruling):
    _enrich(db_session, ruling, _result({"loser": 1.0}), verdict="loser")
    set_client_role(db_session, _signal(db_session, ruling), "winner")

    _enrich(db_session, ruling, _result({"loser": 1.0}), verdict="loser")
    assert _signal(db_session, ruling).allocation["client_role"] == "winner"
    _enrich(
        db_session, ruling, _result({"loser": 1.0, "client_role": "loser"}), "loser"
    )
    assert _signal(db_session, ruling).allocation["client_role"] == "winner"


@pytest.mark.unit
def test_user_unset_survives_reenrichment_and_detection(db_session, ruling):
    _enrich(db_session, ruling, _result({"loser": 1.0}), verdict="winner")
    set_client_role(db_session, _signal(db_session, ruling), "unset")

    _enrich(db_session, ruling, _result({"loser": 1.0}), verdict="winner")
    assert "client_role" not in _signal(db_session, ruling).allocation


@pytest.mark.unit
def test_detected_role_survives_reenrichment_without_a_new_call(db_session, ruling):
    _enrich(db_session, ruling, _result({"loser": 1.0}), verdict="winner")
    with patch.object(
        cost_ruling_sider, "call_json_ai", side_effect=AssertionError("no call")
    ):
        # same allocation again: the detected role is carried over, no new call
        with (
            patch("app.config.SessionLocal", return_value=db_session),
            patch.object(db_session, "close"),
            patch(
                "app.services.intelligence.document_enricher._call_enricher_sync",
                return_value=_result({"loser": 1.0}),
            ),
        ):
            enrich(ruling.id)
    db_session.expire_all()
    assert _signal(db_session, ruling).allocation["client_role"] == "winner"


@pytest.mark.unit
def test_sider_call_keeps_the_enrich_provenance(db_session, ruling):
    ai_provenance.begin(ruling.id)
    ai_provenance.note("enrich-model", "ollama", "enrich-prompt")
    _enrich(db_session, ruling, _result({"loser": 1.0}))
    prov = ai_provenance.for_document(ruling.id)
    assert prov is not None and prov.model == "enrich-model"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("old", "new", "role", "source"),
    [
        # detected each_own / shared survive an enricher that emits a bare loser
        (
            {"each_own": True, "client_role": "each_own", "auto_detected": True},
            {"loser": 1.0},
            "each_own",
            "ruling_each_own",
        ),
        (
            {
                "own": 0.3,
                "opposing": 0.7,
                "client_role": "shared",
                "auto_detected": True,
            },
            {"loser": 1.0},
            "shared",
            "ruling_shared",
        ),
        # a role set by the user before the marker existed
        (
            {"loser": 1.0, "client_role": "winner"},
            {"loser": 1.0},
            "winner",
            "ruling_we_won",
        ),
        # an empty re-enrichment keeps the envelope of a user's role
        (
            {"loser": 1.0, "client_role": "winner", "client_role_user_set": True},
            None,
            "winner",
            "ruling_we_won",
        ),
        # ... and of a user's "unset": worst case stays
        (
            {"loser": 1.0, "client_role_user_set": True},
            None,
            None,
            "ruling_we_lost",
        ),
    ],
)
def test_keep_role_decisions_keeps_role_and_shape(old, new, role, source):
    from app.services.cost_service import _keep_role_decisions
    from app.services.fees.calculator import allocation_from_ruling

    merged = _keep_role_decisions(old, new)
    assert merged is not None
    assert merged.get("client_role") == role
    assert allocation_from_ruling(merged)["source"] == source


@pytest.mark.unit
def test_keep_role_decisions_lets_the_enricher_state_a_role():
    from app.services.cost_service import _keep_role_decisions

    new = {"loser": 1.0, "client_role": "loser"}
    old = {"loser": 1.0, "client_role": "winner", "auto_detected": True}
    assert _keep_role_decisions(old, new) == new


@pytest.mark.unit
def test_role_decided_during_the_model_call_is_not_overwritten(
    db_session, sample_case, ruling
):
    result = _result({"loser": 1.0})

    def fake_call(**kwargs):
        # the user decides while the model is still answering
        signal = _signal(db_session, ruling)
        set_client_role(db_session, signal, "loser")
        return CostRulingSide(client_role="winner", rationale="Antragsgegner trägt")

    with (
        patch("app.config.SessionLocal", return_value=db_session),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.document_enricher._call_enricher_sync",
            return_value=result,
        ),
        patch.object(cost_ruling_sider, "call_json_ai", side_effect=fake_call),
    ):
        enrich(ruling.id)
    db_session.expire_all()

    alloc = _signal(db_session, ruling).allocation
    assert alloc["client_role"] == "loser"
    assert alloc.get("auto_detected") is None
    assert alloc["client_role_user_set"] is True


@pytest.mark.unit
def test_save_detected_allocation_refuses_a_decided_signal(db_session, ruling):
    from app.services.cost_service import save_detected_allocation

    result = _result({"loser": 1.0})
    _enrich(db_session, ruling, result, verdict="unknown")
    signal = _signal(db_session, ruling)
    set_client_role(db_session, signal, "loser")
    before = dict(signal.allocation)

    new_alloc = {"loser": 1.0, "client_role": "winner", "auto_detected": True}
    assert (
        save_detected_allocation(
            db_session, signal, new_alloc, only_if_undetermined=True
        )
        is False
    )
    db_session.expire_all()
    assert _signal(db_session, ruling).allocation == before
