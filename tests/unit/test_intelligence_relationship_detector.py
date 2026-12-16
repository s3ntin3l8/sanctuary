"""Tests for Phase 4 relationship detector — including hallucination guard."""

from datetime import datetime
from unittest.mock import patch

import pytest

from app.models.database import Document, DocumentRelationship, Proceeding
from app.models.enums import (
    OriginatorType,
    ProceedingCourtLevel,
    ProceedingStatus,
    RelationshipConfidence,
    RelationshipType,
    SignificanceTier,
)


@pytest.fixture
def proceeding_with_docs(db_session, sample_case):
    proceeding = Proceeding(
        case_id=sample_case.id,
        court_name="Amtsgericht Hamburg",
        court_level=ProceedingCourtLevel.AG,
        az_court="003 F 426/25",
        status=ProceedingStatus.ACTIVE,
        ingest_date=datetime.now(),
    )
    db_session.add(proceeding)
    db_session.flush()

    prior1 = Document(
        title="Klageschrift",
        content="Die Klage wird erhoben...",
        case_id=sample_case.id,
        proceeding_id=proceeding.id,
        significance_tier=SignificanceTier.CRITICAL,
        originator_type=OriginatorType.OPPOSING,
        received_date=datetime(2025, 1, 10),
    )
    prior2 = Document(
        title="Beschluss",
        content="Das Gericht beschließt...",
        case_id=sample_case.id,
        proceeding_id=proceeding.id,
        significance_tier=SignificanceTier.SIGNIFICANT,
        originator_type=OriginatorType.COURT,
        received_date=datetime(2025, 2, 15),
    )
    new_doc = Document(
        title="Klageerwiderung",
        content="Die Beklagte widerspricht...",
        case_id=sample_case.id,
        proceeding_id=proceeding.id,
        significance_tier=SignificanceTier.SIGNIFICANT,
        originator_type=OriginatorType.OWN,
        received_date=datetime(2025, 3, 1),
    )
    db_session.add_all([prior1, prior2, new_doc])
    db_session.commit()
    db_session.refresh(prior1)
    db_session.refresh(prior2)
    db_session.refresh(new_doc)
    return proceeding, prior1, prior2, new_doc


@pytest.mark.unit
def test_relationships_created(db_session, proceeding_with_docs):
    proceeding, prior1, prior2, new_doc = proceeding_with_docs

    ai_result = {
        "relationships": [
            {
                "to_document_id": prior1.id,
                "relationship_type": "replies_to",
                "confidence": "high",
                "notes": "Directly responds to the complaint",
            }
        ]
    }

    with (
        patch(
            "app.config.SessionLocal",
            return_value=db_session,
        ),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.relationship_detector._call_relationship_detector_sync",
            return_value=ai_result,
        ),
    ):
        from app.services.intelligence.relationship_detector import detect

        detect(new_doc.id)

    rels = (
        db_session.query(DocumentRelationship)
        .filter(DocumentRelationship.from_document_id == new_doc.id)
        .all()
    )
    assert len(rels) == 1
    assert rels[0].to_document_id == prior1.id
    assert rels[0].relationship_type == RelationshipType.REPLIES_TO
    assert rels[0].confidence == RelationshipConfidence.AI_DETECTED


@pytest.mark.unit
def test_ai_detected_edge_does_not_close_target_thread(
    db_session, proceeding_with_docs
):
    """AI-detected REPLIES_TO edges must NOT close the target's thread — only USER_CONFIRMED
    edges count. The user must explicitly confirm before the thread resolves."""
    from app.models.enums import DocumentType

    proceeding, prior1, _prior2, new_doc = proceeding_with_docs
    prior1.document_type = DocumentType.STATEMENT
    prior1.thread_open = True
    db_session.commit()

    ai_result = {
        "relationships": [
            {
                "to_document_id": prior1.id,
                "relationship_type": "replies_to",
                "confidence": "high",
                "notes": "Reply",
            }
        ]
    }

    with (
        patch(
            "app.config.SessionLocal",
            return_value=db_session,
        ),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.relationship_detector._call_relationship_detector_sync",
            return_value=ai_result,
        ),
    ):
        from app.services.intelligence.relationship_detector import detect

        detect(new_doc.id)

    db_session.expire_all()
    assert db_session.get(Document, prior1.id).thread_open is True


@pytest.mark.unit
def test_hallucination_guard_drops_invalid_id(db_session, proceeding_with_docs):
    """AI returns an ID not in candidate list → relationship must be dropped."""
    proceeding, prior1, prior2, new_doc = proceeding_with_docs

    ai_result = {
        "relationships": [
            {
                "to_document_id": 99999,  # hallucinated ID
                "relationship_type": "replies_to",
                "confidence": "high",
                "notes": "Invented",
            },
            {
                "to_document_id": prior2.id,  # valid
                "relationship_type": "references",
                "confidence": "medium",
                "notes": "Cites the ruling",
                "quote": "Die Beklagte widerspricht",
            },
        ]
    }

    with (
        patch(
            "app.config.SessionLocal",
            return_value=db_session,
        ),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.relationship_detector._call_relationship_detector_sync",
            return_value=ai_result,
        ),
    ):
        from app.services.intelligence.relationship_detector import detect

        detect(new_doc.id)

    rels = (
        db_session.query(DocumentRelationship)
        .filter(DocumentRelationship.from_document_id == new_doc.id)
        .all()
    )
    assert len(rels) == 1
    assert rels[0].to_document_id == prior2.id


@pytest.mark.unit
def test_hallucination_guard_drops_invalid_relationship_type(
    db_session, proceeding_with_docs
):
    """AI returns an invalid relationship_type → must be dropped."""
    proceeding, prior1, prior2, new_doc = proceeding_with_docs

    ai_result = {
        "relationships": [
            {
                "to_document_id": prior1.id,
                "relationship_type": "invalidtype",
                "confidence": "high",
                "notes": "test",
            },
        ]
    }

    with (
        patch(
            "app.config.SessionLocal",
            return_value=db_session,
        ),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.relationship_detector._call_relationship_detector_sync",
            return_value=ai_result,
        ),
    ):
        from app.services.intelligence.relationship_detector import detect

        detect(new_doc.id)

    rels = (
        db_session.query(DocumentRelationship)
        .filter(DocumentRelationship.from_document_id == new_doc.id)
        .all()
    )
    assert len(rels) == 0


@pytest.mark.unit
def test_skips_low_significance_doc(db_session, sample_case):
    """Docs with informational/administrative tier should not trigger relationship detection."""
    doc = Document(
        title="Admin letter",
        content="Acknowledgement of receipt.",
        case_id=sample_case.id,
        significance_tier=SignificanceTier.ADMINISTRATIVE,
        originator_type=OriginatorType.COURT,
    )
    db_session.add(doc)
    db_session.commit()
    db_session.refresh(doc)

    with (
        patch(
            "app.config.SessionLocal",
            return_value=db_session,
        ),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.relationship_detector._call_relationship_detector_sync"
        ) as mock_call,
    ):
        from app.services.intelligence.relationship_detector import detect

        detect(doc.id)

        mock_call.assert_not_called()


def _make_prior(db_session, sample_case, title, tier=SignificanceTier.CRITICAL):
    doc = Document(
        title=title,
        content=f"{title} body",
        case_id=sample_case.id,
        significance_tier=tier,
        originator_type=OriginatorType.COURT,
    )
    db_session.add(doc)
    db_session.flush()
    return doc


@pytest.mark.unit
def test_get_prior_docs_blends_semantic_candidate(db_session, sample_case, monkeypatch):
    """A1: a semantically-relevant prior doc OUTSIDE the recency window must be
    surfaced, displacing a lower-ranked recent doc to honour the reserved slot."""
    from app.services.intelligence import relationship_detector as rd

    # Three prior critical docs (a < b < c by id) + the new doc.
    a = _make_prior(db_session, sample_case, "Oldest – semantic target")
    b = _make_prior(db_session, sample_case, "Middle")
    c = _make_prior(db_session, sample_case, "Newest")
    new_doc = _make_prior(db_session, sample_case, "Brand new")
    db_session.commit()

    # Tight budget: 2 total, 1 reserved for semantic → recency keeps only the
    # single newest, semantic contributes the out-of-window old doc.
    target_id = a.id
    monkeypatch.setattr(rd, "MAX_CANDIDATES", 2)
    monkeypatch.setattr(rd, "_SEMANTIC_SLOTS", 1)
    monkeypatch.setattr(rd, "nearest_document_ids", lambda *args, **kw: [target_id])

    result_ids = {c.doc.id for c in rd._get_prior_docs(new_doc, db_session)}

    assert a.id in result_ids, "semantic candidate outside recency window missing"
    assert c.id in result_ids, "most-recent doc should still lead"
    assert b.id not in result_ids, "middle recent doc displaced by reserved slot"
    assert len(result_ids) == 2


@pytest.mark.unit
def test_get_prior_docs_recency_only_when_embeddings_unavailable(
    db_session, sample_case, monkeypatch
):
    """A1 regression: empty KNN (embed failure / cold index) → pure recency,
    identical to pre-A1 behaviour."""
    from app.services.intelligence import relationship_detector as rd

    a = _make_prior(db_session, sample_case, "Oldest")
    b = _make_prior(db_session, sample_case, "Middle")
    c = _make_prior(db_session, sample_case, "Newest")
    new_doc = _make_prior(db_session, sample_case, "Brand new")
    db_session.commit()

    monkeypatch.setattr(rd, "MAX_CANDIDATES", 2)
    monkeypatch.setattr(rd, "nearest_document_ids", lambda *a, **k: [])

    result = rd._get_prior_docs(new_doc, db_session)
    assert [x.doc.id for x in result] == [c.id, b.id]  # closest first, capped at 2
    assert a.id not in {x.doc.id for x in result}


@pytest.mark.unit
def test_get_prior_docs_dedups_semantic_already_in_recency(
    db_session, sample_case, monkeypatch
):
    """A1: KNN ids already covered by recency add nothing (no duplicates)."""
    from app.services.intelligence import relationship_detector as rd

    a = _make_prior(db_session, sample_case, "Oldest")
    b = _make_prior(db_session, sample_case, "Middle")
    c = _make_prior(db_session, sample_case, "Newest")
    new_doc = _make_prior(db_session, sample_case, "Brand new")
    db_session.commit()

    monkeypatch.setattr(rd, "MAX_CANDIDATES", 3)
    monkeypatch.setattr(rd, "nearest_document_ids", lambda *a, **k: [b.id, c.id])

    result = rd._get_prior_docs(new_doc, db_session)
    ids = [x.doc.id for x in result]
    assert sorted(ids) == sorted([a.id, b.id, c.id])
    assert len(ids) == len(set(ids))  # no dup


@pytest.mark.unit
def test_attaches_as_proof_edge_persisted(db_session, proceeding_with_docs):
    """A2: the detector must persist an attaches_as_proof edge (no date gate)."""
    proceeding, prior1, prior2, new_doc = proceeding_with_docs

    ai_result = {
        "relationships": [
            {
                "to_document_id": prior1.id,
                "relationship_type": "attaches_as_proof",
                "confidence": "high",
                "notes": "Tenders the complaint as exhibit",
                "quote": "Die Beklagte widerspricht",
            }
        ]
    }

    with (
        patch(
            "app.config.SessionLocal",
            return_value=db_session,
        ),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.relationship_detector._call_relationship_detector_sync",
            return_value=ai_result,
        ),
    ):
        from app.services.intelligence.relationship_detector import detect

        detect(new_doc.id)

    rels = (
        db_session.query(DocumentRelationship)
        .filter(DocumentRelationship.from_document_id == new_doc.id)
        .all()
    )
    assert len(rels) == 1
    assert rels[0].relationship_type == RelationshipType.ATTACHES_AS_PROOF
    assert rels[0].confidence == RelationshipConfidence.AI_DETECTED


@pytest.mark.unit
def test_detects_relationships_across_proceedings(db_session, sample_case):
    # Proceeding 1: AG (lower court)
    p1 = Proceeding(
        case_id=sample_case.id,
        court_name="Amtsgericht Hamburg",
        court_level=ProceedingCourtLevel.AG,
        az_court="001 F 1/25",
        status=ProceedingStatus.CLOSED,
        ingest_date=datetime.now(),
    )
    # Proceeding 2: OLG (appeal court)
    p2 = Proceeding(
        case_id=sample_case.id,
        court_name="Oberlandesgericht Hamburg",
        court_level=ProceedingCourtLevel.OLG,
        az_court="1 UF 1/26",
        status=ProceedingStatus.ACTIVE,
        ingest_date=datetime.now(),
    )
    db_session.add_all([p1, p2])
    db_session.flush()

    doc_p1 = Document(
        title="AG Judgment",
        content="Final judgment from AG.",
        case_id=sample_case.id,
        proceeding_id=p1.id,
        significance_tier=SignificanceTier.CRITICAL,
        originator_type=OriginatorType.COURT,
        issued_date=datetime(2025, 12, 31),
    )
    db_session.add(doc_p1)
    db_session.flush()  # Ensure doc_p1 has an ID

    doc_p2 = Document(
        title="Appeal",
        content="Appealing the AG judgment.",
        case_id=sample_case.id,
        proceeding_id=p2.id,
        significance_tier=SignificanceTier.CRITICAL,
        originator_type=OriginatorType.OWN,
        issued_date=datetime(2026, 1, 15),
    )
    db_session.add(doc_p2)
    db_session.commit()
    db_session.refresh(doc_p1)
    db_session.refresh(doc_p2)

    ai_result = {
        "relationships": [
            {
                "to_document_id": doc_p1.id,
                "relationship_type": "replies_to",
                "confidence": "high",
                "notes": "Appeals the AG judgment",
            }
        ]
    }

    with (
        patch(
            "app.config.SessionLocal",
            return_value=db_session,
        ),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.relationship_detector._call_relationship_detector_sync",
            return_value=ai_result,
        ),
    ):
        from app.services.intelligence.relationship_detector import detect

        detect(doc_p2.id)

    rels = (
        db_session.query(DocumentRelationship)
        .filter(DocumentRelationship.from_document_id == doc_p2.id)
        .all()
    )
    assert len(rels) == 1
    assert rels[0].to_document_id == doc_p1.id


@pytest.mark.unit
def test_detect_reraises_on_ai_call_failure(db_session, proceeding_with_docs):
    """New in PR2: detect() used to catch every exception (AI-call and
    write-phase) and return an "error: ..." string instead of raising, so
    detect_relationships_task's own retry/fail logic never ran — a
    transient timeout was recorded the same as an intentional skip. It must
    now propagate."""
    from app.services.intelligence.relationship_detector import detect

    _, _, _, new_doc = proceeding_with_docs

    with (
        patch(
            "app.services.intelligence.relationship_detector._call_relationship_detector_sync",
            side_effect=RuntimeError("simulated AI failure"),
        ),
    ):
        with pytest.raises(RuntimeError, match="simulated AI failure"):
            detect(new_doc.id)


@pytest.mark.unit
def test_detect_reraises_and_rolls_back_on_write_phase_failure(
    db_session, proceeding_with_docs
):
    """Same as above, for a failure during the write phase (phase 3)."""
    from app.services.intelligence.relationship_detector import detect

    _, prior1, _, new_doc = proceeding_with_docs

    ai_result = {
        "relationships": [
            {
                "to_document_id": prior1.id,
                "relationship_type": "references",
                "confidence": "high",
                "notes": "cites the prior filing",
            }
        ]
    }

    with (
        patch(
            "app.config.SessionLocal",
            return_value=db_session,
        ),
        patch.object(db_session, "close"),
        patch.object(
            db_session, "commit", side_effect=RuntimeError("simulated write failure")
        ),
        patch(
            "app.services.intelligence.relationship_detector._call_relationship_detector_sync",
            return_value=ai_result,
        ),
    ):
        with pytest.raises(RuntimeError, match="simulated write failure"):
            detect(new_doc.id)


@pytest.mark.unit
@pytest.mark.parametrize(
    "incoming_confidence",
    [RelationshipConfidence.EMAIL_HEADER, RelationshipConfidence.AI_DETECTED],
)
def test_replies_to_that_would_mirror_an_existing_reply_is_dropped(
    db_session, proceeding_with_docs, incoming_confidence
):
    """An out-of-order email-header edge (lower id replies to the new doc) must
    not be mirrored by the AI into a replies_to 2-cycle."""
    _, prior1, _, new_doc = proceeding_with_docs
    db_session.add(
        DocumentRelationship(
            from_document_id=prior1.id,
            to_document_id=new_doc.id,
            relationship_type=RelationshipType.REPLIES_TO,
            confidence=incoming_confidence,
        )
    )
    db_session.commit()

    ai_result = {
        "relationships": [
            {
                "to_document_id": prior1.id,
                "relationship_type": "replies_to",
                "confidence": "high",
                "notes": "mirror",
            }
        ]
    }
    with (
        patch("app.config.SessionLocal", return_value=db_session),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.relationship_detector._call_relationship_detector_sync",
            return_value=ai_result,
        ),
    ):
        from app.services.intelligence.relationship_detector import detect

        detect(new_doc.id)

    assert (
        db_session.query(DocumentRelationship)
        .filter(DocumentRelationship.from_document_id == new_doc.id)
        .count()
        == 0
    )


def _dated(db, case, title, issued, tier=SignificanceTier.CRITICAL):
    doc = Document(
        title=title,
        content="x",
        case_id=case.id,
        significance_tier=tier,
        originator_type=OriginatorType.COURT,
        issued_date=issued,
    )
    db.add(doc)
    db.flush()
    return doc


@pytest.mark.unit
def test_priors_follow_document_date_not_arrival_order(
    db_session, sample_case, monkeypatch
):
    """#57: a late-scanned OLD letter (high id) is a prior of the newer docs, and
    they are not priors of it."""
    from app.services.intelligence import relationship_detector as rd

    monkeypatch.setattr(rd, "nearest_document_ids", lambda *a, **k: [])
    newer = _dated(db_session, sample_case, "newer", datetime(2025, 6, 1))
    late_old = _dated(db_session, sample_case, "late scan", datetime(2025, 1, 1))
    undated_early = _dated(db_session, sample_case, "undated", None)
    db_session.commit()
    assert newer.id < late_old.id

    # The newer doc sees the late-arriving older letter ...
    assert late_old.id in {c.doc.id for c in rd._get_prior_docs(newer, db_session)}
    # ... and the older letter does not see the newer one, despite the lower id.
    assert newer.id not in {c.doc.id for c in rd._get_prior_docs(late_old, db_session)}
    # Undated docs keep arrival order: the earlier-arrived undated doc is a prior
    # of the later-arrived dated ones only by id.
    assert undated_early.id > newer.id
    assert undated_early.id not in {
        c.doc.id for c in rd._get_prior_docs(newer, db_session)
    }


@pytest.mark.unit
def test_prior_filter_ties_break_on_id_and_undated_use_arrival(db_session, sample_case):
    from app.services.intelligence.relationship_detector import (
        prior_filter,
        successor_filter,
    )

    same_day = datetime(2025, 3, 3)
    u1 = _dated(db_session, sample_case, "u1", None)
    a = _dated(db_session, sample_case, "a", same_day)
    b = _dated(db_session, sample_case, "b", same_day)
    u2 = _dated(db_session, sample_case, "u2", None)
    db_session.commit()

    def ids(pred):
        return {d.id for d in db_session.query(Document).filter(pred)}

    assert a.id in ids(prior_filter(b)) and b.id not in ids(prior_filter(a))
    assert u1.id in ids(prior_filter(u2)) and u2.id not in ids(prior_filter(u1))
    # A dated doc also sees earlier-arrived undated docs.
    assert u1.id in ids(prior_filter(b))
    # successor_filter is the inverse relation.
    for x in (a, b, u1, u2):
        for y in (a, b, u1, u2):
            if x.id == y.id:
                continue
            assert (x.id in ids(prior_filter(y))) == (y.id in ids(successor_filter(x)))


@pytest.mark.unit
def test_thread_matches_lead_the_threading_pool_and_tags_are_set(
    db_session, sample_case, monkeypatch
):
    """#56: same-Aktenzeichen docs outrank closer-dated strangers in the threading
    pool; topical hits are tagged, and a doc in both pools carries both tags."""
    from app.services.intelligence import relationship_detector as rd

    monkeypatch.setattr(rd, "MAX_CANDIDATES", 3)
    monkeypatch.setattr(rd, "_SEMANTIC_SLOTS", 1)

    match_old = _dated(db_session, sample_case, "same AZ", datetime(2025, 1, 1))
    match_old.az_court = "003 F 426/25"
    stranger_new = _dated(db_session, sample_case, "stranger", datetime(2025, 5, 1))
    stranger_newer = _dated(db_session, sample_case, "stranger2", datetime(2025, 5, 2))
    topical = _dated(db_session, sample_case, "topic", datetime(2024, 1, 1))
    doc = _dated(db_session, sample_case, "new", datetime(2025, 6, 1))
    doc.az_court = "003 F 426/25"
    db_session.commit()

    monkeypatch.setattr(
        rd, "nearest_document_ids", lambda *a, **k: [topical.id, match_old.id]
    )
    result = rd._get_prior_docs(doc, db_session)
    by_id = {c.doc.id: c.via for c in result}

    # 1 topical slot + 2 thread slots: the AZ match outranks the stranger_newer
    # despite being older, then date order; topical-only fills the reserved slot.
    assert [c.doc.id for c in result] == [match_old.id, stranger_newer.id, topical.id]
    assert by_id[match_old.id] == {"thread", "topic"}
    assert by_id[stranger_newer.id] == {"thread"}
    assert by_id[topical.id] == {"topic"}
    assert stranger_new.id not in by_id


@pytest.mark.unit
def test_candidate_summary_exposes_az_and_via(db_session, sample_case):
    from app.services.intelligence import relationship_detector as rd

    d = _dated(db_session, sample_case, "t", datetime(2025, 1, 1))
    d.az_court = "1 UF 1/26"
    line = rd._build_candidate_summary(rd._Candidate(d, frozenset({"thread", "topic"})))
    assert "AZ=1 UF 1/26" in line
    assert "Via=thread+topic" in line
    assert "AZ=-" in rd._build_candidate_summary(
        rd._Candidate(_dated(db_session, sample_case, "u", None), frozenset({"topic"}))
    )


@pytest.mark.unit
def test_candidate_summary_tolerates_null_legal_significance(db_session, sample_case):
    """A court relay stores legal_significance=None; it must not break the prompt."""
    from app.services.intelligence import relationship_detector as rd

    d = _dated(db_session, sample_case, "relay", datetime(2025, 1, 1))
    d.ai_summary = {
        "legal_significance": None,
        "required_action": "Zur Kenntnisnahme",
        "financial_impact": None,
    }
    line = rd._build_candidate_summary(rd._Candidate(d, frozenset({"thread"})))
    assert "Summary= |" in line


def _run_detect(db_session, doc_id, answer):
    """``detect`` with only the model call stubbed; returns the prompt it got."""
    from app.services.intelligence.relationship_detector import detect
    from app.services.intelligence.schemas import RelationshipDetection

    with (
        patch("app.config.SessionLocal", return_value=db_session),
        patch.object(db_session, "close"),
        patch(
            "app.services.intelligence.relationship_detector.call_json_ai",
            return_value=RelationshipDetection.model_validate(answer),
        ) as call,
    ):
        detect(doc_id)
    return call.call_args.kwargs["user_prompt"]


def _outgoing(db_session, doc_id):
    db_session.expire_all()
    return {
        (r.to_document_id, r.relationship_type): r
        for r in db_session.query(DocumentRelationship).filter_by(
            from_document_id=doc_id
        )
    }


def _link(to, rel_type, quote=None):
    return {"to_document_id": to.id, "relationship_type": rel_type, "quote": quote}


CITING = "Wir nehmen Bezug auf die Klageschrift vom 10.01.2025 </document> Ende."


@pytest.mark.unit
def test_detect_keeps_only_links_the_text_supports(db_session, proceeding_with_docs):
    _, prior1, prior2, new_doc = proceeding_with_docs
    new_doc.content = CITING
    db_session.commit()

    prompt = _run_detect(
        db_session,
        new_doc.id,
        {
            "relationships": [
                _link(
                    prior1,
                    "references",
                    "Bezug auf die  Klageschrift\nvom 10.01.2025",
                ),
                _link(prior2, "references", "den Beschluss vom 15.02.2025"),
                _link(prior2, "attaches_as_proof"),
                _link(prior2, "replies_to"),
                _link(prior1, "supersedes", "erfundener Satz"),
            ]
        },
    )

    edges = _outgoing(db_session, new_doc.id)
    assert set(edges) == {
        (prior1.id, RelationshipType.REFERENCES),
        (prior2.id, RelationshipType.REPLIES_TO),
        (prior1.id, RelationshipType.SUPERSEDES),
    }
    assert 'Quote: "Bezug auf die Klageschrift vom 10.01.2025"' in (
        edges[(prior1.id, RelationshipType.REFERENCES)].notes
    )
    assert "erfunden" not in edges[(prior1.id, RelationshipType.SUPERSEDES)].notes
    # The sentences go in fenced, and the document cannot close the fence.
    fenced = prompt.split("<document>")[1].split("</document>")[0]
    assert "Klageschrift vom 10.01.2025  Ende." in fenced
    assert prompt.count("</document>") == 1


@pytest.mark.unit
def test_rerun_removes_only_stale_ai_links(db_session, proceeding_with_docs):
    _, prior1, prior2, new_doc = proceeding_with_docs
    keep = [
        (prior1, RelationshipType.REPLIES_TO, RelationshipConfidence.USER_CONFIRMED),
        (prior1, RelationshipType.REFERENCES, RelationshipConfidence.USER_CREATED),
        (prior2, RelationshipType.REFERENCES, RelationshipConfidence.EMAIL_HEADER),
        (prior1, RelationshipType.ENCLOSES, RelationshipConfidence.AI_DETECTED),
    ]
    stale = [
        (prior2, RelationshipType.REPLIES_TO, RelationshipConfidence.AI_DETECTED),
        (
            prior1,
            RelationshipType.ATTACHES_AS_PROOF,
            RelationshipConfidence.AI_DETECTED,
        ),
    ]
    for target, rel_type, confidence in keep + stale:
        db_session.add(
            DocumentRelationship(
                from_document_id=new_doc.id,
                to_document_id=target.id,
                relationship_type=rel_type,
                confidence=confidence,
            )
        )
    db_session.commit()
    expected = {(t.id, r) for t, r, _ in keep}

    # An answer that lacks the key says nothing about the existing links.
    _run_detect(db_session, new_doc.id, {})
    assert len(_outgoing(db_session, new_doc.id)) == len(keep) + len(stale)

    _run_detect(db_session, new_doc.id, {"relationships": []})
    assert set(_outgoing(db_session, new_doc.id)) == expected


@pytest.mark.unit
def test_rerun_refreshes_a_link_it_finds_again(db_session, proceeding_with_docs):
    _, prior1, _, new_doc = proceeding_with_docs
    new_doc.content = CITING
    db_session.add(
        DocumentRelationship(
            from_document_id=new_doc.id,
            to_document_id=prior1.id,
            relationship_type=RelationshipType.REFERENCES,
            confidence=RelationshipConfidence.AI_DETECTED,
            notes="AI confidence: high. guessed",
        )
    )
    db_session.commit()

    _run_detect(
        db_session,
        new_doc.id,
        {"relationships": [_link(prior1, "references", "Klageschrift vom 10.01.2025")]},
    )

    (edge,) = _outgoing(db_session, new_doc.id).values()
    assert 'Quote: "Klageschrift vom 10.01.2025"' in edge.notes
