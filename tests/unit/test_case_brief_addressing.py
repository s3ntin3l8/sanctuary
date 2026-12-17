"""The case brief is written for the user ("you"): the prompt names who that is."""

from unittest.mock import patch

import pytest

from app.models.database import Case
from app.services.case_overview_service import serialize_brief
from app.services.chat.context_builder import build_case_chat_prompt
from app.services.intelligence import case_brief_generator, prompts
from app.services.intelligence.schemas import CaseBrief
from app.services.user_settings_service import set_party_identity

OWN = "Max Muster"
COUNSEL = "Kanzlei Recht"
OPPOSING = "Erika Beispiel"


class _Cfg:
    summary_model = "qwen3.5-9b"


def _generate(case_id: str) -> str:
    """Run generate() with the AI call replaced; return the prompt it got."""
    seen: dict[str, str] = {}

    def fake_call(**kwargs):
        seen["system"] = kwargs["system_prompt"]
        seen["user"] = kwargs["user_prompt"]
        return CaseBrief(
            posture="p",
            pressure_points=[],
            next_move="n",
            detected_status="intake",
            status_rationale="r",
        )

    with (
        patch.object(case_brief_generator, "get_chat_config", lambda _db: _Cfg()),
        patch(
            "app.services.ai_provider.chat_provider.reload_from_db",
            lambda *_a, **_k: None,
        ),
        patch.object(case_brief_generator, "call_json_ai", fake_call),
    ):
        case_brief_generator.generate(case_id)
    return seen["user"]


@pytest.mark.unit
def test_prompt_names_user_counsel_and_opposing_side(db_session, sample_case):
    set_party_identity({"own_self": OWN, "own_parties": [COUNSEL]}, db_session)
    sample_case.opposing_parties = [OPPOSING]
    db_session.commit()

    prompt = _generate(sample_case.id)

    assert prompt.startswith("### The reader of this brief")
    assert f'THE USER (the reader, address as "you"): {OWN}' in prompt
    assert f"THE USER'S COUNSEL: {COUNSEL}" in prompt
    assert f"OPPOSING SIDE (the other party and their counsel): {OPPOSING}" in prompt
    assert "originator_type" not in prompt


@pytest.mark.unit
def test_prompt_has_no_party_block_when_nothing_is_configured(db_session, sample_case):
    prompt = _generate(sample_case.id)
    assert "The reader of this brief" not in prompt
    assert prompt.startswith("Case:")


@pytest.mark.unit
def test_brief_goes_stale_when_the_names_change(db_session, sample_case):
    set_party_identity({"own_self": OWN, "own_parties": [COUNSEL]}, db_session)
    sample_case.opposing_parties = [OPPOSING]
    db_session.commit()
    _generate(sample_case.id)

    db_session.expire_all()
    case = db_session.get(Case, sample_case.id)
    assert serialize_brief(db_session, case).stale is False

    set_party_identity(
        {"own_self": "Maxi Muster", "own_parties": [COUNSEL]}, db_session
    )
    db_session.commit()
    assert serialize_brief(db_session, case).stale is True

    set_party_identity({"own_self": OWN, "own_parties": [COUNSEL]}, db_session)
    db_session.commit()
    assert serialize_brief(db_session, case).stale is False

    case.opposing_parties = ["Someone Else"]
    db_session.commit()
    assert serialize_brief(db_session, case).stale is True


@pytest.mark.unit
def test_system_prompts_explain_the_form_of_address():
    assert '"you"/"your"' in prompts.CASE_BRIEF_SYSTEM
    assert "your lawyer" in prompts.CASE_BRIEF_SYSTEM
    assert "do not guess which side" in prompts.CASE_BRIEF_SYSTEM
    assert "means the user" in prompts.VERIFIER_BRIEF
    assert "not an error" in prompts.VERIFIER_BRIEF


@pytest.mark.unit
def test_chat_prompt_says_who_you_is(db_session, sample_case):
    sample_case.ai_brief = {"posture": "You hold the ruling.", "pressure_points": []}
    db_session.commit()
    prompt = build_case_chat_prompt(
        case=sample_case, db=db_session, history=[], user_message="q", retrieved_hits=[]
    )
    assert 'Case AI Brief (addressed to the user; "you" is the user):' in prompt
