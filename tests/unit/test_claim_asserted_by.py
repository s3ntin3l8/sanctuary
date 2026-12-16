"""Only a court's own statements are established; what its document reports is asserted."""

from unittest.mock import patch

import pytest

from app.models.database import Claim, Document
from app.models.enums import ClaimStatus, OriginatorType, SignificanceTier
from app.services.ai_summary import content_windows
from app.services.intelligence import claim_extractor
from app.services.intelligence.schemas import ClaimExtraction

pytestmark = pytest.mark.unit

STATEMENT = "The respondent states that she sends 300 EUR a month to her parents."
FINDING = "The court finds that the respondent has a monthly income of 2,000 EUR."


def _claim(text: str, asserted_by: str | None = None) -> dict:
    claim = {"claim_text": text, "claim_type": "factual"}
    if asserted_by is not None:
        claim["asserted_by"] = asserted_by
    return claim


def _extract(db, case, answers, *, content="Vermerk zur Anhörung.", relay=False):
    """Run extract() on a court document with a stubbed model, one answer per window."""
    doc = Document(
        title="Vermerk",
        content=content,
        case_id=case.id,
        significance_tier=SignificanceTier.SIGNIFICANT,
        originator_type=OriginatorType.COURT,
        court_relay=relay,
    )
    db.add(doc)
    db.commit()
    replies = iter(
        ClaimExtraction.model_validate({"new_claims": claims}) for claims in answers
    )

    def windows(d):
        size = len(d.content) // len(answers) + 1
        found = content_windows(d, max_chars=size)
        assert len(found) == len(answers)
        return found

    with (
        patch("app.config.SessionLocal", return_value=db),
        patch.object(db, "close"),
        patch.object(claim_extractor, "content_windows", side_effect=windows),
        patch.object(
            claim_extractor, "call_json_ai", side_effect=lambda **_: next(replies)
        ),
        patch.object(claim_extractor, "upsert_claim_embedding"),
        patch.object(claim_extractor, "propose_merges_for_new_claim"),
    ):
        claim_extractor.extract(doc.id)

    claims = db.query(Claim).all()
    statuses = {c.claim_text: c.status for c in claims}
    assert len(statuses) == len(claims)
    return statuses


def test_hearing_record_separates_a_party_statement_from_the_courts_finding(
    db_session, sample_case
):
    answers = [[_claim(STATEMENT, "opposing"), _claim(FINDING, "author")]]

    assert _extract(db_session, sample_case, answers) == {
        STATEMENT: ClaimStatus.ASSERTED,
        FINDING: ClaimStatus.ESTABLISHED,
    }


def test_a_ruling_stays_established_even_where_it_names_a_party(
    db_session, sample_case
):
    order = "The application of the respondent for sole custody is dismissed."
    answers = [[_claim(order, "author"), _claim(FINDING, "author")]]

    assert _extract(db_session, sample_case, answers) == {
        order: ClaimStatus.ESTABLISHED,
        FINDING: ClaimStatus.ESTABLISHED,
    }


def test_a_missing_value_behaves_as_author(db_session, sample_case):
    assert _extract(db_session, sample_case, [[_claim(FINDING)]]) == {
        FINDING: ClaimStatus.ESTABLISHED
    }


def test_a_court_relay_stays_asserted(db_session, sample_case):
    answers = [[_claim(FINDING, "author")]]

    assert _extract(db_session, sample_case, answers, relay=True) == {
        FINDING: ClaimStatus.ASSERTED
    }


@pytest.mark.parametrize("values", [("author", "opposing"), ("opposing", "author")])
def test_the_reported_value_wins_across_windows(db_session, sample_case, values):
    content = "\n\n".join(
        f"--- PAGE {n} ---\n" + "Vermerk zur Anhörung. " * 20 for n in (1, 2)
    )
    answers = [[_claim(STATEMENT, value)] for value in values]

    assert _extract(db_session, sample_case, answers, content=content) == {
        STATEMENT: ClaimStatus.ASSERTED
    }


def test_windows_differing_only_past_the_dedupe_length_merge(db_session, sample_case):
    shared = f"{STATEMENT} The respondent adds that this has been so"
    first, second = f"{shared} since May.", f"{shared} since June."
    assert first[:80] == second[:80]
    content = "\n\n".join(
        f"--- PAGE {n} ---\n" + "Vermerk zur Anhörung. " * 20 for n in (1, 2)
    )
    answers = [[_claim(first, "author")], [_claim(second, "opposing")]]

    assert _extract(db_session, sample_case, answers, content=content) == {
        first: ClaimStatus.ASSERTED
    }
