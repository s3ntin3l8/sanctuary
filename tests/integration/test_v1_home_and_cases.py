"""/api/v1/home, /api/v1/cases, /api/v1/shell, /api/v1/search, /api/v1/worker-queue."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.core.timezone import now_utc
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
    ActionItemStatus,
    ActionItemType,
    CaseStatus,
    IngestBatchSourceType,
    IngestBatchStatus,
    PipelineState,
    ProceedingCourtLevel,
    ProceedingStatus,
)
from app.services import auth_service

pytestmark = pytest.mark.integration

client = TestClient(app)


def _admin(db):
    return auth_service.get_user_by_email(db, "admin@localhost")


# --- shell -------------------------------------------------------------------


def test_shell_returns_user_and_triage_count(db_session):
    admin = _admin(db_session)
    batch = IngestBatch(
        owner_id=admin.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
        case_id="_TRIAGE",
    )
    db_session.add(batch)
    db_session.flush()
    # The badge counts bundles that show up in the feed, i.e. batches with a document.
    db_session.add(
        Document(
            title="d",
            owner_id=admin.id,
            case_id="_TRIAGE",
            ingest_batch_id=batch.id,
        )
    )
    db_session.commit()
    body = client.get("/api/v1/shell").json()
    assert body["user"]["email"] == "admin@localhost"
    assert body["user"]["role"] == "admin"
    assert body["triage_count"] == 1


def test_shell_carries_the_configured_timezone(db_session, monkeypatch):
    from zoneinfo import ZoneInfo

    from app.services import timezone_service

    monkeypatch.setattr(timezone_service, "_cached_tz", ZoneInfo("Pacific/Auckland"))
    assert client.get("/api/v1/shell").json()["timezone"] == "Pacific/Auckland"


def test_logout_clears_session(auth_enabled, db_session):
    auth_service.create_user(
        db_session,
        email="u@example.com",
        password="password123",  # pragma: allowlist secret
    )
    db_session.commit()
    c = TestClient(app, follow_redirects=False)
    c.post(
        "/api/v1/auth/login",
        json={
            "email": "u@example.com",
            "password": "password123",  # pragma: allowlist secret
        },
    )
    assert c.get("/api/v1/shell").status_code == 200
    assert c.post("/api/v1/auth/logout").status_code == 204
    assert c.get("/api/v1/shell").status_code == 401


# --- home --------------------------------------------------------------------


def test_home_is_caught_up_when_empty(db_session):
    with patch("app.services.home_service.get_signals", return_value=[]):
        body = client.get("/api/v1/home").json()
    assert body["caught_up"] is True
    assert body["today_items"] == []
    assert body["active_cases"] == []
    assert body["last_home_visit"] is None


def test_home_lists_deadlines_bundles_and_cases(db_session, sample_case):
    admin = _admin(db_session)
    db_session.add(
        Proceeding(
            case_id=sample_case.id,
            court_name="AG Hamburg",
            court_level=ProceedingCourtLevel.AG,
            status=ProceedingStatus.ACTIVE,
            subject_matter="Sorgerecht",
        )
    )
    db_session.add(
        ActionItem(
            case_id=sample_case.id,
            title="File counter-statement",
            action_type=ActionItemType.DEADLINE,
            status=ActionItemStatus.OPEN,
            due_date=now_utc() + timedelta(days=3),
        )
    )
    batch = IngestBatch(
        owner_id=admin.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
        case_id="_TRIAGE",
        subject="Klageerwiderung",
        sender_email="kanzlei@example.com",
    )
    db_session.add(batch)
    # Parked for slicing: not awaiting triage, so neither Home nor the rail
    # badge counts it.
    db_session.add(
        IngestBatch(
            owner_id=admin.id,
            source_type=IngestBatchSourceType.SCAN,
            status=IngestBatchStatus.AWAITING_SLICING,
            case_id="_TRIAGE",
            subject="Scan stack",
        )
    )
    db_session.flush()
    db_session.add(
        Document(
            title="Klageerwiderung.pdf",
            owner_id=admin.id,
            case_id=sample_case.id,
            ingest_batch_id=batch.id,
            pipeline_state=PipelineState.RUNNING,
            held_for_split_at=now_utc(),
        )
    )
    db_session.commit()

    with patch("app.services.home_service.get_signals", return_value=[]):
        body = client.get("/api/v1/home").json()

    assert body["caught_up"] is False
    (item,) = body["today_items"]
    assert item["title"] == "File counter-statement"
    assert item["case_title"] == "Test Case"
    assert item["action_type"] == "deadline"

    (bundle,) = body["triage_bundles"]
    assert bundle["title"] == "Klageerwiderung"
    assert bundle["key"] == f"batch-{bundle['id']}"  # what Triage's ?bundle= matches
    assert bundle["doc_count"] == 1
    assert bundle["case_id"] is None
    assert bundle["suggested_case_id"] == sample_case.id
    assert bundle["pipeline"] == {
        "total": 1,
        "running": 1,
        "pending": 0,
        "failed": 0,
        "completed": 0,
        "held_for_split": 1,
    }

    (card,) = body["active_cases"]
    assert card["id"] == sample_case.id
    assert card["status"] == "intake"
    assert card["status_label"] == "Intake"
    assert card["proceeding_name"] == "AG Hamburg"
    assert card["matter_type"] == "Sorgerecht"
    assert card["doc_count"] == 1
    assert card["open_action_count"] == 1
    assert card["next_action"]["title"] == "File counter-statement"
    assert card["next_action"]["id"] == item["id"]  # lets Home dedupe by id


def test_review_all_persists_last_home_visit(db_session):
    assert client.get("/api/v1/home").json()["last_home_visit"] is None
    assert client.post("/api/v1/home/review-all").status_code == 204
    assert client.get("/api/v1/home").json()["last_home_visit"] is not None


# --- cases directory ---------------------------------------------------------


def test_cases_directory_counts_and_cards(db_session, sample_case):
    db_session.add(Case(id="CLOSED-1", title="Done", status=CaseStatus.CLOSED))
    db_session.commit()
    body = client.get("/api/v1/cases").json()
    assert body["total"] == 2
    assert body["counts_by_status"] == {"intake": 1, "closed": 1}
    assert {c["id"] for c in body["cases"]} == {"TEST-001", "CLOSED-1"}


def test_case_cards_count_documents_to_review(db_session, sample_case):
    db_session.add_all(
        [
            Document(title="Open", case_id=sample_case.id, needs_review=True),
            Document(title="Done", case_id=sample_case.id, needs_review=False),
        ]
    )
    db_session.commit()
    (card,) = client.get("/api/v1/cases").json()["cases"]
    assert card["to_review_count"] == 1
    assert card["doc_count"] == 2


def test_create_case_creates_active_proceeding(db_session):
    resp = client.post(
        "/api/v1/cases",
        json={
            "case_id": " NEW-1 ",
            "title": "Weber ./. Weber",
            "court_name": "AG Hamburg",
        },
    )
    assert resp.status_code == 201
    assert resp.json() == {"id": "NEW-1"}
    case = db_session.get(Case, "NEW-1")
    assert case.status == CaseStatus.INTAKE
    assert case.owner_id == _admin(db_session).id
    (proc,) = db_session.query(Proceeding).filter_by(case_id="NEW-1").all()
    assert proc.court_name == "AG Hamburg"
    assert proc.status == ProceedingStatus.ACTIVE

    dup = client.post(
        "/api/v1/cases",
        json={"case_id": "NEW-1", "title": "x", "court_name": "AG Hamburg"},
    )
    assert dup.status_code == 409
    assert dup.json()["code"] == "case_id_taken"


def test_create_case_saves_az_court_on_first_proceeding(db_session):
    resp = client.post(
        "/api/v1/cases",
        json={
            "case_id": "AZ-1",
            "title": "x",
            "court_name": "AG Hamburg",
            "az_court": " 003 F 426/25 ",
        },
    )
    assert resp.status_code == 201
    (proc,) = db_session.query(Proceeding).filter_by(case_id="AZ-1").all()
    # stored the way extraction writes it, so exact matching finds it
    assert proc.az_court == "3 F 426/25"

    blank = client.post(
        "/api/v1/cases",
        json={"case_id": "AZ-2", "title": "x", "court_name": "AG", "az_court": "  "},
    )
    assert blank.status_code == 201
    (proc,) = db_session.query(Proceeding).filter_by(case_id="AZ-2").all()
    assert proc.az_court is None


def test_create_case_rejects_blank_fields(db_session):
    resp = client.post(
        "/api/v1/cases", json={"case_id": "", "title": "x", "court_name": "AG"}
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "validation_error"


def test_confirm_close_closes_case_and_proceedings(db_session, sample_case):
    sample_case.pending_close = True
    db_session.add(
        Proceeding(
            case_id=sample_case.id,
            court_name="AG",
            court_level=ProceedingCourtLevel.AG,
            status=ProceedingStatus.ACTIVE,
        )
    )
    db_session.commit()
    assert (
        client.post(f"/api/v1/cases/{sample_case.id}/confirm-close").status_code == 204
    )
    db_session.expire_all()
    case = db_session.get(Case, sample_case.id)
    assert case.status == CaseStatus.CLOSED
    assert case.pending_close is False
    assert case.closed_at is not None
    (proc,) = db_session.query(Proceeding).filter_by(case_id=sample_case.id).all()
    assert proc.status == ProceedingStatus.CLOSED


def test_dismiss_close_keeps_status(db_session, sample_case):
    sample_case.pending_close = True
    sample_case.ai_brief = {"close_suggestion_rationale": "x", "summary": "keep"}
    db_session.commit()
    assert (
        client.post(f"/api/v1/cases/{sample_case.id}/dismiss-close").status_code == 204
    )
    db_session.expire_all()
    case = db_session.get(Case, sample_case.id)
    assert case.status == CaseStatus.INTAKE
    assert case.pending_close is False
    assert case.ai_brief == {"summary": "keep"}


def test_close_decisions_require_edit_access(auth_enabled, db_session, sample_case):
    other = auth_service.create_user(
        db_session,
        email="other@example.com",
        password="password123",  # pragma: allowlist secret
    )
    sample_case.owner_id = _admin(db_session).id
    db_session.commit()
    c = TestClient(app, follow_redirects=False)
    c.post(
        "/api/v1/auth/login",
        json={
            "email": other.email,
            "password": "password123",  # pragma: allowlist secret
        },
    )
    resp = c.post(f"/api/v1/cases/{sample_case.id}/confirm-close")
    assert resp.status_code in (403, 404)
    assert set(resp.json()) == {"detail", "code"}


# --- search ------------------------------------------------------------------


def test_search_returns_cases_documents_and_unique_contacts(db_session, sample_case):
    db_session.add_all(
        [
            Document(
                title="Weber letter 1", case_id=sample_case.id, sender="RA Müller"
            ),
            Document(
                title="Weber letter 2", case_id=sample_case.id, sender="RA Müller"
            ),
        ]
    )
    sample_case.title = "Weber ./. Weber"
    db_session.commit()
    body = client.get("/api/v1/search", params={"q": "Weber"}).json()
    assert [c["id"] for c in body["cases"]] == [sample_case.id]
    assert {d["title"] for d in body["documents"]} == {
        "Weber letter 1",
        "Weber letter 2",
    }
    assert body["contacts"] == [{"name": "RA Müller"}]
    assert body["total"] == 3


def test_search_limit_caps_documents_and_contacts(db_session, sample_case):
    db_session.add_all(
        [
            Document(title=f"Weber letter {i}", case_id=sample_case.id, sender=f"S{i}")
            for i in range(14)
        ]
    )
    db_session.commit()
    # ``limit`` is shared six ways across result kinds.
    body = client.get("/api/v1/search", params={"q": "letter", "limit": 12}).json()
    assert len(body["documents"]) == 2
    assert len(body["contacts"]) == 2
    body = client.get("/api/v1/search", params={"q": "letter", "limit": 120}).json()
    assert len(body["documents"]) == 14
    assert len(body["contacts"]) == 14
    for bad in (5, 121):
        resp = client.get("/api/v1/search", params={"q": "letter", "limit": bad})
        assert resp.status_code == 422


def test_search_requires_two_characters(db_session):
    resp = client.get("/api/v1/search", params={"q": "W"})
    assert resp.status_code == 422
    assert resp.json()["code"] == "validation_error"


# --- worker queue ------------------------------------------------------------


def test_worker_queue_lists_failed_docs_and_retries_them(db_session):
    admin = _admin(db_session)
    doc = Document(
        title="Broken.pdf",
        owner_id=admin.id,
        case_id=None,
        pipeline_state=PipelineState.FAILED,
    )
    db_session.add(doc)
    db_session.commit()

    body = client.get("/api/v1/worker-queue").json()
    assert body["counts"] == {
        "executing": 0,
        "queued": 0,
        "blocked": 0,
        "failed": 1,
        "ai_inflight": 0,
    }
    assert body["failed"][0]["doc_id"] == doc.id
    assert body["failed"][0]["title"] == "Broken.pdf"

    with patch("app.tasks.dispatch.dispatch_task") as dispatch:
        resp = client.post("/api/v1/worker-queue/retry-failed")
    assert resp.status_code == 200
    assert {call.args[1] for call in dispatch.call_args_list} == {doc.id}


def test_create_case_rejects_unsafe_ids(db_session):
    resp = client.post(
        "/api/v1/cases", json={"case_id": "a/b", "title": "x", "court_name": "AG"}
    )
    assert resp.status_code == 422


def _ai_instance(db, inst_id: str, base_url: str) -> None:
    from app.services import ai_config

    ai_config.save_instance(
        db,
        {"id": inst_id, "label": inst_id, "base_url": base_url, "provider": "auto"},
    )


def test_shell_reports_local_ai_when_every_endpoint_is_local(db_session):
    _ai_instance(db_session, "inst_local", "http://127.0.0.1:11434")
    assert client.get("/api/v1/shell").json()["ai_external"] is False


def test_shell_reports_an_external_chat_endpoint(db_session):
    from app.services import ai_config

    _ai_instance(db_session, "inst_local", "http://127.0.0.1:11434")
    _ai_instance(db_session, "inst_cloud", "https://api.openai.com/v1")
    ai_config.set_active(db_session, "chat", "inst_cloud")
    assert client.get("/api/v1/shell").json()["ai_external"] is True


@pytest.mark.parametrize("enabled", [True, False], ids=["on", "off"])
def test_shell_reports_the_verifier_only_while_it_is_on(db_session, enabled):
    from app.services import ai_config
    from app.services.ai_config import VerifierSettings

    _ai_instance(db_session, "inst_local", "http://127.0.0.1:11434")
    _ai_instance(db_session, "inst_cloud", "https://api.anthropic.com")
    for role in ("chat", "embed", "ocr"):
        ai_config.set_active(db_session, role, "inst_local")
    ai_config.save_verifier_settings(
        db_session,
        VerifierSettings(
            enabled=enabled,
            instance_id="inst_cloud",
            model="claude-opus-5",
            groups=ai_config.VERIFIER_GROUPS,
            all_cases=True,
            case_ids=(),
        ),
    )
    db_session.commit()
    assert client.get("/api/v1/shell").json()["ai_external"] is enabled


@pytest.mark.parametrize(
    ("engine", "expected"), [("chandra", True), ("docling", False)]
)
def test_shell_counts_an_external_ocr_endpoint_only_while_chandra_reads(
    db_session, engine, expected
):
    from app.services import ai_config
    from app.services.user_settings_service import set_extraction_engine

    _ai_instance(db_session, "inst_local", "http://127.0.0.1:11434")
    _ai_instance(db_session, "inst_cloud", "https://ocr.example.com")
    ai_config.set_active(db_session, "chat", "inst_local")
    ai_config.set_active(db_session, "embed", "inst_local")
    ai_config.set_active(db_session, "ocr", "inst_cloud")
    set_extraction_engine(db_session, engine)
    db_session.commit()
    assert client.get("/api/v1/shell").json()["ai_external"] is expected


def test_shell_reports_an_external_embeddings_endpoint(db_session):
    from app.services import ai_config

    _ai_instance(db_session, "inst_local", "http://127.0.0.1:11434")
    _ai_instance(db_session, "inst_cloud", "https://api.openai.com/v1")
    ai_config.set_active(db_session, "chat", "inst_local")
    ai_config.set_active(db_session, "embed", "inst_cloud")
    assert client.get("/api/v1/shell").json()["ai_external"] is True


def test_shell_stays_up_when_the_ai_keys_cannot_be_decrypted(db_session, monkeypatch):
    """A wrong SECRETS_ENCRYPTION_KEY must not take every page down with it: no
    AI call can be made then, so nothing leaves and the note says so."""
    from cryptography.fernet import Fernet

    from app import config
    from app.services import ai_config

    ai_config.save_instance(
        db_session,
        {
            "id": "inst_cloud",
            "label": "Cloud",
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-test-not-a-real-key",  # pragma: allowlist secret
        },
    )
    monkeypatch.setattr(
        config, "SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode()
    )
    resp = client.get("/api/v1/shell")
    assert resp.status_code == 200
    assert resp.json()["ai_external"] is False


# --- card party names --------------------------------------------------------


def _card_for(db_session, case_id, parties=None, opposing=None):
    db_session.add(
        Case(
            id=case_id,
            title="t",
            status=CaseStatus.INTAKE,
            parties=parties,
            opposing_parties=opposing,
        )
    )
    db_session.commit()
    cards = client.get("/api/v1/cases").json()["cases"]
    return next(c for c in cards if c["id"] == case_id)


def _party(name, count, role="opposing"):
    return {"name": name, "role": role, "document_count": count}


def test_card_names_main_opponent_not_the_relative_with_one_document(db_session):
    card = _card_for(
        db_session,
        "P-1",
        [_party("Erika Beispiel", 21), _party("Karl Beispiel", 1)],
    )
    assert card["opposing_party"] == "Erika Beispiel"


def test_card_prefers_opponent_over_law_firms_with_more_documents(db_session):
    card = _card_for(
        db_session,
        "P-2",
        [
            _party("Müller Rechtsanwälte", 40),
            _party("Kanzlei Schmidt & Partner", 30),
            _party("Erika Beispiel", 5),
        ],
    )
    assert card["opposing_party"] == "Erika Beispiel"


def test_card_falls_back_to_law_firm_when_only_law_firms(db_session):
    card = _card_for(
        db_session,
        "P-3",
        [_party("Kanzlei A", 2), _party("Müller Rechtsanwälte", 7)],
    )
    assert card["opposing_party"] == "Müller Rechtsanwälte"


def test_card_user_set_opposing_parties_win(db_session):
    card = _card_for(
        db_session,
        "P-4",
        [_party("Erika Beispiel", 21)],
        opposing=["Kanzlei Huber", "Hans Meier"],
    )
    assert card["opposing_party"] == "Hans Meier"


def test_card_user_set_all_law_firms_takes_first(db_session):
    card = _card_for(
        db_session,
        "P-5",
        [_party("Erika Beispiel", 21)],
        opposing=["Kanzlei Huber", "Müller Rechtsanwälte"],
    )
    assert card["opposing_party"] == "Kanzlei Huber"


def test_card_without_parties_is_unknown(db_session):
    card = _card_for(db_session, "P-6")
    assert card["opposing_party"] == "Unknown"
    assert card["client_name"] == "Unknown"


def test_card_client_is_configured_own_name(db_session):
    from app.services.user_settings_service import set_party_identity

    set_party_identity({"own_self": "Max Mustermann", "own_parties": []}, db_session)
    db_session.commit()
    card = _card_for(db_session, "P-7", [_party("Other Own", 3, role="own")])
    assert card["client_name"] == "Max Mustermann"


def test_card_client_falls_back_to_own_entry_with_most_documents(db_session):
    card = _card_for(
        db_session,
        "P-8",
        [_party("Small Own", 1, role="own"), _party("Big Own", 9, role="own")],
    )
    assert card["client_name"] == "Big Own"


# --- search by number ----------------------------------------------------------


def _as_user(user):
    from app.dependencies import get_current_user

    app.dependency_overrides[get_current_user] = lambda: user


def _plain_user(db, email):
    from app.models.enums import UserRole

    user = User(email=email, password_hash="x", role=UserRole.USER)
    db.add(user)
    db.flush()
    return user


def _search(q, **params):
    resp = client.get("/api/v1/search", params={"q": q, **params})
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.parametrize("q", ["d-%d", "D-%d", " #%d ", "#d-%d", "#D-%d"])
def test_search_document_number_forms_find_only_that_document(
    db_session, sample_case, q
):
    other = Document(title="Other", content="mentions 126", case_id=sample_case.id)
    doc = Document(title="Target", case_id=sample_case.id)
    db_session.add_all([other, doc])
    db_session.commit()
    body = _search(q % doc.id)
    assert [d["id"] for d in body["documents"]] == [doc.id]
    assert body["bundles"] == []
    assert body["cases"] == []


def test_search_bare_number_leads_with_document_once_then_text(db_session, sample_case):
    texty = Document(title="Aaa", content="see 9999999", case_id=sample_case.id)
    db_session.add(texty)
    db_session.flush()
    exact = Document(title="Exact", case_id=sample_case.id)
    db_session.add(exact)
    db_session.commit()
    texty.content = f"see {exact.id:02d}"
    exact.content = f"own number {exact.id:02d}"
    db_session.commit()
    body = _search(f"{exact.id:02d}", limit=12)
    ids = [d["id"] for d in body["documents"]]
    assert ids[0] == exact.id
    assert ids.count(exact.id) == 1
    assert texty.id in ids
    assert len(ids) <= 2


def test_search_number_finds_dismissed_document(db_session, sample_case):
    from app.models.enums import DocumentStatus

    doc = Document(
        title="Gone", case_id=sample_case.id, status=DocumentStatus.DISMISSED
    )
    db_session.add(doc)
    db_session.commit()
    assert [d["id"] for d in _search(f"d-{doc.id}")["documents"]] == [doc.id]


def test_search_number_finds_bundle_in_triage(db_session):
    admin = _admin(db_session)
    batch = IngestBatch(
        owner_id=admin.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
        subject="Klage vom Montag",
    )
    db_session.add(batch)
    db_session.flush()
    docs = [
        Document(title=f"Part {i}", owner_id=admin.id, ingest_batch_id=batch.id)
        for i in range(2)
    ]
    db_session.add_all(docs)
    db_session.commit()
    for q in (f"ib-{batch.id}", f"IB-{batch.id:04d}"):
        body = _search(q)
        assert body["documents"] == []
        assert body["bundles"] == [
            {
                "batch_id": batch.id,
                "key": f"batch-{batch.id}",
                "title": "Klage vom Montag",
                "doc_count": 2,
            }
        ]
        assert body["total"] == 1
    body = _search(f"{batch.id:04d}")
    assert [b["batch_id"] for b in body["bundles"]] == [batch.id]
    # Documents in triage carry their bundle.
    doc_body = _search(f"d-{docs[0].id}")
    assert doc_body["documents"][0]["batch_id"] == batch.id
    assert doc_body["documents"][0]["triage_key"] == f"batch-{batch.id}"
    batch.subject = None
    db_session.commit()
    assert _search(f"ib-{batch.id}")["bundles"][0]["title"] == "Part 0"


def test_search_filed_bundle_is_not_returned(db_session, sample_case):
    admin = _admin(db_session)
    batch = IngestBatch(
        owner_id=admin.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.CONFIRMED,
        case_id=sample_case.id,
    )
    db_session.add(batch)
    db_session.flush()
    doc = Document(
        title="Filed",
        owner_id=admin.id,
        ingest_batch_id=batch.id,
        case_id=sample_case.id,
        confirmed_at=now_utc(),
    )
    db_session.add(doc)
    db_session.commit()
    assert _search(f"ib-{batch.id}")["bundles"] == []
    assert _search(f"d-{doc.id}")["documents"][0]["triage_key"] is None


def test_search_huge_number_is_no_error(db_session):
    for q in ("99999999999999999999", "d-99999999999999999999", "ib-4294967296"):
        body = _search(q)
        assert body["documents"] == [] and body["bundles"] == []


def test_search_number_never_reveals_another_users_objects(db_session):
    me = _plain_user(db_session, "me@example.com")
    them = _plain_user(db_session, "them@example.com")
    batch = IngestBatch(
        owner_id=them.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
    )
    db_session.add(batch)
    db_session.flush()
    theirs = Document(
        title="Secret", content="secret", owner_id=them.id, ingest_batch_id=batch.id
    )
    db_session.add(theirs)
    db_session.commit()
    _as_user(me)
    try:
        for q in (f"{theirs.id:02d}", f"d-{theirs.id}", f"ib-{batch.id}", "secret"):
            body = _search(q)
            assert body["documents"] == [] and body["bundles"] == []
            assert body["total"] == 0
    finally:
        from app.dependencies import get_current_user

        app.dependency_overrides.pop(get_current_user, None)


def test_search_user_finds_own_triage_document_by_number_and_text(db_session):
    me = _plain_user(db_session, "me2@example.com")
    batch = IngestBatch(
        owner_id=me.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
    )
    db_session.add(batch)
    db_session.flush()
    mine = Document(
        title="Mein Entwurf",
        content="Zebrastreifen",
        owner_id=me.id,
        ingest_batch_id=batch.id,
    )
    db_session.add(mine)
    db_session.commit()
    _as_user(me)
    try:
        for q in (f"d-{mine.id}", "Zebrastreifen"):
            body = _search(q)
            assert [d["id"] for d in body["documents"]] == [mine.id]
            assert body["documents"][0]["triage_key"] == f"batch-{batch.id}"
        assert [b["batch_id"] for b in _search(f"ib-{batch.id}")["bundles"]] == [
            batch.id
        ]
    finally:
        from app.dependencies import get_current_user

        app.dependency_overrides.pop(get_current_user, None)


def test_search_hidden_exact_document_does_not_take_a_slot(db_session):
    me = _plain_user(db_session, "me3@example.com")
    them = _plain_user(db_session, "them3@example.com")
    theirs = Document(title="Secret", owner_id=them.id)
    db_session.add(theirs)
    db_session.flush()
    mine = Document(
        title="Mein Brief", content=f"Aktenzeichen {theirs.id:02d}", owner_id=me.id
    )
    db_session.add(mine)
    db_session.commit()
    _as_user(me)
    try:
        # limit=6 leaves a single document slot.
        body = _search(f"{theirs.id:02d}", limit=6)
        assert [d["id"] for d in body["documents"]] == [mine.id]
    finally:
        from app.dependencies import get_current_user

        app.dependency_overrides.pop(get_current_user, None)


def test_search_finds_source_only_bundle_by_number(db_session):
    admin = _admin(db_session)
    batch = IngestBatch(
        owner_id=admin.id,
        source_type=IngestBatchSourceType.EMAIL,
        status=IngestBatchStatus.OPEN,
        subject="Nur Mail",
        email_sources=[{"id": "s1"}],
        source_review_acknowledged=False,
    )
    db_session.add(batch)
    db_session.commit()
    body = _search(f"ib-{batch.id}")
    assert body["bundles"] == [
        {
            "batch_id": batch.id,
            "key": f"batch-{batch.id}",
            "title": "Nur Mail",
            "doc_count": 0,
        }
    ]


def test_search_hidden_text_match_does_not_take_a_slot(db_session):
    me = _plain_user(db_session, "me4@example.com")
    them = _plain_user(db_session, "them4@example.com")
    # Created first, so it sorts ahead of the visible match.
    theirs = Document(title="Secret", content="needle4711", owner_id=them.id)
    db_session.add(theirs)
    db_session.flush()
    mine = Document(title="Mein Brief", content="needle4711", owner_id=me.id)
    db_session.add(mine)
    db_session.commit()
    _as_user(me)
    try:
        # limit=6 leaves a single document slot.
        body = _search("needle4711", limit=6)
        assert [d["id"] for d in body["documents"]] == [mine.id]
    finally:
        from app.dependencies import get_current_user

        app.dependency_overrides.pop(get_current_user, None)
