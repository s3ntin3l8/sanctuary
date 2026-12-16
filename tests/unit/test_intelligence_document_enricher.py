"""Tests for Phase 4 document enricher."""

from unittest.mock import patch

import pytest

from app.models.database import Document
from app.models.enums import (
    DocumentRole,
    DocumentType,
    OriginatorType,
    SignificanceTier,
)
from app.services.intelligence.document_enricher import (
    _apply_enrichment,
    _call_enricher_sync,
)


@pytest.fixture
def doc_with_content(db_session, sample_case):
    doc = Document(
        title="Test Ruling",
        content="Das Gericht ordnet an, dass die Klage abgewiesen wird.",
        case_id=sample_case.id,
        originator_type=OriginatorType.COURT,
        role=DocumentRole.STANDALONE,
    )
    db_session.add(doc)
    db_session.commit()
    db_session.refresh(doc)
    return doc


@pytest.mark.unit
def test_apply_enrichment_stores_passage_kind(doc_with_content):
    """Enricher persists `kind` from the AI response on each key passage."""
    result = {
        "key_passages": [
            {
                "text": "Das Gericht ordnet an",
                "rationale": "core ruling",
                "kind": "ruling",
            },
        ],
    }
    _apply_enrichment(doc_with_content, result)

    assert doc_with_content.key_passages is not None
    passage = doc_with_content.key_passages[0]
    assert passage["kind"] == "ruling"
    assert passage["start_offset"] is not None  # offset still repaired


@pytest.mark.unit
def test_apply_enrichment_defaults_kind_to_neutral(doc_with_content):
    """When the AI omits `kind`, the enricher stamps 'neutral'."""
    result = {
        "key_passages": [{"text": "Das Gericht ordnet an", "rationale": "ctx"}],
    }
    _apply_enrichment(doc_with_content, result)
    assert doc_with_content.key_passages[0]["kind"] == "neutral"


@pytest.mark.unit
def test_apply_enrichment_invalid_kind_falls_back_to_neutral(doc_with_content):
    """AI returning an out-of-vocabulary kind falls back to 'neutral'."""
    result = {
        "key_passages": [
            {"text": "Das Gericht ordnet an", "rationale": "ctx", "kind": "outcome"}
        ],
    }
    _apply_enrichment(doc_with_content, result)
    assert doc_with_content.key_passages[0]["kind"] == "neutral"


@pytest.mark.unit
def test_apply_enrichment_populates_fields(db_session, doc_with_content):
    from app.models.database import LegalCost

    result = {
        "significance_tier": "critical",
        "document_type": "ruling",
        "key_passages": [
            {"text": "Das Gericht ordnet an", "rationale": "core ruling", "span": "p1"}
        ],
        "cost_delta": {
            "kind": "invoice_court",
            "amount": 450.50,
            "direction": "incoming",
            "description": "Court fee",
        },
        "management_summary": {
            "legal_significance": "Court dismissed the case.",
            "required_action": "File appeal by 2025-03-01.",
            "financial_impact": "450.50 EUR court fee due.",
        },
    }

    _apply_enrichment(doc_with_content, result, db=db_session)

    assert doc_with_content.significance_tier == SignificanceTier.CRITICAL
    assert doc_with_content.document_type == DocumentType.RULING
    assert doc_with_content.key_passages[0]["text"] == "Das Gericht ordnet an"
    # invoice_court routes to LegalCost (auto-materialised via cost_service)
    cost = (
        db_session.query(LegalCost)
        .filter(LegalCost.source_document_id == doc_with_content.id)
        .first()
    )
    assert cost is not None
    assert cost.amount_net == pytest.approx(450.50)
    assert (
        doc_with_content.ai_summary["legal_significance"] == "Court dismissed the case."
    )
    assert (
        doc_with_content.ai_summary["required_action"] == "File appeal by 2025-03-01."
    )
    assert (
        doc_with_content.ai_summary["financial_impact"] == "450.50 EUR court fee due."
    )
    assert doc_with_content.ai_summary is not None


@pytest.mark.unit
def test_ai_summary_has_required_keys(doc_with_content):
    """Template contract: doc.ai_summary must have exactly these three keys."""
    result = {
        "significance_tier": "significant",
        "document_type": "motion",
        "key_passages": [],
        "cost_delta": None,
        "management_summary": {
            "legal_significance": "Motion filed.",
            "required_action": "Respond by 2025-04-01.",
            "financial_impact": "None",
        },
    }

    _apply_enrichment(doc_with_content, result)

    required_keys = {"legal_significance", "required_action", "financial_impact"}
    assert set(doc_with_content.ai_summary.keys()) == required_keys


@pytest.mark.unit
def test_thread_open_set_for_statement(doc_with_content):
    result = {
        "significance_tier": "significant",
        "document_type": "statement",
        "key_passages": [],
        "cost_delta": None,
        "management_summary": {
            "legal_significance": "Statement filed.",
            "required_action": "Review.",
            "financial_impact": "None",
        },
    }

    _apply_enrichment(doc_with_content, result)

    assert doc_with_content.thread_open is True


@pytest.mark.unit
def test_thread_open_false_for_ruling(doc_with_content):
    result = {
        "significance_tier": "critical",
        "document_type": "ruling",
        "key_passages": [],
        "cost_delta": None,
        "management_summary": {
            "legal_significance": "Ruling issued.",
            "required_action": "Appeal if needed.",
            "financial_impact": "None",
        },
    }

    _apply_enrichment(doc_with_content, result)

    assert doc_with_content.thread_open is False


@pytest.mark.unit
def test_invalid_cost_delta_direction_normalized(db_session, doc_with_content):
    """Invalid direction must be normalized to 'none', not crash the enricher."""
    from app.models.database import LegalCost

    result = {
        "significance_tier": "informational",
        "document_type": "correspondence",
        "key_passages": [],
        "cost_delta": {
            "kind": "invoice_court",
            "amount": 100.0,
            "direction": "payment_due",
            "description": "Fee",
        },
        "management_summary": {
            "legal_significance": "x",
            "required_action": "x",
            "financial_impact": "x",
        },
    }

    # Must not raise — invalid direction is normalised by CostDeltaSchema.
    _apply_enrichment(doc_with_content, result, db=db_session)

    # The materialised LegalCost reflects the validated signal.
    cost = (
        db_session.query(LegalCost)
        .filter(LegalCost.source_document_id == doc_with_content.id)
        .first()
    )
    assert cost is not None
    assert cost.amount_net == pytest.approx(100.0)


@pytest.mark.unit
def test_call_enricher_sync_includes_cover_letter_context(db_session, doc_with_content):
    """When doc.role=COVER_LETTER, the user prompt must carry the cover-letter
    batch context line so the model titles + classifies it as a cover letter
    rather than as the subject of its attachment.
    """
    doc_with_content.role = DocumentRole.COVER_LETTER
    db_session.commit()
    db_session.refresh(doc_with_content)

    captured = {}

    def fake_call_json_ai(*args, **kwargs):
        from app.services.intelligence.schemas import DocumentEnrichment

        captured["user_prompt"] = kwargs.get("user_prompt", "")
        return DocumentEnrichment(document_type="correspondence")

    with patch(
        "app.services.intelligence.document_enricher.call_json_ai",
        side_effect=fake_call_json_ai,
    ):
        _call_enricher_sync(doc_with_content)

    assert (
        "Batch context: This document is flagged as a cover letter"
        in captured["user_prompt"]
    )
    assert "prioritize the substantive content" in captured["user_prompt"]


@pytest.mark.unit
def test_call_enricher_sync_includes_enclosure_context(db_session, doc_with_content):
    """ENCLOSURE role + attributed_originator yields the existing enclosure context line."""
    doc_with_content.role = DocumentRole.ENCLOSURE
    doc_with_content.attributed_originator = "Kanzlei Müller & Partner"
    db_session.commit()
    db_session.refresh(doc_with_content)

    captured = {}

    def fake_call_json_ai(*args, **kwargs):
        from app.services.intelligence.schemas import DocumentEnrichment

        captured["user_prompt"] = kwargs.get("user_prompt", "")
        return DocumentEnrichment(document_type="correspondence")

    with patch(
        "app.services.intelligence.document_enricher.call_json_ai",
        side_effect=fake_call_json_ai,
    ):
        _call_enricher_sync(doc_with_content)

    assert (
        "Batch context: This document was enclosed in a cover letter"
        in captured["user_prompt"]
    )
    assert "Kanzlei Müller & Partner" in captured["user_prompt"]


@pytest.mark.unit
def test_call_enricher_sync_no_batch_context_for_standalone(
    db_session, doc_with_content
):
    """STANDALONE docs get no batch context line."""
    captured = {}

    def fake_call_json_ai(*args, **kwargs):
        from app.services.intelligence.schemas import DocumentEnrichment

        captured["user_prompt"] = kwargs.get("user_prompt", "")
        return DocumentEnrichment(document_type="correspondence")

    with patch(
        "app.services.intelligence.document_enricher.call_json_ai",
        side_effect=fake_call_json_ai,
    ):
        _call_enricher_sync(doc_with_content)

    assert "Batch context:" not in captured["user_prompt"]


@pytest.mark.unit
def test_malformed_ai_response_propagates_exception(db_session, doc_with_content):
    """AI call errors must propagate from enrich() so the Celery wrapper can mark_failed."""
    import pytest

    with (
        patch(
            "app.config.SessionLocal",
            return_value=db_session,
        ),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.document_enricher._call_enricher_sync",
            side_effect=ValueError("Malformed JSON"),
        ),
        pytest.raises(ValueError, match="Malformed JSON"),
    ):
        from app.services.intelligence.document_enricher import enrich

        enrich(doc_with_content.id)


@pytest.mark.unit
def test_placeholder_summary_leaves_ai_summary_null(doc_with_content, db_session):
    """When the AI returns all-placeholder management_summary ('...' for every
    field), _apply_enrichment must leave doc.ai_summary as None rather than
    storing the useless placeholder JSON. The doc can then be re-enriched."""
    from app.services.intelligence.document_enricher import _apply_enrichment

    result = {
        "management_summary": {
            "legal_significance": "...",
            "required_action": "...",
            "financial_impact": "...",
        },
        "action_items": [],
    }

    doc_with_content.ai_summary = None
    _apply_enrichment(doc_with_content, result, db=db_session)

    assert doc_with_content.ai_summary is None
    assert doc_with_content.ai_summary_created_at is None


@pytest.mark.unit
def test_partial_placeholder_summary_stores_real_fields(doc_with_content, db_session):
    """When only some fields are placeholders, real fields are stored and
    placeholders are replaced with None — the doc is NOT fully rejected."""
    from app.services.intelligence.document_enricher import _apply_enrichment

    result = {
        "management_summary": {
            "legal_significance": "Gericht weist Antrag ab.",
            "required_action": "...",
            "financial_impact": "None",
        },
        "action_items": [],
    }

    doc_with_content.ai_summary = None
    _apply_enrichment(doc_with_content, result, db=db_session)

    assert doc_with_content.ai_summary is not None
    assert (
        doc_with_content.ai_summary["legal_significance"] == "Gericht weist Antrag ab."
    )
    assert doc_with_content.ai_summary["required_action"] is None
    # "None" (the string) is short enough to be a placeholder too
    assert doc_with_content.ai_summary["financial_impact"] is None


def _capture_enricher_prompt(doc) -> str:
    captured = {}

    def fake_call_json_ai(*args, **kwargs):
        from app.services.intelligence.schemas import DocumentEnrichment

        captured["user_prompt"] = kwargs.get("user_prompt", "")
        return DocumentEnrichment(document_type="correspondence")

    with patch(
        "app.services.intelligence.document_enricher.call_json_ai",
        side_effect=fake_call_json_ai,
    ):
        _call_enricher_sync(doc)
    return captured["user_prompt"]


@pytest.mark.unit
def test_call_enricher_sync_includes_settled_metadata(db_session, doc_with_content):
    """Sender, originator type and issued date from METADATA reach ENRICH as settled."""
    from datetime import datetime

    from app.models.enums import OriginatorType

    doc_with_content.sender = "Amtsgericht Ingolstadt"
    doc_with_content.originator_type = OriginatorType.COURT
    doc_with_content.issued_date = datetime(2026, 4, 30)
    db_session.commit()
    db_session.refresh(doc_with_content)

    prompt = _capture_enricher_prompt(doc_with_content)

    assert "Settled by metadata stage" in prompt
    assert "Sender: Amtsgericht Ingolstadt" in prompt
    assert "Originator type: court" in prompt
    assert "Issued date: 2026-04-30" in prompt


@pytest.mark.unit
def test_call_enricher_sync_omits_unsettled_metadata(db_session, doc_with_content):
    """No sender / unknown originator / no date -> no settled block at all."""
    from app.models.enums import OriginatorType

    doc_with_content.sender = None
    doc_with_content.originator_type = OriginatorType.UNKNOWN
    doc_with_content.issued_date = None
    db_session.commit()
    db_session.refresh(doc_with_content)

    prompt = _capture_enricher_prompt(doc_with_content)

    assert "Settled by metadata stage" not in prompt
    assert "Batch-detected actions" not in prompt


@pytest.mark.unit
def test_enrich_prompt_has_no_originator_rederivation():
    from app.services.intelligence.prompts import DOCUMENT_ENRICHER_SYSTEM

    assert "Issuers of certifying evidence" not in DOCUMENT_ENRICHER_SYSTEM
    assert "Settled by metadata stage" in DOCUMENT_ENRICHER_SYSTEM


@pytest.mark.unit
def test_apply_enrichment_keeps_issued_date_set_by_metadata(
    db_session, doc_with_content
):
    from datetime import datetime

    doc_with_content.issued_date = datetime(2026, 4, 30)
    db_session.commit()

    _apply_enrichment(doc_with_content, {"issued_date": "2020-01-01"}, db=db_session)

    assert doc_with_content.issued_date.date() == datetime(2026, 4, 30).date()


@pytest.mark.unit
def test_apply_enrichment_clears_a_stale_summary_approval(doc_with_content):
    """New summary text must not inherit the approval of the one it replaces."""
    from datetime import UTC, datetime

    doc_with_content.ai_summary = {"legal_significance": "old"}
    doc_with_content.ai_summary_approved_at = datetime.now(UTC)
    result = {
        "management_summary": {
            "legal_significance": "Die Klage wird abgewiesen.",
            "required_action": "Frist notieren.",
            "financial_impact": "Kosten trägt der Kläger.",
        }
    }
    _apply_enrichment(doc_with_content, result)

    assert (
        doc_with_content.ai_summary["legal_significance"]
        == "Die Klage wird abgewiesen."
    )
    assert doc_with_content.ai_summary_approved_at is None


@pytest.mark.unit
def test_apply_enrichment_keeps_approval_for_identical_summary(doc_with_content):
    """The re-enrich right after confirm rewrites the same text: approval stays."""
    from datetime import UTC, datetime

    summary = {
        "legal_significance": "Die Klage wird abgewiesen.",
        "required_action": "Frist notieren.",
        "financial_impact": "Kosten trägt der Kläger.",
    }
    approved = datetime.now(UTC)
    doc_with_content.ai_summary = dict(summary)
    doc_with_content.ai_summary_approved_at = approved
    _apply_enrichment(doc_with_content, {"management_summary": summary})

    assert doc_with_content.ai_summary_approved_at == approved


@pytest.mark.unit
def test_apply_enrichment_respects_user_set_fields(doc_with_content):
    from app.models.enums import DocumentType, SignificanceTier

    doc_with_content.title = "My title"
    doc_with_content.significance_tier = SignificanceTier.CRITICAL
    doc_with_content.document_type = DocumentType.MOTION
    doc_with_content.extraction_confidence = {
        "title": "user_set",
        "significance_tier": "user_set",
        "document_type": "user_set",
    }
    _apply_enrichment(
        doc_with_content,
        {
            "title": "AI title",
            "significance_tier": "informational",
            "document_type": "letter",
        },
    )

    assert doc_with_content.title == "My title"
    assert doc_with_content.significance_tier == SignificanceTier.CRITICAL
    assert doc_with_content.document_type == DocumentType.MOTION


def _prompt_for(doc, **kwargs):
    captured = {}

    def fake_call_json_ai(*args, **kw):
        from app.services.intelligence.schemas import DocumentEnrichment

        captured["user_prompt"] = kw.get("user_prompt", "")
        return DocumentEnrichment(document_type="correspondence")

    with patch(
        "app.services.intelligence.document_enricher.call_json_ai",
        side_effect=fake_call_json_ai,
    ):
        _call_enricher_sync(doc, **kwargs)
    return captured["user_prompt"]


@pytest.mark.unit
def test_call_enricher_sync_carries_the_filing_context(doc_with_content):
    block = "### Filing context (where this document was filed — not its own reference):\nCase: X\n"
    assert block in _prompt_for(doc_with_content, filing_context=block)


@pytest.mark.unit
def test_call_enricher_sync_has_no_filing_block_without_context(doc_with_content):
    assert "Filing context" not in _prompt_for(doc_with_content)


@pytest.mark.unit
def test_enrich_builds_the_filing_context_for_an_enclosure(
    db_session, doc_with_content
):
    """The enricher hands the model where the exhibit was filed, so a different
    Aktenzeichen on the page is not reported as a contradiction."""
    from app.models.database import Document
    from app.services import family_context

    parent = Document(
        title="Antrag auf Bewilligung",
        content="x",
        case_id=doc_with_content.case_id,
        originator_type=OriginatorType.OPPOSING,
    )
    db_session.add(parent)
    db_session.flush()
    doc_with_content.parent_id = parent.id
    db_session.commit()

    block = family_context.filing_context(db_session, doc_with_content)

    assert f"Case: {doc_with_content.case_id}" in block
    assert "Enclosed in: 'Antrag auf Bewilligung' (opposing)" in block
    assert "not a contradiction" in block


@pytest.mark.unit
def test_call_enricher_sync_renders_dates_in_the_configured_timezone(
    doc_with_content, monkeypatch
):
    """Mail received at 22:30 UTC is the next day in Germany; the prompt says so."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.services import timezone_service

    monkeypatch.setattr(timezone_service, "_cached_tz", ZoneInfo("Europe/Berlin"))
    doc_with_content.received_date = datetime(2026, 6, 1, 22, 30)
    doc_with_content.issued_date = datetime(2026, 6, 1, 22, 30)
    captured = {}

    def fake_call_json_ai(*args, **kwargs):
        from app.services.intelligence.schemas import DocumentEnrichment

        captured["user_prompt"] = kwargs.get("user_prompt", "")
        return DocumentEnrichment(document_type="correspondence")

    with patch(
        "app.services.intelligence.document_enricher.call_json_ai",
        side_effect=fake_call_json_ai,
    ):
        _call_enricher_sync(doc_with_content)

    assert "Received date: 2026-06-02" in captured["user_prompt"]
    assert "Issued date: 2026-06-02" in captured["user_prompt"]


def _invoice_result(**delta):
    return {
        "significance_tier": "significant",
        "document_type": "other",
        "cost_delta": {
            "kind": "invoice_court",
            "amount": 80.0,
            "direction": "outgoing",
            "description": "Kostenrechnung",
            **delta,
        },
    }


def _cost_of(db_session, doc):
    from app.models.database import LegalCost

    return (
        db_session.query(LegalCost).filter(LegalCost.source_document_id == doc.id).one()
    )


@pytest.mark.unit
def test_invoice_due_date_reaches_ledger_and_costs_due(db_session, doc_with_content):
    from datetime import UTC, datetime

    from app.services.cost_service import costs_due

    doc_with_content.issued_date = datetime(2026, 3, 1, tzinfo=UTC)
    _apply_enrichment(
        doc_with_content, _invoice_result(due_date="2026-03-20"), db=db_session
    )
    cost = _cost_of(db_session, doc_with_content)
    assert cost.due_at == datetime(2026, 3, 20, tzinfo=UTC)
    assert cost.issued_at == datetime(2026, 3, 1, tzinfo=UTC)
    due = costs_due([cost], datetime(2026, 3, 25, tzinfo=UTC))
    assert [d.cost.id for d in due] == [cost.id]
    assert due[0].overdue


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["bald", "20.03.2026", "2026-13-40", "2026-02-28"])
def test_invoice_unusable_due_date_is_ignored(db_session, doc_with_content, bad):
    from datetime import UTC, datetime

    doc_with_content.issued_date = datetime(2026, 3, 1, tzinfo=UTC)
    _apply_enrichment(doc_with_content, _invoice_result(due_date=bad), db=db_session)
    cost = _cost_of(db_session, doc_with_content)
    assert cost.due_at is None
    assert cost.amount_gross == pytest.approx(80.0)


@pytest.mark.unit
def test_reenrichment_keeps_user_set_dates(db_session, doc_with_content):
    from datetime import UTC, datetime

    doc_with_content.issued_date = datetime(2026, 3, 1, tzinfo=UTC)
    _apply_enrichment(doc_with_content, _invoice_result(), db=db_session)
    cost = _cost_of(db_session, doc_with_content)
    assert cost.due_at is None
    cost.due_at = datetime(2026, 4, 1, tzinfo=UTC)  # the user sets it
    cost.issued_at = datetime(2026, 2, 27, tzinfo=UTC)
    db_session.commit()

    _apply_enrichment(
        doc_with_content, _invoice_result(due_date="2026-03-20"), db=db_session
    )
    cost = _cost_of(db_session, doc_with_content)
    assert cost.due_at == datetime(2026, 4, 1, tzinfo=UTC)
    assert cost.issued_at == datetime(2026, 2, 27, tzinfo=UTC)
