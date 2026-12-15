import pytest

from app.services.intelligence import prompts


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    [
        "DOCUMENT_ENRICHER_SYSTEM",
        "ENRICH_SUMMARY_REDUCE_SYSTEM",
        "CLAIM_EXTRACTOR_SYSTEM",
        "CASE_BRIEF_SYSTEM",
    ],
)
def test_prompt_carries_nichtabhilfe_rule(name):
    assert prompts.NICHTABHILFE_RULE in getattr(prompts, name)


@pytest.mark.unit
def test_rule_separates_nichtabhilfe_from_decision():
    rule = prompts.NICHTABHILFE_RULE
    for needle in (
        "nicht abgeholfen",
        "zurückgewiesen",
        "verworfen",
        "abgeholfen",
        "pending",
    ):
        assert needle in rule


@pytest.mark.unit
def test_prompt_version_raised_for_nichtabhilfe_rule():
    date, _, n = prompts.PROMPT_VERSION.partition(".")
    assert (date, int(n)) > ("2026-12-15", 2)
