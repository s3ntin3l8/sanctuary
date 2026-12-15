"""BATCH_ANALYSIS corrects an enclosure's originator_type to the named side."""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from app.models.database import Document, IngestBatch
from app.models.enums import (
    DocumentRole,
    DocumentType,
    IngestBatchSourceType,
    IngestBatchStatus,
    OriginatorType,
)
from app.services.case_service import set_case_opposing_parties
from app.services.intelligence import document_enricher
from app.services.intelligence.batch_analyzer import analyze
from app.services.intelligence.schemas import DocumentEnrichment
from app.services.user_settings_service import set_party_identity

OWN_FIRM = "Kanzlei Birkenfeld"
OPPOSING = "Sabine Quellmalz"


def _setup(
    db_session,
    sample_case,
    monkeypatch,
    *,
    current,
    attributed,
    marks=None,
    parties=True,
    own_parties=(OWN_FIRM,),
    sender=None,
    doc_type=None,
    encl_case="same",
    legacy=False,
):
    if parties:
        set_party_identity(
            {"own_self": "Anton Fichtel", "own_parties": list(own_parties)}, db_session
        )
        set_case_opposing_parties(sample_case.id, [OPPOSING], db_session)
    batch = IngestBatch(
        source_type=IngestBatchSourceType.EMAIL,
        sender_email="kanzlei@example.test",
        subject="Weitergeleitet",
        case_id=sample_case.id,
        status=IngestBatchStatus.OPEN,
        received_at=datetime.now(UTC),
    )
    db_session.add(batch)
    db_session.flush()
    cover = Document(
        title="Cover.pdf",
        content="Anbei übersende ich den Schriftsatz.",
        case_id=sample_case.id,
        ingest_batch_id=batch.id,
    )
    encl = Document(
        title="Antrag.pdf",
        content="Es wird beantragt, den Antrag abzuweisen.",
        case_id=sample_case.id if encl_case == "same" else encl_case,
        ingest_batch_id=batch.id,
        originator_type=current,
        extraction_confidence=marks,
        sender=sender,
        document_type=doc_type,
    )
    db_session.add_all([cover, encl])
    db_session.commit()

    def fake_call(docs, batch_id, **kwargs):
        if legacy:
            return {
                "cover_letter_doc_id": cover.id,
                "is_cover_letter": True,
                "enclosed_descriptions": [
                    {
                        "description": "Antrag",
                        "matched_filename": encl.title,
                        "attributed_originator": attributed,
                        "originator_type": "unknown",
                    }
                ],
            }
        return {
            "bundles": [
                {
                    "cover_letter_doc_id": cover.id,
                    "enclosed": [
                        {
                            "description": "Antrag",
                            "matched_filename": encl.title,
                            "attributed_originator": attributed,
                            "originator_type": "unknown",
                        }
                    ],
                }
            ]
        }

    monkeypatch.setattr(
        "app.services.intelligence.batch_analyzer._call_batch_analyzer_sync",
        fake_call,
    )
    monkeypatch.setattr("app.config.SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    analyze(batch.id)
    db_session.refresh(encl)
    assert encl.role == DocumentRole.ENCLOSURE
    return encl


@pytest.mark.integration
@pytest.mark.parametrize(
    ("current", "attributed", "expected"),
    [
        (OriginatorType.OWN, OPPOSING, OriginatorType.OPPOSING),
        (OriginatorType.OPPOSING, OWN_FIRM, OriginatorType.OWN),
        # reversed first/last name
        (OriginatorType.OWN, "Quellmalz Sabine", OriginatorType.OPPOSING),
        (OriginatorType.OWN, "Quellmalz, Sabine", OriginatorType.OPPOSING),
        # already consistent
        (OriginatorType.OPPOSING, OPPOSING, OriginatorType.OPPOSING),
        # unknown name: nothing changes
        (OriginatorType.OWN, "Fremde Person", OriginatorType.OWN),
    ],
)
def test_originator_type_follows_named_side(
    db_session, sample_case, monkeypatch, current, attributed, expected
):
    encl = _setup(
        db_session, sample_case, monkeypatch, current=current, attributed=attributed
    )
    assert encl.originator_type == expected


@pytest.mark.integration
@pytest.mark.parametrize("mark", ["user_set", "email_header"])
def test_marked_originator_type_is_kept(db_session, sample_case, monkeypatch, mark):
    encl = _setup(
        db_session,
        sample_case,
        monkeypatch,
        current=OriginatorType.OWN,
        attributed=OPPOSING,
        marks={"originator_type": mark},
    )
    assert encl.originator_type == OriginatorType.OWN


@pytest.mark.integration
def test_no_configured_parties_keeps_value(db_session, sample_case, monkeypatch):
    encl = _setup(
        db_session,
        sample_case,
        monkeypatch,
        current=OriginatorType.OWN,
        attributed=OPPOSING,
        parties=False,
    )
    assert encl.originator_type == OriginatorType.OWN


@pytest.mark.integration
def test_name_on_both_sides_keeps_value(db_session, sample_case, monkeypatch):
    encl = _setup(
        db_session,
        sample_case,
        monkeypatch,
        current=OriginatorType.OWN,
        attributed=OPPOSING,
        own_parties=(OPPOSING,),
    )
    assert encl.originator_type == OriginatorType.OWN


@pytest.mark.integration
def test_confirmed_court_document_is_kept(db_session, sample_case, monkeypatch):
    encl = _setup(
        db_session,
        sample_case,
        monkeypatch,
        current=OriginatorType.OWN,
        attributed=OPPOSING,
        doc_type=DocumentType.RULING,
    )
    assert encl.originator_type == OriginatorType.OWN


@pytest.mark.integration
def test_enrich_prompt_carries_corrected_originator(
    db_session, sample_case, monkeypatch
):
    encl = _setup(
        db_session,
        sample_case,
        monkeypatch,
        current=OriginatorType.OWN,
        attributed=OPPOSING,
    )
    prompts: list[str] = []

    def fake(**kwargs):
        prompts.append(kwargs["user_prompt"])
        return DocumentEnrichment(title="Antrag", significance_tier="significant")

    with patch.object(document_enricher, "call_json_ai", side_effect=fake):
        document_enricher._call_enricher_sync(encl)
    assert "Originator type: opposing" in prompts[0]
    assert "Originator type: own" not in prompts[0]


@pytest.mark.integration
def test_correction_log_has_no_names(db_session, sample_case, monkeypatch, caplog):
    caplog.set_level("INFO")
    _setup(
        db_session,
        sample_case,
        monkeypatch,
        current=OriginatorType.OWN,
        attributed=OPPOSING,
    )
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "corrected own→opposing" in logged
    assert "Quellmalz" not in logged


@pytest.mark.integration
@pytest.mark.parametrize("encl_case", [None, "_TRIAGE"])
def test_enclosure_inheriting_its_case_is_corrected(
    db_session, sample_case, monkeypatch, encl_case
):
    """The enclosure has no real case until the family propagates it."""
    encl = _setup(
        db_session,
        sample_case,
        monkeypatch,
        current=OriginatorType.OWN,
        attributed=OPPOSING,
        encl_case=encl_case,
    )
    assert encl.case_id == sample_case.id
    assert encl.originator_type == OriginatorType.OPPOSING


@pytest.mark.integration
def test_legacy_format_is_corrected(db_session, sample_case, monkeypatch):
    encl = _setup(
        db_session,
        sample_case,
        monkeypatch,
        current=OriginatorType.OWN,
        attributed=OPPOSING,
        legacy=True,
    )
    assert encl.originator_type == OriginatorType.OPPOSING
