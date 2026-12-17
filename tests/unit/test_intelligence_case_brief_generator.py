"""Tests for Phase 5a case brief generator."""

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from app.models.enums import BriefState, CaseStatus
from app.services.intelligence.case_brief_generator import (
    _apply_brief,
    _compute_parties,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_doc(attributed_originator=None, originator_type="court"):
    doc = MagicMock()
    doc.attributed_originator = attributed_originator
    doc.originator_type = originator_type
    return doc


def _make_case(status=CaseStatus.INTAKE):
    case = MagicMock()
    case.id = "ADV-001-A"
    case.status = status
    case.ai_brief = None
    case.ai_brief_updated_at = None
    return case


# ---------------------------------------------------------------------------
# _apply_brief tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_apply_brief_happy_path():
    """Given a valid result dict, sets ai_brief and ai_brief_updated_at."""
    case = _make_case()
    db = MagicMock()
    result = {
        "posture": "Claimant has initiative; discovery phase.",
        "pressure_points": ["Statute of limitations", "Missing evidence"],
        "next_move": "File response by 2026-05-01.",
        "detected_status": "discovery",
        "status_rationale": "Pre-pleading exchange ongoing.",
    }

    _apply_brief(case, result, db)

    assert case.ai_brief["posture"] == "Claimant has initiative; discovery phase."
    assert case.ai_brief["pressure_points"] == [
        "Statute of limitations",
        "Missing evidence",
    ]
    assert case.ai_brief["next_move"] == "File response by 2026-05-01."
    assert isinstance(case.ai_brief_updated_at, datetime)
    assert case.brief_state == BriefState.IDLE
    assert case.brief_error is None


@pytest.mark.unit
def test_apply_brief_empty_posture_stored_as_empty_string():
    """Empty posture string is stored as '' (not None)."""
    case = _make_case()
    db = MagicMock()
    result = {
        "posture": "",
        "pressure_points": [],
        "next_move": "Wait.",
        "detected_status": "intake",
        "status_rationale": "No documents ingested yet.",
    }

    _apply_brief(case, result, db)

    assert case.ai_brief["posture"] == ""


@pytest.mark.unit
def test_apply_brief_non_string_pressure_points_filtered():
    """Non-string items in pressure_points are removed."""
    case = _make_case()
    db = MagicMock()
    result = {
        "posture": "ok",
        "pressure_points": [123, "real", None, "also real"],
        "next_move": "act",
        "detected_status": "intake",
        "status_rationale": "Only administrative correspondence.",
    }

    _apply_brief(case, result, db)

    assert case.ai_brief["pressure_points"] == ["real", "also real"]


@pytest.mark.unit
def test_apply_brief_updates_case_status_when_detected_differs():
    """A valid detected_status that differs from case.status overwrites it."""
    case = _make_case(status=CaseStatus.INTAKE)
    db = MagicMock()
    result = {
        "posture": "",
        "pressure_points": [],
        "next_move": "",
        "detected_status": "pre_trial",
        "status_rationale": "Klage filed 2026-02-10.",
    }

    _apply_brief(case, result, db)

    assert case.status == CaseStatus.PRE_TRIAL
    assert case.ai_brief["detected_status"] == "pre_trial"
    assert case.ai_brief["status_rationale"] == "Klage filed 2026-02-10."


@pytest.mark.unit
def test_apply_brief_closed_sets_pending_not_status():
    """detected_status=closed sets pending_close=True and does NOT immediately close the case.

    The user must confirm via the banner; the AI suggestion is held in pending_close.
    Proceedings are only cascade-closed after the user confirms (confirm_close_case endpoint).
    """
    case = _make_case(status=CaseStatus.POST_TRIAL)
    db = MagicMock()
    result = {
        "posture": "",
        "pressure_points": [],
        "next_move": "",
        "detected_status": "closed",
        "status_rationale": "All appeals exhausted; no open action items.",
    }

    _apply_brief(case, result, db)

    # Status must NOT have been changed — pending_close is raised instead
    assert case.status == CaseStatus.POST_TRIAL
    assert case.pending_close is True
    # Proceedings cascade must NOT happen until the user confirms
    db.query.return_value.filter.return_value.update.assert_not_called()
    # The rationale is stored in the brief for the banner to display
    assert (
        case.ai_brief.get("close_suggestion_rationale")
        == "All appeals exhausted; no open action items."
    )


@pytest.mark.unit
def test_apply_brief_invalid_detected_status_keeps_current_status():
    """Garbage detected_status doesn't crash and keeps the existing case.status."""
    case = _make_case(status=CaseStatus.TRIAL)
    db = MagicMock()
    result = {
        "posture": "",
        "pressure_points": [],
        "next_move": "",
        "detected_status": "not_a_real_stage",
        "status_rationale": "—",
    }

    _apply_brief(case, result, db)

    assert case.status == CaseStatus.TRIAL
    db.query.assert_not_called()


@pytest.mark.unit
def test_call_brief_sync_prompt_carries_chronology_not_action_items():
    from unittest.mock import patch

    from app.services.intelligence.case_brief_generator import _call_brief_sync

    case = _make_case()
    case.title = "T"
    case.total_cost_exposure = 0
    case.proceedings = []
    with patch("app.services.intelligence.case_brief_generator.call_json_ai") as call:
        call.return_value.model_dump.return_value = {}
        _call_brief_sync(
            case,
            [],
            "",
            chronology_context="Case chronology (oldest first):\n  2025-01-01 ...",
        )
    prompt = call.call_args.kwargs["user_prompt"]
    assert "Case chronology (oldest first):" in prompt
    assert "Open action items" not in prompt


# ---------------------------------------------------------------------------
# _compute_parties tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_compute_parties_aggregation():
    """Two court docs and one opposing doc produce 2 entries sorted by count desc."""
    docs = [
        _make_doc(attributed_originator="Court", originator_type="court"),
        _make_doc(attributed_originator="Court", originator_type="court"),
        _make_doc(attributed_originator="Opposing", originator_type="opposing"),
    ]

    parties = _compute_parties(docs)

    assert len(parties) == 2
    assert parties[0]["name"] == "Court"
    assert parties[0]["document_count"] == 2
    assert parties[0]["role"] == "court"
    assert parties[1]["name"] == "Opposing"
    assert parties[1]["document_count"] == 1
    assert parties[1]["role"] == "opposing"


@pytest.mark.unit
def test_compute_parties_skip_null_originator():
    """Documents with attributed_originator=None are excluded."""
    docs = [
        _make_doc(attributed_originator=None, originator_type="unknown"),
        _make_doc(attributed_originator="Court", originator_type="court"),
    ]

    parties = _compute_parties(docs)

    assert len(parties) == 1
    assert parties[0]["name"] == "Court"


@pytest.mark.unit
def test_compute_parties_empty_list():
    """Empty document list returns empty parties list."""
    result = _compute_parties([])
    assert result == []


# ---------------------------------------------------------------------------
# Fix 8a: COURT lock — courts never drift into a party role
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_compute_parties_locks_court_for_court_named_entity():
    """ib-0039 root cause: OLG München had {COURT:1, OPPOSING:1} from a stale
    misclassification of doc #113. The old 'discount COURT' heuristic picked
    OPPOSING. The fix: when the NAME is a German court entity, lock to COURT
    regardless of how many docs miscategorised it as a party."""
    docs = [
        _make_doc(
            attributed_originator="Oberlandesgericht München", originator_type="court"
        ),
        _make_doc(
            attributed_originator="Oberlandesgericht München",
            originator_type="opposing",
        ),
    ]

    parties = _compute_parties(docs)

    assert len(parties) == 1
    assert parties[0]["name"] == "Oberlandesgericht München"
    assert parties[0]["role"] == "court"
    assert parties[0]["document_count"] == 2


@pytest.mark.unit
def test_compute_parties_court_name_locks_even_with_zero_court_count():
    """Edge case: a court name has ONLY misclassifications (e.g. every doc
    set originator=OPPOSING for a freshly-ingested court the AI has never
    seen yet). The name-pattern check still locks it to court."""
    docs = [
        _make_doc(
            attributed_originator="Bayerisches Verwaltungsgericht München",
            originator_type="opposing",
        ),
        _make_doc(
            attributed_originator="Bayerisches Verwaltungsgericht München",
            originator_type="opposing",
        ),
    ]

    parties = _compute_parties(docs)

    assert len(parties) == 1
    assert parties[0]["role"] == "court"


@pytest.mark.unit
def test_compute_parties_party_name_with_court_misfire_still_resolves_to_party():
    """a73cdcf intent preserved: a party name (no court keywords) misclassified
    as COURT in a few docs but mostly OPPOSING should resolve to OPPOSING.
    The COURT count is the misfire (court Rubrum header on a party brief).
    The discount-COURT path runs for non-court names, exactly as before."""
    docs = [
        _make_doc(attributed_originator="Yingying Liu", originator_type="opposing"),
        _make_doc(attributed_originator="Yingying Liu", originator_type="opposing"),
        _make_doc(attributed_originator="Yingying Liu", originator_type="court"),
    ]

    parties = _compute_parties(docs)

    assert len(parties) == 1
    # Yingying Liu has no court-name fragment → falls through to non_court
    # pool which has OPPOSING:2 → role=opposing. The lone COURT misfire is
    # discounted, exactly the a73cdcf behaviour.
    assert parties[0]["role"] == "opposing"


@pytest.mark.unit
def test_compute_parties_law_firm_not_locked_to_court():
    """Defense against name-fragment over-fire: 'Rechtsanwälte am Landgericht'
    style names would falsely trip 'landgericht' substring. Test that an
    ordinary law-firm name with no court fragment stays at its computed role."""
    docs = [
        _make_doc(
            attributed_originator="RA Maier und Kollegen", originator_type="third_party"
        ),
        _make_doc(
            attributed_originator="RA Maier und Kollegen", originator_type="third_party"
        ),
    ]

    parties = _compute_parties(docs)

    assert len(parties) == 1
    assert parties[0]["role"] == "third_party"


# ---------------------------------------------------------------------------
# Round 7: third_party defaults lock — close the case.parties feedback loop
# where a misclassified `originator_type=opposing` propagates into the party
# list and overrides the prompt's third_party rules on the next Phase 1 run.
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_compute_parties_locks_third_party_for_landesjustizkasse():
    """Doc 7 regression: Landesjustizkasse Bamberg got voted `opposing` by
    a sync-p1 misclassification (cost-notice billed against user's side).
    Without the lock, the role propagates into case.parties → Known Party
    Identity → next sync-p1 re-confirms the wrong role. The prompt rule
    'Landesjustizkasse → third_party' must win regardless of vote counts."""
    docs = [
        _make_doc(
            attributed_originator="Landesjustizkasse Bamberg",
            originator_type="opposing",
        ),
        _make_doc(
            attributed_originator="Landesjustizkasse Bamberg",
            originator_type="opposing",
        ),
    ]
    parties = _compute_parties(docs)
    assert len(parties) == 1
    assert parties[0]["name"] == "Landesjustizkasse Bamberg"
    assert parties[0]["role"] == "third_party"


@pytest.mark.unit
def test_compute_parties_locks_third_party_for_court_appointed_roles():
    """The same lock fires for Verfahrensbeistand / Jugendamt /
    Sachverständiger — all enumerated as third_party in the prompt and now
    enforced at the parties-aggregation layer."""
    cases = [
        ("Verfahrensbeistand Müller", "third_party"),
        ("Kreisjugendamt Ingolstadt", "third_party"),
        ("Sachverständigenbüro Schmidt", "third_party"),
        ("Notariat Berlin", "third_party"),
        ("Sparkasse Hamburg", "third_party"),
        ("ICBC", "third_party"),
    ]
    for name, expected in cases:
        docs = [_make_doc(attributed_originator=name, originator_type="opposing")]
        parties = _compute_parties(docs)
        assert len(parties) == 1
        assert parties[0]["role"] == expected, (
            f"{name}: expected {expected}, got {parties[0]['role']}"
        )


@pytest.mark.unit
def test_compute_parties_third_party_lock_does_not_override_court_lock():
    """Defense: if a name somehow matches both fragments (unlikely but
    possible — e.g. "Amtsgericht … Gerichtskasse"), COURT lock fires first
    and wins. Verify ordering."""
    docs = [
        _make_doc(
            attributed_originator="Amtsgericht Ingolstadt - Gerichtskasse",
            originator_type="court",
        ),
    ]
    parties = _compute_parties(docs)
    assert len(parties) == 1
    # COURT lock fires before third_party check.
    assert parties[0]["role"] == "court"


@pytest.mark.unit
def test_compute_parties_third_party_lock_preserves_actual_opposing():
    """Non-third-party-default names continue to compute role from vote counts.
    A real opposing party name (Liu Yingying) is not affected by the lock."""
    docs = [
        _make_doc(attributed_originator="Liu Yingying", originator_type="opposing"),
        _make_doc(attributed_originator="Liu Yingying", originator_type="opposing"),
    ]
    parties = _compute_parties(docs)
    assert len(parties) == 1
    assert parties[0]["role"] == "opposing"


@pytest.mark.unit
def test_compute_parties_merges_reversed_spellings_without_configuration():
    docs = [
        _make_doc(attributed_originator="Erika Beispiel", originator_type="opposing"),
        _make_doc(attributed_originator="Beispiel Erika", originator_type="opposing"),
        _make_doc(attributed_originator="Beispiel Erika", originator_type="opposing"),
    ]

    parties = _compute_parties(docs)

    assert len(parties) == 1
    assert parties[0]["name"] == "Beispiel Erika"  # most documents
    assert parties[0]["document_count"] == 3


@pytest.mark.unit
def test_compute_parties_merged_spellings_add_up_role_votes():
    docs = [
        _make_doc(attributed_originator="Erika Beispiel", originator_type="opposing"),
        _make_doc(attributed_originator="Erika Beispiel", originator_type="court"),
        _make_doc(attributed_originator="Beispiel Erika", originator_type="opposing"),
        _make_doc(attributed_originator="Beispiel Erika", originator_type="court"),
        _make_doc(
            attributed_originator="Beispiel Erika", originator_type="third_party"
        ),
    ]

    (party,) = _compute_parties(docs)

    # opposing 2, third_party 1 (court votes are discounted)
    assert party["role"] == "opposing"
    assert party["document_count"] == 5


@pytest.mark.unit
def test_compute_parties_configured_spelling_wins_over_most_documents():
    docs = [
        _make_doc(attributed_originator="Erika Beispiel", originator_type="opposing"),
        _make_doc(attributed_originator="Beispiel Erika", originator_type="opposing"),
        _make_doc(attributed_originator="Beispiel Erika", originator_type="opposing"),
    ]

    (party,) = _compute_parties(docs, opposing_parties=["Erika Beispiel"])

    assert party["name"] == "Erika Beispiel"
    assert party["document_count"] == 3


@pytest.mark.unit
def test_compute_parties_keeps_people_sharing_only_a_surname_apart():
    docs = [
        _make_doc(attributed_originator="Erika Beispiel", originator_type="opposing"),
        _make_doc(attributed_originator="Karl Beispiel", originator_type="opposing"),
    ]

    parties = _compute_parties(docs)

    assert {p["name"] for p in parties} == {"Erika Beispiel", "Karl Beispiel"}
