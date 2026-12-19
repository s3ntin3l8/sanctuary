"""/api/v1/triage: feed, bundle actions, routing to cases, sub-groups."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.database import (
    ActionItem,
    Case,
    Document,
    IngestBatch,
    Proceeding,
    User,
)
from app.models.enums import (
    ActionItemType,
    CaseStatus,
    DocumentRole,
    DocumentStatus,
    IngestBatchSourceType,
    IngestBatchStatus,
    PipelineState,
    ProceedingCourtLevel,
    ProceedingStatus,
)
from app.services.triage_bundles import triage_keys

pytestmark = pytest.mark.integration

client = TestClient(app)


def _admin(db):
    return db.query(User).filter_by(email="admin@localhost").one()


def _batch(
    db,
    owner_id,
    subject="Klageerwiderung",
    docs=2,
    state=PipelineState.COMPLETED,
    case_id="_TRIAGE",
    source_type=IngestBatchSourceType.EMAIL,
):
    batch = IngestBatch(
        owner_id=owner_id,
        source_type=source_type,
        subject=subject,
        sender_email="kanzlei@example.com",
        status=IngestBatchStatus.OPEN,
        case_id=case_id if case_id != "_TRIAGE" else None,
    )
    db.add(batch)
    db.flush()
    created = []
    for i in range(docs):
        doc = Document(
            title=f"{subject} {i + 1}",
            owner_id=owner_id,
            case_id=case_id,
            ingest_batch_id=batch.id,
            pipeline_state=state,
            page_count=3,
            needs_review=True,
            review_reasons=["pending_confirmation"],
        )
        db.add(doc)
        created.append(doc)
    db.commit()
    return batch, created


# --- Feed --------------------------------------------------------------------


def test_feed_lists_bundles_with_stats_and_pickers(db_session, sample_case):
    admin = _admin(db_session)
    db_session.add(
        Proceeding(
            case_id=sample_case.id,
            court_name="AG Hamburg",
            court_level=ProceedingCourtLevel.AG,
            status=ProceedingStatus.ACTIVE,
        )
    )
    batch, docs = _batch(db_session, admin.id)
    db_session.add(
        ActionItem(
            case_id="_TRIAGE",
            source_document_id=docs[0].id,
            title="Frist",
            action_type=ActionItemType.DEADLINE,
            due_date=datetime.now(UTC) + timedelta(days=5),
        )
    )
    db_session.commit()

    body = client.get("/api/v1/triage").json()
    (bundle,) = body["bundles"]
    assert bundle["key"] == f"batch-{batch.id}"
    assert bundle["status"] == "needs_classification"
    assert bundle["pipeline"]["counts"]["completed"] == 2
    assert bundle["doc_count"] == 2
    assert bundle["total_pages"] == 6
    assert bundle["lead_doc_id"] in {d.id for d in docs}
    assert {d["id"] for d in bundle["documents"]} == {d.id for d in docs}
    assert len(bundle["sub_groups"]) >= 1
    assert body["stats"]["pending"] == 1
    assert body["stats"]["needs_classification"] == 1
    assert [c["id"] for c in body["cases"]] == [sample_case.id]
    assert body["proceedings"][0]["label"].startswith("AG Hamburg")
    # every state is listed, so a chip for one that just left the queue keeps its label
    assert [o["value"] for o in body["filter_options"]["pipeline"]] == [
        "ready",
        "review_metadata",
        "processing",
        "failed",
    ]


def test_case_filter_options_carry_titles_and_a_no_case_option(db_session, sample_case):
    admin = _admin(db_session)
    routed, _ = _batch(db_session, admin.id, subject="Routed", case_id=sample_case.id)
    loose, _ = _batch(db_session, admin.id, subject="Loose")

    body = client.get("/api/v1/triage").json()
    by_key = {b["key"]: b for b in body["bundles"]}
    assert by_key[f"batch-{routed.id}"]["confirmed_case_title"] == sample_case.title
    assert by_key[f"batch-{loose.id}"]["confirmed_case_title"] is None
    cases = body["filter_options"]["cases"]
    assert cases[0] == {"value": "none", "label": "No case", "detail": None}
    assert {
        "value": sample_case.id,
        "label": sample_case.id,
        "detail": sample_case.title,
    } in cases

    only_loose = client.get("/api/v1/triage", params={"case_id": "none"}).json()
    assert [b["key"] for b in only_loose["bundles"]] == [f"batch-{loose.id}"]
    only_routed = client.get(
        "/api/v1/triage", params={"case_id": sample_case.id}
    ).json()
    assert [b["key"] for b in only_routed["bundles"]] == [f"batch-{routed.id}"]


def test_proceeding_filter_options_lead_with_the_aktenzeichen(db_session, sample_case):
    admin = _admin(db_session)
    proceeding = Proceeding(
        case_id=sample_case.id,
        court_name="Amtsgericht Ingolstadt",
        az_court="3 F 1221/26",
        court_level=ProceedingCourtLevel.AG,
        status=ProceedingStatus.ACTIVE,
    )
    db_session.add(proceeding)
    db_session.flush()
    batch, _ = _batch(db_session, admin.id, case_id=sample_case.id)
    batch.proceeding_id = proceeding.id
    _batch(db_session, admin.id, subject="Unfiled")
    db_session.commit()

    options = client.get("/api/v1/triage").json()["filter_options"]["proceedings"]
    assert options == [
        {"value": "unassigned", "label": "Unassigned", "detail": None},
        {
            "value": str(proceeding.id),
            "label": "3 F 1221/26",
            "detail": "Amtsgericht Ingolstadt",
        },
    ]


def test_a_malformed_proceeding_filter_matches_nothing(db_session):
    _batch(db_session, _admin(db_session).id)

    for value in ("abc", "9" * 5000):
        r = client.get("/api/v1/triage", params={"proceeding_id": value})
        assert r.status_code == 200
        assert r.json()["bundles"] == []


def test_case_option_title_is_re_derived_when_the_stored_one_echoes_the_id(
    db_session, sample_case
):
    sample_case.title = sample_case.id
    batch, _ = _batch(
        db_session,
        _admin(db_session).id,
        subject=f"{sample_case.id} Mahnbescheid Müller",
        case_id=sample_case.id,
    )
    db_session.commit()

    body = client.get("/api/v1/triage").json()
    (option,) = [
        o for o in body["filter_options"]["cases"] if o["value"] == sample_case.id
    ]
    (bundle,) = body["bundles"]
    assert option["detail"] == bundle["confirmed_case_title"]
    assert option["detail"] != sample_case.id


def test_bundle_title_is_the_subject_for_mail_and_the_lead_for_scans(db_session):
    admin = _admin(db_session)
    _batch(db_session, admin.id, subject="Mail subject", docs=1)
    scan, (scanned,) = _batch(
        db_session,
        admin.id,
        subject="2026-09-01 scan_0019.pdf",
        docs=1,
        source_type=IngestBatchSourceType.SCAN,
    )
    scanned.title = "Antrag auf Bewilligung von Verfahrenskostenhilfe"
    scan2, _ = _batch(
        db_session,
        admin.id,
        subject="two-letter-scan.pdf",
        docs=2,
        source_type=IngestBatchSourceType.SCAN,
    )
    db_session.commit()

    titles = {
        b["subject"]: b["title"] for b in client.get("/api/v1/triage").json()["bundles"]
    }

    assert titles["Mail subject"] == "Mail subject"
    assert (
        titles["2026-09-01 scan_0019.pdf"]
        == "Antrag auf Bewilligung von Verfahrenskostenhilfe"
    )
    assert titles["two-letter-scan.pdf"].endswith("(+1 more)")


def test_feed_filters_by_pipeline_state(db_session):
    admin = _admin(db_session)
    _batch(db_session, admin.id, "Ready")
    failed, _ = _batch(db_session, admin.id, "Broken", state=PipelineState.FAILED)
    body = client.get("/api/v1/triage", params={"pipeline_filter": ["failed"]}).json()
    assert [b["key"] for b in body["bundles"]] == [f"batch-{failed.id}"]
    assert body["bundles"][0]["status"] == "stuck"
    assert body["bundles"][0]["pipeline"]["failed_error"]


# --- Dismiss / delete / retry ------------------------------------------------


def test_dismiss_and_delete_bundle(db_session):
    admin = _admin(db_session)
    a, _ = _batch(db_session, admin.id, "A")
    b, _ = _batch(db_session, admin.id, "B")
    assert client.post(f"/api/v1/triage/bundles/{a.id}/dismiss").status_code == 204
    assert client.delete(f"/api/v1/triage/bundles/{b.id}").status_code == 204
    assert client.get("/api/v1/triage").json()["bundles"] == []
    assert client.post("/api/v1/triage/bundles/999999/dismiss").status_code == 404


def test_archive_one_doc_keeps_bundle_with_the_rest(db_session):
    admin = _admin(db_session)
    batch, docs = _batch(db_session, admin.id, docs=2)
    resp = client.post(f"/api/v1/triage/documents/{docs[0].id}/dismiss")
    assert resp.status_code == 204
    (bundle,) = client.get("/api/v1/triage").json()["bundles"]
    assert bundle["key"] == f"batch-{batch.id}"
    assert [d["id"] for d in bundle["documents"]] == [docs[1].id]
    assert bundle["lead_doc_id"] == docs[1].id
    assert bundle["sub_groups"][0]["doc_ids"] == [docs[1].id]


def test_delete_one_doc_refuses_while_in_flight(db_session):
    admin = _admin(db_session)
    _, docs = _batch(db_session, admin.id, docs=2)
    from app.models.database import DocumentPipelineStage
    from app.models.enums import PipelineStage, StageStatus

    db_session.add(
        DocumentPipelineStage(
            document_id=docs[0].id,
            stage=PipelineStage.ENRICH,
            status=StageStatus.RUNNING,
        )
    )
    db_session.commit()
    resp = client.delete(f"/api/v1/triage/documents/{docs[0].id}")
    assert resp.status_code == 409
    assert resp.json()["code"] == "in_flight"
    assert client.delete(f"/api/v1/triage/documents/{docs[1].id}").status_code == 204


def test_delete_refuses_in_flight_bundle(db_session):
    admin = _admin(db_session)
    batch, docs = _batch(db_session, admin.id, state=PipelineState.RUNNING)
    from app.models.database import DocumentPipelineStage
    from app.models.enums import PipelineStage, StageStatus

    db_session.add(
        DocumentPipelineStage(
            document_id=docs[0].id,
            stage=PipelineStage.ENRICH,
            status=StageStatus.RUNNING,
        )
    )
    db_session.commit()
    resp = client.delete(f"/api/v1/triage/bundles/{batch.id}")
    assert resp.status_code == 409
    assert resp.json()["code"] == "in_flight"


def test_batch_dismiss_archives_owned_and_skips_unknown(db_session):
    admin = _admin(db_session)
    a, docs_a = _batch(db_session, admin.id, "A")
    b, _ = _batch(db_session, admin.id, "B")
    body = client.post(
        "/api/v1/triage/batch/dismiss",
        json={"keys": [f"batch-{a.id}", f"batch-{b.id}", "batch-999999"]},
    ).json()
    assert set(body["removed_keys"]) == {f"batch-{a.id}", f"batch-{b.id}"}
    assert body["skipped"] == ["batch-999999"]
    db_session.expire_all()
    assert db_session.get(IngestBatch, a.id).status == IngestBatchStatus.DISMISSED
    assert db_session.get(Document, docs_a[0].id) is not None


def test_batch_delete_skips_in_flight_and_cleans_orphan_drafts(db_session):
    admin = _admin(db_session)
    draft = Case(id="DRAFT-BULK", title="Draft", is_draft=True, owner_id=admin.id)
    db_session.add(draft)
    db_session.commit()
    gone, _ = _batch(db_session, admin.id, "Gone", case_id=draft.id)
    busy, busy_docs = _batch(db_session, admin.id, "Busy", state=PipelineState.RUNNING)
    from app.models.database import DocumentPipelineStage
    from app.models.enums import PipelineStage, StageStatus

    db_session.add(
        DocumentPipelineStage(
            document_id=busy_docs[0].id,
            stage=PipelineStage.ENRICH,
            status=StageStatus.RUNNING,
        )
    )
    db_session.commit()
    gone_id, busy_id = gone.id, busy.id
    body = client.post(
        "/api/v1/triage/batch/delete",
        json={"keys": [f"batch-{gone_id}", f"batch-{busy_id}"]},
    ).json()
    assert body["removed_keys"] == [f"batch-{gone_id}"]
    assert body["skipped"] == [f"batch-{busy_id}"]
    db_session.expire_all()
    assert db_session.get(IngestBatch, gone_id) is None
    assert db_session.get(IngestBatch, busy_id) is not None
    assert db_session.get(Case, "DRAFT-BULK") is None


def test_feed_picker_lists_draft_cases(db_session):
    admin = _admin(db_session)
    db_session.add(Case(id="DRAFT-PICK", title="D", is_draft=True, owner_id=admin.id))
    db_session.commit()
    cases = {c["id"]: c for c in client.get("/api/v1/triage").json()["cases"]}
    assert cases["DRAFT-PICK"]["is_draft"] is True


def test_batch_retry_requeues_owned_and_skips_the_rest(db_session):
    admin = _admin(db_session)
    a, _ = _batch(db_session, admin.id, "A", state=PipelineState.FAILED)
    b, _ = _batch(db_session, admin.id, "B", state=PipelineState.FAILED)
    with patch("app.api.v1.triage.dispatch_batch_retry") as dispatch:
        body = client.post(
            "/api/v1/triage/batch/retry",
            json={
                "keys": [f"batch-{a.id}", f"batch-{b.id}", "batch-999999", "loose-1"]
            },
        ).json()
    assert body["retried_keys"] == [f"batch-{a.id}", f"batch-{b.id}"]
    assert body["skipped"] == ["batch-999999", "loose-1"]
    assert dispatch.call_count == 2


def test_batch_retry_skips_bundle_with_running_stage(db_session):
    admin = _admin(db_session)
    a, _ = _batch(db_session, admin.id, "A", state=PipelineState.FAILED)
    with (
        patch("app.api.v1.triage.reset_batch_for_retry", return_value=-1),
        patch("app.api.v1.triage.dispatch_batch_retry") as dispatch,
    ):
        body = client.post(
            "/api/v1/triage/batch/retry", json={"keys": [f"batch-{a.id}"]}
        ).json()
    assert body == {"retried_keys": [], "skipped": [f"batch-{a.id}"]}
    dispatch.assert_not_called()


# --- Routing -----------------------------------------------------------------


def test_assign_keeps_bundle_in_triage_then_confirm_removes_it(db_session, sample_case):
    admin = _admin(db_session)
    batch, docs = _batch(db_session, admin.id)
    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        resp = client.post(
            "/api/v1/triage/confirm",
            json={
                "batch_id": batch.id,
                "action": "assign_case",
                "case_id": sample_case.id,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["case"] == {
            "id": sample_case.id,
            "title": sample_case.title,
            "action": "assigned",
        }
        assert body["bundle"]["confirmed_case_id"] == sample_case.id
        assert body["bundle"]["status"] == "needs_review"

        resp = client.post(
            "/api/v1/triage/confirm",
            json={
                "batch_id": batch.id,
                "action": "confirm_bundle",
                "case_id": sample_case.id,
            },
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["bundle"] is None
    db_session.expire_all()
    assert db_session.get(IngestBatch, batch.id).status == IngestBatchStatus.CONFIRMED
    assert all(db_session.get(Document, d.id).case_id == sample_case.id for d in docs)


def test_confirm_creates_new_case(db_session):
    admin = _admin(db_session)
    batch, _ = _batch(db_session, admin.id)
    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        resp = client.post(
            "/api/v1/triage/confirm",
            json={
                "batch_id": batch.id,
                "new_case_id": "NEW-7",
                "new_case_title": "Weber ./. Weber",
            },
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["case"]["action"] == "created"
    case = db_session.get(Case, "NEW-7")
    assert case is not None and case.owner_id == admin.id and case.is_draft is False


def test_confirm_validation(db_session, sample_case):
    admin = _admin(db_session)
    batch, docs = _batch(db_session, admin.id)
    assert (
        client.post(
            "/api/v1/triage/confirm", json={"case_id": sample_case.id}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/triage/confirm",
            json={
                "batch_id": batch.id,
                "doc_id": docs[0].id,
                "case_id": sample_case.id,
            },
        ).status_code
        == 422
    )
    missing = client.post("/api/v1/triage/confirm", json={"batch_id": batch.id})
    assert missing.status_code == 422
    unknown = client.post(
        "/api/v1/triage/confirm", json={"batch_id": batch.id, "case_id": "NOPE"}
    )
    assert unknown.status_code == 404


def test_loose_document_confirm_and_batch_assign(db_session, sample_case):
    admin = _admin(db_session)
    loose = Document(
        title="Loose",
        owner_id=admin.id,
        case_id="_TRIAGE",
        pipeline_state=PipelineState.COMPLETED,
    )
    db_session.add(loose)
    batch, _ = _batch(db_session, admin.id)
    db_session.commit()
    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        resp = client.post(
            "/api/v1/triage/batch/assign",
            json={
                "keys": [f"loose-{loose.id}", f"batch-{batch.id}", "garbage"],
                "case_id": sample_case.id,
            },
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["confirmed"] == 2
    assert body["skipped"] == 1
    assert {b["key"] for b in body["bundles"]} == {
        f"loose-{loose.id}",
        f"batch-{batch.id}",
    }
    assert body["removed_keys"] == []
    db_session.expire_all()
    assert db_session.get(Document, loose.id).case_id == sample_case.id


def test_batch_confirm_uses_each_bundles_suggestion(db_session, sample_case):
    admin = _admin(db_session)
    suggested, _ = _batch(db_session, admin.id, "Suggested", case_id=sample_case.id)
    suggested.case_id = None
    nothing, _ = _batch(db_session, admin.id, "NoSuggestion")
    db_session.commit()
    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        body = client.post(
            "/api/v1/triage/batch/confirm",
            json={"keys": [f"batch-{suggested.id}", f"batch-{nothing.id}"]},
        ).json()
    assert body["confirmed"] == 1
    assert body["skipped"] == 1
    assert body["removed_keys"] == [f"batch-{suggested.id}"]


# --- Title and sub-groups ----------------------------------------------------


def test_title_and_sub_group_lifecycle(db_session):
    admin = _admin(db_session)
    batch, docs = _batch(db_session, admin.id, docs=3)
    assert (
        client.put(
            f"/api/v1/triage/documents/{docs[0].id}/title", json={"title": " Renamed "}
        ).status_code
        == 204
    )
    db_session.expire_all()
    assert db_session.get(Document, docs[0].id).title == "Renamed"

    created = client.post(f"/api/v1/triage/bundles/{batch.id}/groups")
    assert created.status_code == 200, created.text
    groups = created.json()["sub_groups"]
    assert created.json()["has_manual_groups"] is True
    new_group = next(g for g in groups if not g["doc_ids"])
    sgid = new_group["sub_group_id"]

    renamed = client.put(
        f"/api/v1/triage/bundles/{batch.id}/groups/{sgid}", json={"label": "Anlagen"}
    )
    assert renamed.status_code == 200, renamed.text
    assert any(g["label"] == "Anlagen" for g in renamed.json()["sub_groups"])

    ordered = client.put(
        f"/api/v1/triage/bundles/{batch.id}/groups/{sgid}/order",
        json={"doc_ids": [docs[2].id, docs[1].id]},
    )
    moved = next(g for g in ordered.json()["sub_groups"] if g["sub_group_id"] == sgid)
    assert moved["doc_ids"] == [docs[2].id, docs[1].id]

    cover = client.put(
        f"/api/v1/triage/bundles/{batch.id}/cover", json={"doc_id": docs[1].id}
    )
    assert cover.status_code == 200
    assert (
        next(d for d in cover.json()["documents"] if d["id"] == docs[1].id)["role"]
        == "cover_letter"
    )

    assert (
        client.delete(f"/api/v1/triage/bundles/{batch.id}/groups/{sgid}").status_code
        == 200
    )
    reset = client.post(f"/api/v1/triage/bundles/{batch.id}/groups/reset")
    assert reset.json()["has_manual_groups"] is False


def test_promoting_an_enclosure_to_cover_reheads_the_group(db_session):
    """The promoted cover leads its group; the demoted one sits below it."""
    admin = _admin(db_session)
    batch, docs = _batch(db_session, admin.id, docs=2)
    cover, enclosure = docs
    cover.role = DocumentRole.COVER_LETTER
    enclosure.role = DocumentRole.ENCLOSURE
    enclosure.parent_id = cover.id
    db_session.commit()

    resp = client.put(
        f"/api/v1/triage/bundles/{batch.id}/cover", json={"doc_id": enclosure.id}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    group = body["sub_groups"][0]
    assert group["doc_ids"][0] == enclosure.id
    documents = {d["id"]: d for d in body["documents"]}
    assert documents[enclosure.id]["role"] == "cover_letter"
    assert documents[enclosure.id]["depth"] == 0
    assert documents[cover.id]["role"] == "enclosure"
    assert documents[cover.id]["depth"] == 1


def test_bundle_of_standalone_documents_is_one_group(db_session):
    """An email with nothing but attachments is one group, not N groups."""
    admin = _admin(db_session)
    batch, docs = _batch(db_session, admin.id, docs=3)
    db_session.commit()

    body = client.get("/api/v1/triage").json()
    bundle = next(b for b in body["bundles"] if b["batch_id"] == batch.id)

    assert len(bundle["sub_groups"]) == 1
    group = bundle["sub_groups"][0]
    assert group["label"] == "Standalone documents"
    assert sorted(group["doc_ids"]) == sorted(d.id for d in docs)


def test_a_document_moved_to_another_group_is_not_indented(db_session):
    """Its parent lives in another group, so it heads the group it moved to."""
    admin = _admin(db_session)
    batch, docs = _batch(db_session, admin.id, docs=2)
    cover, enclosure = docs
    cover.role = DocumentRole.COVER_LETTER
    enclosure.role = DocumentRole.ENCLOSURE
    enclosure.parent_id = cover.id
    db_session.commit()

    created = client.post(f"/api/v1/triage/bundles/{batch.id}/groups")
    assert created.status_code == 200, created.text
    empty = next(g for g in created.json()["sub_groups"] if not g["doc_ids"])
    moved = client.put(
        f"/api/v1/triage/bundles/{batch.id}/groups/{empty['sub_group_id']}/order",
        json={"doc_ids": [enclosure.id]},
    )
    assert moved.status_code == 200, moved.text

    documents = {d["id"]: d for d in moved.json()["documents"]}
    assert documents[enclosure.id]["depth"] == 0
    assert documents[cover.id]["depth"] == 0


def test_sub_group_errors_are_422(db_session):
    admin = _admin(db_session)
    batch, docs = _batch(db_session, admin.id)
    other, other_docs = _batch(db_session, admin.id, "Other")
    resp = client.put(
        f"/api/v1/triage/bundles/{batch.id}/cover", json={"doc_id": other_docs[0].id}
    )
    assert resp.status_code == 422
    assert (
        client.put(
            f"/api/v1/triage/bundles/{batch.id}/groups/999999", json={"label": "x"}
        ).status_code
        == 422
    )


def test_moving_last_doc_off_a_draft_deletes_the_draft(db_session):
    admin = _admin(db_session)
    real = Case(
        id="REAL-CLEAN-1",
        title="Real Case",
        status=CaseStatus.INTAKE,
        owner_id=admin.id,
    )
    draft = Case(
        id="DRAFT-ORPH-1",
        title="Draft",
        status=CaseStatus.INTAKE,
        is_draft=True,
        owner_id=admin.id,
    )
    keeper = Case(
        id="DRAFT-KEEP-1",
        title="Keeper",
        status=CaseStatus.INTAKE,
        is_draft=True,
        owner_id=admin.id,
    )
    db_session.add_all([real, draft, keeper])
    db_session.flush()
    mover = Document(
        title="Mover", owner_id=admin.id, case_id="DRAFT-ORPH-1", needs_review=True
    )
    stays = Document(
        title="Stays", owner_id=admin.id, case_id="DRAFT-KEEP-1", needs_review=True
    )
    db_session.add_all([mover, stays])
    db_session.commit()

    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        resp = client.post(
            "/api/v1/triage/confirm",
            json={
                "doc_id": mover.id,
                "action": "assign_case",
                "case_id": "REAL-CLEAN-1",
            },
        )
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Case, "DRAFT-ORPH-1") is None
    assert db_session.get(Case, "DRAFT-KEEP-1") is not None
    assert db_session.get(Document, mover.id).case_id == "REAL-CLEAN-1"


def test_whitespace_title_is_rejected(db_session):
    admin = _admin(db_session)
    _, docs = _batch(db_session, admin.id, docs=1)
    resp = client.put(
        f"/api/v1/triage/documents/{docs[0].id}/title", json={"title": "   "}
    )
    assert resp.status_code == 422
    db_session.expire_all()
    assert db_session.get(Document, docs[0].id).title == "Klageerwiderung 1"


def test_mutations_find_bundles_beyond_the_default_feed_window(db_session):
    """Post-mutation lookups must not depend on the service's 50-bundle default."""
    admin = _admin(db_session)
    old_batch, _ = _batch(db_session, admin.id, subject="Oldest", docs=1)
    for i in range(50):
        _batch(db_session, admin.id, subject=f"Newer {i}", docs=1)
    with patch("app.services.stage_retry.dispatch_batch_retry"):
        resp = client.post(f"/api/v1/triage/bundles/{old_batch.id}/retry")
    assert resp.status_code == 200, resp.text
    assert resp.json()["subject"] == "Oldest"
    grouped = client.post(f"/api/v1/triage/bundles/{old_batch.id}/groups")
    assert grouped.status_code == 200, grouped.text
    assert grouped.json()["key"] == f"batch-{old_batch.id}"


def _relay_family(db, case, member_az, *, relay):
    admin = _admin(db)
    live = Proceeding(
        case_id=case.id,
        court_name="Gericht",
        court_level=ProceedingCourtLevel.AG,
        az_court="2 K 100/25",
        status=ProceedingStatus.ACTIVE,
        is_draft=False,
    )
    other = Proceeding(
        case_id=case.id,
        court_name="Gericht",
        court_level=ProceedingCourtLevel.AG,
        az_court="3 F 1221/26",
        status=ProceedingStatus.ACTIVE,
        is_draft=False,
    )
    db.add_all([live, other])
    batch, (cover, member, plain) = _batch(db, admin.id, docs=3)
    cover.role = DocumentRole.COVER_LETTER
    cover.court_relay = relay
    cover.az_court = "2 K 100/25"
    for d in (member, plain):
        d.parent_id = cover.id
        d.role = DocumentRole.ENCLOSURE
    member.az_court = member_az
    db.commit()
    return batch, live, other, (cover, member, plain)


@pytest.mark.parametrize("member_az", ["15 C 200/25", "3 F 1221/26"])
def test_confirm_files_a_relays_members_under_the_relays_proceeding(
    db_session, sample_case, member_az
):
    batch, live, _other, docs = _relay_family(
        db_session, sample_case, member_az, relay=True
    )
    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        resp = client.post(
            "/api/v1/triage/confirm",
            json={
                "batch_id": batch.id,
                "action": "confirm_bundle",
                "case_id": sample_case.id,
                "proceeding_id": live.id,
            },
        )
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert {db_session.get(Document, d.id).proceeding_id for d in docs} == {live.id}


def test_confirm_keeps_a_non_relay_covers_exhibit_under_its_own_az(
    db_session, sample_case
):
    batch, live, other, (cover, member, plain) = _relay_family(
        db_session, sample_case, "3 F 1221/26", relay=False
    )
    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        resp = client.post(
            "/api/v1/triage/confirm",
            json={
                "batch_id": batch.id,
                "action": "confirm_bundle",
                "case_id": sample_case.id,
                "proceeding_id": live.id,
            },
        )
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(Document, member.id).proceeding_id == other.id
    assert db_session.get(Document, plain.id).proceeding_id == live.id


# --- One document of a bundle under a proceeding -------------------------------


def _proceedings(db, case, *azs):
    procs = [
        Proceeding(
            case_id=case.id,
            court_name="Gericht",
            court_level=ProceedingCourtLevel.AG,
            az_court=az,
            status=ProceedingStatus.ACTIVE,
            is_draft=False,
        )
        for az in azs
    ]
    db.add_all(procs)
    db.commit()
    return procs


def _pick(batch, case, proceeding, *, document=None):
    body = {
        "batch_id": batch.id,
        "action": "assign_case",
        "case_id": case.id,
        "proceeding_id": proceeding.id,
    }
    if document is not None:
        body["document_id"] = document.id
    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        return client.post("/api/v1/triage/confirm", json=body)


def test_single_pick_files_the_document_with_an_unmatched_az_and_not_its_siblings(
    db_session, sample_case
):
    (proc,) = _proceedings(db_session, sample_case, "2 K 100/25")
    batch, (typo, sibling) = _batch(db_session, _admin(db_session).id, docs=2)
    typo.az_court = "2 K 1OO/25"
    sibling.case_id = typo.case_id = sample_case.id
    db_session.commit()

    resp = _pick(batch, sample_case, proc, document=typo)
    assert resp.status_code == 200, resp.text
    result = resp.json()["proceeding"]
    assert result["scope"] == "document"
    assert result["az_court"] == "2 K 100/25"
    assert (result["filed"], result["total"], result["kept_own"]) == (1, 2, 0)

    db_session.expire_all()
    typo = db_session.get(Document, typo.id)
    assert typo.proceeding_id == proc.id
    assert typo.az_court == "2 K 1OO/25"
    assert typo.extraction_confidence["proceeding_id"] == "user_set"
    assert db_session.get(Document, sibling.id).proceeding_id is None


def test_single_pick_survives_propagation_and_a_bundle_retry(db_session, sample_case):
    from app.services import family_context
    from app.services.triage_retry import reset_batch_for_retry

    p1, p2 = _proceedings(db_session, sample_case, "2 K 100/25", "3 F 1/26")
    batch, (head, member) = _batch(db_session, _admin(db_session).id, docs=2)
    head.az_court = "9 X 999/26"
    member.parent_id = head.id
    member.role = DocumentRole.ENCLOSURE
    head.case_id = member.case_id = sample_case.id
    db_session.commit()

    assert _pick(batch, sample_case, p1, document=head).status_code == 200
    db_session.expire_all()
    head = db_session.get(Document, head.id)
    member = db_session.get(Document, member.id)
    # The family head took the pick; its member without an AZ follows.
    assert (head.proceeding_id, member.proceeding_id) == (p1.id, p1.id)

    # Automatic writers leave the choice alone, wherever the family points.
    head.proceeding_id = p1.id
    family_context.propagate(db_session, head)
    family_context.propagate_batch(db_session, batch.id)
    reset_batch_for_retry(db_session.get(type(batch), batch.id), db_session)
    db_session.commit()
    db_session.expire_all()
    assert db_session.get(Document, head.id).proceeding_id == p1.id

    # A later pick replaces it, and so does correcting the Aktenzeichen.
    assert _pick(batch, sample_case, p2, document=head).status_code == 200
    db_session.expire_all()
    assert db_session.get(Document, head.id).proceeding_id == p2.id
    from app.services.triage_confirmation import confirm_document

    confirm_document(db_session, head.id, az_court="2 K 100/25")
    db_session.expire_all()
    fixed = db_session.get(Document, head.id)
    assert fixed.proceeding_id == p1.id
    assert "proceeding_id" not in fixed.extraction_confidence


def test_single_pick_must_name_a_document_of_the_bundle(db_session, sample_case):
    (proc,) = _proceedings(db_session, sample_case, "2 K 100/25")
    batch, (doc,) = _batch(db_session, _admin(db_session).id, docs=1)
    _, (stranger,) = _batch(db_session, _admin(db_session).id, docs=1)
    doc.case_id = stranger.case_id = sample_case.id
    db_session.commit()
    resp = _pick(batch, sample_case, proc, document=stranger)
    assert resp.status_code == 422


def test_whole_bundle_pick_leaves_another_relays_enclosures_in_place(
    db_session, sample_case
):
    p1, p2 = _proceedings(db_session, sample_case, "2 K 100/25", "3 F 1/26")
    batch, docs = _batch(db_session, _admin(db_session).id, docs=4)
    relay_a, encl_a, relay_b, encl_b = docs
    for relay, az, enclosure in (
        (relay_a, "2 K 100/25", encl_a),
        (relay_b, "3 F 1/26", encl_b),
    ):
        relay.role = DocumentRole.COVER_LETTER
        relay.court_relay = True
        relay.az_court = az
        enclosure.parent_id = relay.id
        enclosure.role = DocumentRole.ENCLOSURE
    relay_b.proceeding_id = encl_b.proceeding_id = p2.id
    for d in docs:
        d.case_id = sample_case.id
    db_session.commit()

    resp = _pick(batch, sample_case, p1)
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    got = {d.id: db_session.get(Document, d.id).proceeding_id for d in docs}
    assert got == {
        relay_a.id: p1.id,
        encl_a.id: p1.id,
        relay_b.id: p2.id,
        encl_b.id: p2.id,
    }
    result = resp.json()["proceeding"]
    assert (result["scope"], result["filed"], result["kept_own"], result["total"]) == (
        "bundle",
        2,
        2,
        4,
    )


def test_whole_bundle_pick_overrides_a_document_the_user_filed_by_hand(
    db_session, sample_case
):
    p1, p2 = _proceedings(db_session, sample_case, "2 K 100/25", "3 F 1/26")
    batch, (a, b) = _batch(db_session, _admin(db_session).id, docs=2)
    a.case_id = b.case_id = sample_case.id
    db_session.commit()
    assert _pick(batch, sample_case, p2, document=a).status_code == 200
    assert _pick(batch, sample_case, p1).status_code == 200
    db_session.expire_all()
    a = db_session.get(Document, a.id)
    assert a.proceeding_id == p1.id
    assert "proceeding_id" not in a.extraction_confidence


def test_whole_bundle_pick_replaces_a_hand_filed_document_with_an_unmatched_az(
    db_session, sample_case
):
    p1, p2 = _proceedings(db_session, sample_case, "2 K 100/25", "3 F 1/26")
    batch, (typo, other) = _batch(db_session, _admin(db_session).id, docs=2)
    typo.az_court = "2 K 1OO/25"
    typo.case_id = other.case_id = sample_case.id
    db_session.commit()
    assert _pick(batch, sample_case, p2, document=typo).status_code == 200
    assert _pick(batch, sample_case, p1).status_code == 200
    db_session.expire_all()
    typo = db_session.get(Document, typo.id)
    assert typo.proceeding_id == p1.id
    assert "proceeding_id" not in typo.extraction_confidence


def test_whole_bundle_pick_moves_a_hand_filed_enclosure_of_an_unresolved_relay(
    db_session, sample_case
):
    p1, p2 = _proceedings(db_session, sample_case, "2 K 100/25", "3 F 1/26")
    batch, (relay, encl) = _batch(db_session, _admin(db_session).id, docs=2)
    relay.role = DocumentRole.COVER_LETTER
    relay.court_relay = True
    relay.az_court = "9 X 999/26"
    encl.parent_id = relay.id
    encl.role = DocumentRole.ENCLOSURE
    relay.case_id = encl.case_id = sample_case.id
    db_session.commit()
    assert _pick(batch, sample_case, p2, document=encl).status_code == 200
    assert _pick(batch, sample_case, p1).status_code == 200
    db_session.expire_all()
    assert db_session.get(Document, encl.id).proceeding_id == p1.id


# --- Triage key on the document reader ---------------------------------------


def _reader(doc_id):
    resp = client.get(f"/api/v1/documents/{doc_id}/reader")
    assert resp.status_code == 200
    return resp.json()


def _feed_scenario(db, case_id):
    """One document per way of being in, or out of, the admin's triage feed."""
    admin = _admin(db)
    other = User(email="other@example.com")
    db.add(other)
    db.commit()

    open_batch, (with_case,) = _batch(db, admin.id, docs=1, case_id=case_id)
    _, (in_triage, dismissed) = _batch(db, admin.id, docs=2)
    dismissed.status = DocumentStatus.DISMISSED
    filed_batch, (filed,) = _batch(db, admin.id, docs=1, case_id=case_id)
    filed_batch.status = IngestBatchStatus.CONFIRMED
    filed.confirmed_at = datetime.now(UTC)
    _, (foreign,) = _batch(db, other.id, docs=1)
    loose = Document(title="Loose", owner_id=admin.id, case_id=case_id)
    db.add(loose)
    db.commit()
    return {
        "with_case": (with_case, f"batch-{open_batch.id}"),
        "in_triage": (in_triage, f"batch-{in_triage.ingest_batch_id}"),
        "loose": (loose, f"loose-{loose.id}"),
        "dismissed": (dismissed, None),
        "filed": (filed, None),
        "foreign": (foreign, None),
    }


def test_reader_names_the_bundle_only_while_the_document_is_in_triage(
    db_session, sample_case
):
    for name, (doc, key) in _feed_scenario(db_session, sample_case.id).items():
        body = _reader(doc.id)
        assert body["triage_key"] == key, name
        assert body["batch_id"] == doc.ingest_batch_id, name


def test_triage_keys_matches_the_bundles_of_the_feed(db_session, sample_case):
    scenario = _feed_scenario(db_session, sample_case.id)
    feed = client.get("/api/v1/triage").json()
    listed = {d["id"]: b["key"] for b in feed["bundles"] for d in b["documents"]}
    ids = [doc.id for doc, _ in scenario.values()]

    assert triage_keys(db_session, ids, _admin(db_session).id) == listed
    assert listed


# --- Belongs to (parent of a document in a bundle) ---------------------------


def _parent_url(batch, doc):
    return f"/api/v1/triage/bundles/{batch.id}/documents/{doc.id}/parent"


def _tree(body):
    return {d["id"]: d for d in body["documents"]}


def _packet(db, n=6):
    """A court letter with two forwarded letters, one of them with an attachment."""
    from app.models.enums import OriginatorType

    admin = _admin(db)
    batch, docs = _batch(db, admin.id, docs=n)
    kinds = [OriginatorType.COURT, OriginatorType.OPPOSING, OriginatorType.OPPOSING]
    for i, d in enumerate(docs):
        d.originator_type = kinds[i] if i < len(kinds) else OriginatorType.UNKNOWN
    db.commit()
    return batch, docs


def test_parent_attach_move_and_back_to_top_level(db_session):
    from app.models.database import DocumentRelationship
    from app.models.enums import RelationshipConfidence, RelationshipType

    batch, docs = _packet(db_session)
    court, letter_a, letter_b, att = docs[:4]

    for child in (letter_a, letter_b):
        r = client.put(_parent_url(batch, child), json={"parent_id": court.id})
        assert r.status_code == 200, r.text
    r = client.put(_parent_url(batch, att), json={"parent_id": letter_a.id})
    assert r.status_code == 200, r.text
    tree = _tree(r.json())
    assert tree[att.id]["depth"] == 2
    assert tree[att.id]["role"] == "enclosure"
    assert tree[court.id]["role"] == "cover_letter"
    edge = (
        db_session.query(DocumentRelationship)
        .filter_by(
            from_document_id=letter_a.id,
            to_document_id=att.id,
            relationship_type=RelationshipType.ENCLOSES,
        )
        .one()
    )
    assert edge.confidence == RelationshipConfidence.USER_CREATED

    # Moved to the other letter: the old edge is gone, the new one exists.
    r = client.put(_parent_url(batch, att), json={"parent_id": letter_b.id})
    assert r.status_code == 200, r.text
    db_session.expire_all()
    assert db_session.get(Document, att.id).parent_id == letter_b.id
    edges = (
        db_session.query(DocumentRelationship)
        .filter_by(to_document_id=att.id, relationship_type=RelationshipType.ENCLOSES)
        .all()
    )
    assert [e.from_document_id for e in edges] == [letter_b.id]
    # Placed in the order right after letter_b's family, never above its parent.
    ids = r.json()["sub_groups"][0]["doc_ids"]
    assert ids.index(att.id) == ids.index(letter_b.id) + 1

    r = client.put(_parent_url(batch, att), json={"parent_id": None})
    assert r.status_code == 200, r.text
    tree = _tree(r.json())
    assert tree[att.id]["depth"] == 0
    db_session.expire_all()
    assert db_session.get(Document, att.id).parent_id is None
    assert (
        db_session.query(DocumentRelationship)
        .filter_by(to_document_id=att.id, relationship_type=RelationshipType.ENCLOSES)
        .count()
        == 0
    )


def test_parent_moves_with_what_is_below_it(db_session):
    batch, docs = _packet(db_session)
    court, letter_a, letter_b, att = docs[:4]
    client.put(_parent_url(batch, letter_a), json={"parent_id": court.id})
    client.put(_parent_url(batch, att), json={"parent_id": letter_a.id})
    client.put(_parent_url(batch, letter_b), json={"parent_id": court.id})
    # letter_a (with att below it) goes under letter_b: court > letter_b > letter_a
    # > att would be four levels.
    r = client.put(_parent_url(batch, letter_a), json={"parent_id": letter_b.id})
    assert r.status_code == 409
    # Take letter_a to the top level; att follows it and keeps its depth.
    r = client.put(_parent_url(batch, letter_a), json={"parent_id": None})
    assert r.status_code == 200, r.text
    tree = _tree(r.json())
    assert tree[att.id]["depth"] == 1
    assert tree[att.id]["role"] == "enclosure"
    assert tree[letter_a.id]["role"] == "cover_letter"
    ids = r.json()["sub_groups"][0]["doc_ids"]
    assert ids.index(att.id) == ids.index(letter_a.id) + 1


def test_parent_attachment_of_the_court_letter_becomes_an_exhibit(db_session):
    from app.services import family_context

    batch, docs = _packet(db_session)
    court, letter_a, _b, att = docs[:4]
    client.put(_parent_url(batch, letter_a), json={"parent_id": court.id})
    client.put(_parent_url(batch, att), json={"parent_id": court.id})
    db_session.expire_all()
    assert not family_context.is_exhibit(db_session.get(Document, att.id))
    r = client.put(_parent_url(batch, att), json={"parent_id": letter_a.id})
    assert r.status_code == 200, r.text
    db_session.expire_all()
    assert family_context.is_exhibit(db_session.get(Document, att.id))


def test_parent_refusals(db_session):
    from app.models.enums import DocumentStatus

    batch, docs = _packet(db_session)
    court, letter_a, letter_b, att = docs[:4]
    mail = docs[4]
    mail.original_filename = f"email_body_{batch.id}.txt"
    other_batch, other_docs = _batch(db_session, _admin(db_session).id, docs=1)
    dismissed = docs[5]
    dismissed.status = DocumentStatus.DISMISSED
    db_session.commit()

    def refused(doc, parent_id):
        r = client.put(_parent_url(batch, doc), json={"parent_id": parent_id})
        assert r.status_code == 409, r.text
        assert r.json()["detail"]
        return r

    refused(letter_a, letter_a.id)  # itself
    client.put(_parent_url(batch, letter_a), json={"parent_id": court.id})
    refused(court, letter_a.id)  # one below it
    refused(letter_a, other_docs[0].id)  # another batch
    refused(letter_a, mail.id)  # mail text as parent
    refused(mail, court.id)  # mail text as child
    refused(letter_b, dismissed.id)  # not live in the bundle
    client.put(_parent_url(batch, att), json={"parent_id": letter_a.id})
    refused(letter_b, att.id)  # a fourth level
    db_session.expire_all()
    assert db_session.get(Document, letter_b.id).parent_id is None

    # A parent in another bundle (sub-group) of the same batch.
    new = client.post(f"/api/v1/triage/bundles/{batch.id}/groups").json()
    empty = next(g for g in new["sub_groups"] if not g["doc_ids"])
    client.put(
        f"/api/v1/triage/bundles/{batch.id}/groups/{empty['sub_group_id']}/order",
        json={"doc_ids": [letter_b.id]},
    )
    refused(letter_b, court.id)

    missing = client.put(
        f"/api/v1/triage/bundles/{batch.id}/documents/{other_docs[0].id}/parent",
        json={"parent_id": None},
    )
    assert missing.status_code == 404


def test_parent_initialises_manual_groups(db_session):
    batch, docs = _packet(db_session, n=3)
    r = client.put(_parent_url(batch, docs[1]), json={"parent_id": docs[0].id})
    assert r.status_code == 200, r.text
    assert r.json()["has_manual_groups"] is True


def test_parent_rows_are_locked_before_the_check(db_session):
    """Cycle checks read locked rows: the batch's documents are `FOR UPDATE`."""
    from sqlalchemy import event

    batch, docs = _packet(db_session, n=3)
    seen: list[str] = []

    @event.listens_for(db_session.get_bind(), "before_cursor_execute")
    def _spy(conn, cursor, statement, *a):
        seen.append(statement)

    try:
        client.put(_parent_url(batch, docs[1]), json={"parent_id": docs[0].id})
    finally:
        event.remove(db_session.get_bind(), "before_cursor_execute", _spy)
    assert any("FOR UPDATE" in s and "documents" in s for s in seen)


# --- unresolved_source_group is settled by the user's own grouping -------------


def test_setting_a_parent_drops_only_the_source_group_reason(db_session):
    batch, docs = _packet(db_session)
    batch.source_review_reasons = [
        "unresolved_source_group",
        "mailbox_arrival_unavailable",
    ]
    db_session.commit()

    r = client.put(_parent_url(batch, docs[1]), json={"parent_id": docs[0].id})
    assert r.status_code == 200, r.text

    db_session.expire_all()
    assert db_session.get(IngestBatch, batch.id).source_review_reasons == [
        "mailbox_arrival_unavailable"
    ]


def test_confirming_the_bundle_drops_the_source_group_reason(db_session, sample_case):
    admin = _admin(db_session)
    batch, _ = _batch(db_session, admin.id)
    batch.source_review_reasons = ["unresolved_source_group"]
    db_session.commit()
    with patch("app.services.triage_routing_service.reset_and_reenrich"):
        resp = client.post(
            "/api/v1/triage/confirm",
            json={
                "batch_id": batch.id,
                "action": "confirm_bundle",
                "case_id": sample_case.id,
            },
        )
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    assert db_session.get(IngestBatch, batch.id).source_review_reasons == []


def test_a_pure_reorder_inside_a_group_drops_the_source_group_reason(db_session):
    batch, docs = _packet(db_session, n=3)
    groups = client.post(f"/api/v1/triage/bundles/{batch.id}/groups").json()[
        "sub_groups"
    ]
    first = next(g for g in groups if g["doc_ids"])
    batch.source_review_reasons = [
        "unresolved_source_group",
        "mailbox_arrival_unavailable",
    ]
    db_session.commit()

    ids = list(reversed(first["doc_ids"]))
    r = client.put(
        f"/api/v1/triage/bundles/{batch.id}/groups/{first['sub_group_id']}/order",
        json={"doc_ids": ids},
    )
    assert r.status_code == 200, r.text

    db_session.expire_all()
    assert db_session.get(IngestBatch, batch.id).source_review_reasons == [
        "mailbox_arrival_unavailable"
    ]
