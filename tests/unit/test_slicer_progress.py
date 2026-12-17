"""Slicing prep progress is merged into meta, never replacing the recovery clock."""

import contextlib

import pytest
from PIL import Image

from app.models.database import IngestBatch, User
from app.models.enums import IngestBatchSourceType, IngestBatchStatus
from app.services.ingestion.slicer import _write_progress


@pytest.mark.unit
def test_progress_keeps_dispatch_metadata(db_session):
    owner = db_session.query(User).filter_by(email="admin@localhost").one()
    batch = IngestBatch(
        owner_id=owner.id,
        source_type=IngestBatchSourceType.SCAN,
        status=IngestBatchStatus.AWAITING_SLICING,
        meta={"slicing": {"status": "preparing", "dispatched_at": "2026-10-09T10:00"}},
    )
    db_session.add(batch)
    db_session.commit()

    _write_progress(db_session, batch, 5, 69, "ocr")

    db_session.refresh(batch)
    slicing = batch.meta["slicing"]
    assert slicing["dispatched_at"] == "2026-10-09T10:00"
    assert slicing["status"] == "preparing"
    assert slicing["progress"] == {"done": 5, "total": 69, "phase": "ocr"}


def _scan_batch(db_session, tmp_path, pages: int) -> IngestBatch:
    import pypdfium2 as pdfium

    pdf = tmp_path / "original.pdf"
    doc = pdfium.PdfDocument.new()
    for _ in range(pages):
        doc.new_page(600, 900)
    doc.save(str(pdf))
    doc.close()
    owner = db_session.query(User).filter_by(email="admin@localhost").one()
    batch = IngestBatch(
        owner_id=owner.id,
        source_type=IngestBatchSourceType.SCAN,
        raw_source_path=str(pdf),
        status=IngestBatchStatus.AWAITING_SLICING,
        meta={"slicing": {"status": "preparing"}},
    )
    db_session.add(batch)
    db_session.commit()
    return batch


@pytest.fixture
def judged(monkeypatch):
    """Capture the boundaries prepare() hands the AI; it agrees with all but page 2.

    The outline pass is stubbed out: it answers nothing, so kinds stay as judged.
    """
    from app.services.ingestion import slicer

    seen: list = []

    async def fake(candidates, model):
        seen.extend(candidates)
        return {
            c.page: {"is_new_document": c.page != 2, "confidence": "high"}
            for c in candidates
        }

    async def no_outline(prompt, n_parts, model):
        return {}

    monkeypatch.setattr(slicer, "_ai_cut_judgments", fake)
    monkeypatch.setattr(slicer, "_ai_outline", no_outline)
    return seen


@pytest.mark.unit
def test_prepare_ocrs_the_full_render_and_saves_a_small_thumbnail(
    db_session, tmp_path, monkeypatch, judged
):
    """OCR must see the full 120-DPI render; only the saved thumbnail is shrunk."""
    from app.services.ingestion import slicer

    batch = _scan_batch(db_session, tmp_path, 2)
    seen: list[tuple[int, int]] = []
    monkeypatch.setattr(
        slicer, "_ocr_page_text", lambda img: seen.append(img.size) or "text"
    )

    slicer.prepare(batch.id)

    assert len(seen) == 2
    assert all(max(size) > slicer._THUMBNAIL_LONG_EDGE for size in seen)
    db_session.refresh(batch)
    slicing = batch.meta["slicing"]
    assert slicing["status"] == "ready"
    thumb = Image.open(slicing["pages"][0]["thumbnail_path"])
    assert max(thumb.size) == slicer._THUMBNAIL_LONG_EDGE


@pytest.mark.unit
def test_prepare_asks_the_ai_about_every_boundary_even_without_signals(
    db_session, tmp_path, monkeypatch, judged
):
    from app.services.ingestion import slicer

    batch = _scan_batch(db_session, tmp_path, 4)
    texts = iter(
        [
            "alpha bravo charlie delta echo foxtrot golf hotel india",
            "juliet kilo lima mike november oscar papa quebec romeo",
            "sierra tango uniform victor whiskey xray yankee zulu apfel",
            "birne citrone dattel erdbeere feige guave himbeere ingwer",
        ]
    )
    monkeypatch.setattr(slicer, "_ocr_page_text", lambda img: next(texts))

    slicer.prepare(batch.id)

    assert [c.page for c in judged] == [2, 3, 4]
    assert all(c.signals == () for c in judged)
    db_session.refresh(batch)
    # the AI's verdicts, not the candidate list, decide the cuts
    assert [c["page"] for c in batch.meta["slicing"]["proposed_cuts"]] == [3, 4]


@pytest.mark.unit
def test_prepare_above_the_page_cap_judges_only_signalled_boundaries(
    db_session, tmp_path, monkeypatch, judged, caplog
):
    from app.services.ingestion import slicer

    batch = _scan_batch(db_session, tmp_path, 4)
    monkeypatch.setattr(slicer, "_AI_MAX_PAGES", 3)
    texts = iter(
        [
            "alpha bravo charlie delta echo foxtrot golf hotel india",
            "juliet kilo lima mike november oscar papa quebec romeo",
            "Anlage K 3 Kontoauszug Sparkasse",
            "sierra tango uniform victor whiskey xray yankee zulu apfel",
        ]
    )
    monkeypatch.setattr(slicer, "_ocr_page_text", lambda img: next(texts))

    slicer.prepare(batch.id)

    assert [c.page for c in judged] == [3]
    assert "enclosure_marker" in judged[0].signals
    assert "skipping 2" in caplog.text


@pytest.mark.unit
def test_prepare_takes_kinds_from_the_outline_and_records_it(
    db_session, tmp_path, monkeypatch
):
    """The per-boundary judgment says 'letter' for the forwarded part; the outline corrects it."""
    from app.services.ingestion import slicer

    batch = _scan_batch(db_session, tmp_path, 3)
    monkeypatch.setattr(
        slicer, "_ocr_page_text", lambda img: "Sehr geehrte Damen und Herren, Betreff"
    )

    async def judge(candidates, model):
        return {
            c.page: {"is_new_document": True, "kind": "letter", "notes": "new"}
            for c in candidates
        }

    prompts: list[str] = []

    async def outline(prompt, n_parts, model):
        prompts.append(prompt)
        return {
            "parts": [
                {"part": 1, "kind": "letter", "notes": "court cover"},
                {"part": 2, "kind": "attachment", "notes": "forwarded"},
                {"part": 3, "kind": "garbage"},
            ]
        }

    monkeypatch.setattr(slicer, "_ai_cut_judgments", judge)
    monkeypatch.setattr(slicer, "_ai_outline", outline)

    slicer.prepare(batch.id)

    db_session.refresh(batch)
    cuts = batch.meta["slicing"]["proposed_cuts"]
    assert [(c["page"], c["kind"]) for c in cuts] == [(2, "attachment"), (3, "letter")]
    assert "outline: forwarded" in cuts[0]["notes"]
    assert "Part 3 (pages 3-3)" in prompts[0]


@pytest.mark.unit
def test_prepare_survives_a_failing_outline(db_session, tmp_path, monkeypatch):
    from app.services.ingestion import slicer

    batch = _scan_batch(db_session, tmp_path, 3)
    monkeypatch.setattr(slicer, "_ocr_page_text", lambda img: "Sehr geehrte Damen")

    async def judge(candidates, model):
        return {c.page: {"is_new_document": True, "kind": "letter"} for c in candidates}

    async def broken(prompt, n_parts, model):
        raise RuntimeError("model down")

    monkeypatch.setattr(slicer, "_ai_cut_judgments", judge)
    monkeypatch.setattr(slicer, "_ai_outline", broken)

    slicer.prepare(batch.id)

    db_session.refresh(batch)
    assert batch.meta["slicing"]["status"] == "ready"
    assert [c["kind"] for c in batch.meta["slicing"]["proposed_cuts"]] == [
        "letter",
        "letter",
    ]


@pytest.mark.unit
def test_prepare_folds_a_courts_forwarded_filings_under_its_cover(
    db_session, tmp_path, monkeypatch
):
    """Batch #4's shape: the forwarding sentence sits past the stored head, the
    per-boundary judgment calls the motion a letter, and the outline (blind to
    the sentence) agrees. The relay rule still makes the whole run one bundle."""
    from app.services.ingestion import slicer

    pages_text = [
        "Amtsgericht Ingolstadt Abteilung für Familiensachen "
        + "Anschrift " * 60
        + "Sehr geehrter Herr Hansen,\n\nanbei wird Ihnen das Gesuch um "
        "Verfahrenskostenhilfe zusammen mit der Antragsschrift übersandt.",
        "Seite 2 Mit freundlichen Grüßen Auf Anordnung",
        "1 1 An: Amtsgericht Ingolstadt Az.: 003 F 1221/26 Sehr geehrte Frau Richterin,",
        "Amtsgericht Ingolstadt Sehr geehrte Frau Liu, ab Bekanntgabe Stellung nehmen",
        "An: Amtsgericht Ingolstadt Az.: 3 F 2022/23 Sehr geehrte Damen und Herren,",
    ]
    batch = _scan_batch(db_session, tmp_path, len(pages_text))
    texts = iter(pages_text)
    monkeypatch.setattr(slicer, "_ocr_page_text", lambda img: next(texts))

    async def judge(candidates, model):
        return {
            c.page: {"is_new_document": True, "kind": "letter", "notes": "new"}
            for c in candidates
            if c.page in (3, 4, 5)
        }

    prompts: list[str] = []

    async def outline(prompt, n_parts, model):
        prompts.append(prompt)
        return {"parts": [{"part": i, "kind": "letter"} for i in range(1, n_parts + 1)]}

    monkeypatch.setattr(slicer, "_ai_cut_judgments", judge)
    monkeypatch.setattr(slicer, "_ai_outline", outline)

    slicer.prepare(batch.id)

    db_session.refresh(batch)
    slicing = batch.meta["slicing"]
    assert [(c["page"], c["kind"]) for c in slicing["proposed_cuts"]] == [
        (3, "forwarded"),
        (4, "forwarded"),
        (5, "forwarded"),
    ]
    assert "relay: anbei wird Ihnen" in slicing["proposed_cuts"][0]["notes"]
    assert "Forwards: anbei wird Ihnen" in prompts[0]
    assert slicing["pages"][0]["court_letterhead"] is True
    assert slicing["pages"][2]["court_letterhead"] is False


@pytest.fixture(autouse=True)
def gate_log(monkeypatch):
    """Replace the GPU gate (never the live Redis) with one that records enter/exit."""
    from app.services.ingestion import slicer

    events: list = []

    @contextlib.contextmanager
    def gate(family, *, host=None, label=None, defer_to_ingest=True):
        events.append(("enter", family, defer_to_ingest))
        try:
            yield "token"
        finally:
            events.append("exit")

    monkeypatch.setattr(slicer, "model_gate", gate)
    return events


@pytest.mark.unit
def test_prepare_holds_the_gate_around_each_ai_call_only(
    db_session, tmp_path, monkeypatch, gate_log
):
    from app.services.ingestion import slicer

    batch = _scan_batch(db_session, tmp_path, 3)
    monkeypatch.setattr(
        slicer, "_ocr_page_text", lambda img: gate_log.append("ocr") or "Sehr geehrte"
    )

    async def judge(candidates, model):
        gate_log.append("judge")
        return {c.page: {"is_new_document": True, "kind": "letter"} for c in candidates}

    async def outline(prompt, n_parts, model):
        gate_log.append("outline")
        return {}

    monkeypatch.setattr(slicer, "_ai_cut_judgments", judge)
    monkeypatch.setattr(slicer, "_ai_outline", outline)

    slicer.prepare(batch.id)

    held = ("enter", "qwen", False)
    assert gate_log == ["ocr"] * 3 + [held, "judge", "exit", held, "outline", "exit"]
    db_session.refresh(batch)
    assert batch.meta["slicing"]["ai_failed"] == 0


@pytest.mark.unit
def test_prepare_counts_the_failed_judgments(
    db_session, tmp_path, monkeypatch, gate_log
):
    from app.services.ingestion import slicer

    batch = _scan_batch(db_session, tmp_path, 4)
    monkeypatch.setattr(slicer, "_ocr_page_text", lambda img: "text")

    async def judge(boundary, model, client):
        if boundary.page == 3:
            return {"is_new_document": False}
        raise TimeoutError("read timed out")

    monkeypatch.setattr(slicer, "_ai_cut_judgment", judge)

    slicer.prepare(batch.id)

    db_session.refresh(batch)
    assert batch.meta["slicing"]["status"] == "ready"
    assert batch.meta["slicing"]["ai_failed"] == 2
    assert gate_log == [("enter", "qwen", False), "exit"]


@pytest.mark.unit
def test_prepare_releases_the_gate_when_the_batch_raises(
    db_session, tmp_path, monkeypatch, gate_log
):
    from app.services.ingestion import slicer

    batch = _scan_batch(db_session, tmp_path, 3)
    monkeypatch.setattr(slicer, "_ocr_page_text", lambda img: "text")

    async def broken(candidates, model):
        raise RuntimeError("model down")

    monkeypatch.setattr(slicer, "_ai_cut_judgments", broken)

    slicer.prepare(batch.id)

    db_session.refresh(batch)
    assert batch.meta["slicing"]["status"] == "ready"
    assert batch.meta["slicing"]["ai_failed"] == 2
    assert gate_log == [("enter", "qwen", False), "exit"]


@pytest.mark.unit
def test_prepare_ends_ready_when_the_gate_times_out(db_session, tmp_path, monkeypatch):
    from app.services.ingestion import slicer
    from app.services.model_gate import ModelGateTimeout

    batch = _scan_batch(db_session, tmp_path, 4)
    monkeypatch.setattr(slicer, "_ocr_page_text", lambda img: "text")

    @contextlib.contextmanager
    def busy(family, **kwargs):
        raise ModelGateTimeout("busy")
        yield

    monkeypatch.setattr(slicer, "model_gate", busy)

    slicer.prepare(batch.id)

    db_session.refresh(batch)
    assert batch.meta["slicing"]["status"] == "ready"
    assert batch.meta["slicing"]["ai_failed"] == 3
    assert batch.meta["slicing"]["proposed_cuts"] == []


@pytest.mark.unit
@pytest.mark.parametrize("meta, expected", [({"ai_failed": 2}, 2), ({}, 0)])
def test_slicing_view_reports_failed_judgments(db_session, tmp_path, meta, expected):
    from app.api.v1.slicing import _view

    batch = _scan_batch(db_session, tmp_path, 1)
    batch.meta = {"slicing": {"status": "ready", **meta}}

    assert _view(batch).ai_failed == expected
