"""A document read in several windows must get through ENRICH, CLAIMS and ENTITIES.

The windowed stages suffix their debug label with the window number. That
suffix once contained an underscore, so ``_LABEL_RE`` took ``7_enricher`` for
the document id and ``int()`` failed after the call had already run. Only the
HTTP streaming layer is stubbed here; label parsing, the run index
(``runs.jsonl``) and the debug files are the real ones.
"""

import json
from unittest.mock import patch

import pytest

import app.config
from app.models.database import Document, IngestBatch
from app.models.enums import IngestBatchSourceType, OriginatorType, SignificanceTier
from app.services.ai_summary import content_windows
from app.services.intelligence import _ai_call
from app.services.intelligence.ai_options import AI_CONTEXT_CHARS


class _FakeResponse:
    is_success = True
    status_code = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_lines(self):
        # ENRICH refuses an answer naming neither tier nor type; the other
        # stages' schemas ignore the field.
        answer = json.dumps({"document_type": "correspondence"})
        # One line per wire format: the parser of the other provider ignores it.
        yield json.dumps({"response": answer, "done": False})
        yield "data: " + json.dumps({"choices": [{"delta": {"content": answer}}]})
        yield json.dumps({"response": "", "done": True})
        yield "data: [DONE]"


class _FakeClient:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, *a, **k):
        return _FakeResponse()


@pytest.fixture
def windowed_doc(db_session, sample_case):
    page = "Der Kläger trägt vor, dass der Vertrag wirksam gekündigt wurde. " * 40
    pages = [f"--- PAGE {n} ---\n{page}" for n in range(1, 60)]
    batch = IngestBatch(source_type=IngestBatchSourceType.MANUAL)
    db_session.add(batch)
    db_session.flush()
    doc = Document(
        ingest_batch_id=batch.id,
        title="Langer Schriftsatz",
        content="\n\n".join(pages),
        case_id=sample_case.id,
        significance_tier=SignificanceTier.SIGNIFICANT,
        originator_type=OriginatorType.OWN,
    )
    db_session.add(doc)
    db_session.commit()
    db_session.refresh(doc)
    assert len(doc.content) > AI_CONTEXT_CHARS
    assert len(content_windows(doc)) >= 2
    return doc


@pytest.fixture
def runs(monkeypatch):
    """Reader of the rows the real ``record_run`` appended to ``runs.jsonl``."""
    monkeypatch.setattr(_ai_call.httpx, "Client", _FakeClient)
    index = app.config.DATA_DIR / "ai_debug" / "runs.jsonl"
    before = len(index.read_text().splitlines()) if index.exists() else 0

    def read() -> list[dict]:
        lines = index.read_text().splitlines() if index.exists() else []
        return [json.loads(line) for line in lines[before:]]

    return read


def _run(module, db_session, doc):
    with (
        patch("app.config.SessionLocal", return_value=db_session),
        patch.object(db_session, "close"),
    ):
        return module(doc.id)


def _assert_windowed_runs(runs, doc, stage):
    rows = runs()
    mine = [r for r in rows if r["doc_id"] == doc.id and r["stage"].startswith(stage)]
    assert len(mine) >= 2
    assert {r["scope_id"] for r in mine} == {str(doc.id)}
    assert {r["batch_id"] for r in mine} == {doc.ingest_batch_id}
    assert {r["case_id"] for r in mine} == {doc.case_id}
    # Every window groups under the plain stage name (two-pass adds "-p1").
    assert {r["stage"] for r in mine} <= {stage, f"{stage}-p1", "enricherreduce"}


@pytest.mark.unit
def test_enrich_reads_every_window(db_session, windowed_doc, runs):
    from app.services.intelligence.document_enricher import enrich

    _run(enrich, db_session, windowed_doc)
    _assert_windowed_runs(runs, windowed_doc, "enricher")


@pytest.mark.unit
def test_claims_extract_reads_every_window(db_session, windowed_doc, runs):
    from app.services.intelligence.claim_extractor import extract

    _run(extract, db_session, windowed_doc)
    _assert_windowed_runs(runs, windowed_doc, "claims")


@pytest.mark.unit
def test_entities_extract_reads_every_window(db_session, windowed_doc, runs):
    from app.services.intelligence.entity_extractor import extract

    assert _run(extract, db_session, windowed_doc) is None
    _assert_windowed_runs(runs, windowed_doc, "entities")
