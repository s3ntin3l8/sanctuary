"""3c — Prepare slicing candidates for a multi-page scanned PDF batch."""

import asyncio
import difflib
import logging
import os
import re
import time
from typing import Any, NamedTuple, cast

import httpx
import pypdfium2 as pdfium
from PIL import Image
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.async_utils import run_async
from app.core.paths import resolve_storage_path
from app.core.safe_error import describe_exception
from app.models.database import Document, IngestBatch
from app.models.enums import IngestBatchStatus
from app.services.ai_config import config_host_key, get_chat_config
from app.services.ai_provider import (
    ProviderType,
    chat_provider,
    is_external_endpoint,
    with_interactive_priority,
)
from app.services.ai_run_index import record_run
from app.services.ingestion import ocr_crosscheck
from app.services.intelligence._court_identity import court_name_offset
from app.services.intelligence.prompts import SLICING_CUT_SYSTEM, SLICING_OUTLINE_SYSTEM
from app.services.intelligence.schemas import CutJudgment, SliceOutline
from app.services.model_gate import model_gate
from app.services.request_slots import request_slot_async
from app.services.slicing_service import SPLIT_SUGGESTION_KEY, suggested_cuts

logger = logging.getLogger(__name__)

_THUMBNAIL_LONG_EDGE = 400
_THUMBNAIL_DPI = 120
_TEXT_HEAD_CHARS = 500
# A page with less OCR text than this is proposed for discarding (separator/blank).
_BLANK_PAGE_CHARS = 20
_TEXT_TAIL_CHARS = 500

# Every page boundary goes to the AI. Above this page count only boundaries with
# at least one heuristic signal do, so a huge scan cannot stall prep.
_AI_MAX_PAGES = int(os.getenv("SLICE_AI_MAX_PAGES", "200"))
# Judgment calls in flight at once; a local model serializes more than this anyway.
_AI_CONCURRENCY = int(os.getenv("SLICE_AI_CONCURRENCY", "4"))
# Per judgement, including the time the model server keeps it waiting.
_AI_TIMEOUT_SECONDS = float(os.getenv("SLICE_AI_TIMEOUT_SECONDS", "180"))
_AI_MAX_TOKENS = 300
_PREV_HEAD_CHARS = 300
# The marker must sit at the top of the page: "Anlagen: 3" in a letter's subject
# block is not an enclosure.
_MARKER_ZONE_CHARS = 120
# A page opening with one of these is an attachment, whatever the AI says.
_ATTACHMENT_SIGNALS = frozenset({"enclosure_marker", "transmittal_page"})
# Signals that the page itself shows a start. Confidence is derived from them
# (the model's own "high" was uncalibrated: every proposal came back high).
_START_SIGNALS = frozenset(
    {
        "page_reset",
        "az_change",
        "salutation_signature",
        "salutation_on_page",
        "enclosure_marker",
        "transmittal_page",
    }
)
# A page whose header repeats the previous page's is usually its continuation.
_HEADER_CHARS = 120
_HEADER_MIN_CHARS = 20
_HEADER_SIMILARITY = 0.8

# The outline pass: one call that sees every part and decides which are
# independent letters and which enclosures of the cover letter before them.
_OUTLINE_BUDGET_CHARS = 14000
_OUTLINE_MIN_PART_CHARS = 150
_OUTLINE_MAX_PART_CHARS = 700
_OUTLINE_BASE_TOKENS = 150
_OUTLINE_TOKENS_PER_PART = 70
# Prompt (<= _OUTLINE_BUDGET_CHARS, ~3.5k tokens) plus the largest answer
# (_OUTLINE_BASE_TOKENS + _OUTLINE_TOKENS_PER_PART * 93, ~6.7k) must fit.
_OUTLINE_NUM_CTX = 12288
_OUTLINE_TIMEOUT_SECONDS = 180.0


# ---------------------------------------------------------------------------
# OCR
# ---------------------------------------------------------------------------


def _ocr_page_text(image: Image.Image) -> str:
    """Run lightweight OCR on a single page image; return raw text."""
    try:
        return ocr_crosscheck.read_text(image)
    except Exception as exc:
        logger.warning("OCR failed for page: %s", describe_exception(exc))
        return ""


# ---------------------------------------------------------------------------
# Heuristic signals
# ---------------------------------------------------------------------------

_RE_PAGE_NUM = re.compile(r"\b(?:Seite\s+)?(\d+)\s*(?:/|von)\s*(\d+)\b", re.IGNORECASE)
# Number, register letters, running number, year. No boundary after the year: a
# suffix may be glued to it ("26 UF 288/26e"). Dashes beside the register and
# spaces around the slash are spellings normalize_az_court accepts too.
_RE_AZ = re.compile(
    r"\b(\d+)(?:\s*-)?\s*([A-Za-z]+)(?:\s*-)?\s*(\d+)\s*/\s*(\d{4}|\d{2})(?!\d)"
)
# OCR often glues a date to the file number behind it ("26.07.2024002 F 123/24").
_RE_FULL_DATE = re.compile(r"(?<!\d)\d{1,2}\.\d{1,2}\.\d{4}")
_RE_ENCLOSURE = re.compile(r"\b(?:Anlage|Annex|Anhang)\s*[A-Z0-9]*\b", re.IGNORECASE)
_RE_TRANSMITTAL = re.compile(r"\b[ÜU]bertragungsnachweis\b", re.IGNORECASE)
_RE_SALUTATION = re.compile(r"\b(?:Sehr geehrte|Dear|Hiermit|Betreff)\b", re.IGNORECASE)
_RE_SIGNATURE = re.compile(
    r"\b(?:Mit freundlichen Grüßen|Hochachtungsvoll|Yours sincerely)\b", re.IGNORECASE
)
_RE_DATE_LINE = re.compile(
    r"(?:(?:den |vom )?(\d{1,2}\.\d{1,2}\.\d{2,4})|"  # "den 15.04.2026" or "15.04.2026"
    r"(?:Berlin|Hamburg|München|Frankfurt|Köln|Stuttgart|Düsseldorf)[\s,]*(?:den |vom )?(\d{1,2}\.\d{1,2}\.\d{2,4})|"  # City + date
    r"(\d{1,2}\.\d{1,2}\.\d{4})"  # Standalone date
    r")",
    re.IGNORECASE,
)


def _signal_page_reset(prev_tail: str, curr_head: str) -> bool:
    m_prev = _RE_PAGE_NUM.search(prev_tail)
    m_curr = _RE_PAGE_NUM.search(curr_head)
    return bool(m_prev and m_curr and int(m_curr.group(1)) <= 1)


def _file_numbers(text: str) -> set[tuple[int, str, int, str]]:
    """The file numbers printed in ``text``, however spacing and zeros spell them."""
    return {
        (int(number), register.upper(), int(running), year[-2:])
        for number, register, running, year in _RE_AZ.findall(
            _RE_FULL_DATE.sub(" ", text)
        )
    }


def _signal_az_change(prev_head: str, curr_head: str) -> bool:
    az_prev = _file_numbers(prev_head)
    az_curr = _file_numbers(curr_head)
    return bool(az_prev and az_curr and not az_prev.intersection(az_curr))


def _signal_date_line(prev_tail: str, curr_head: str) -> bool:
    """Check if date line changed between pages (indicates new document)."""
    dates_prev = _RE_DATE_LINE.findall(prev_tail)
    dates_curr = _RE_DATE_LINE.findall(curr_head)
    if not (dates_prev and dates_curr):
        return False
    prev_dates = {d.group() if hasattr(d, "group") else str(d) for d in dates_prev if d}
    curr_dates = {d.group() if hasattr(d, "group") else str(d) for d in dates_curr if d}
    return bool(prev_dates and curr_dates and prev_dates != curr_dates)


def _header_key(text: str) -> str:
    """The top of a page with digits and spacing flattened, for header comparison."""
    return " ".join(re.sub(r"\d", "#", text.lower()[:_HEADER_CHARS]).split())


def _signal_repeated_header(prev_head: str, curr_head: str) -> bool:
    """The page opens with the same running header as the one before it."""
    a, b = _header_key(prev_head), _header_key(curr_head)
    if min(len(a), len(b)) < _HEADER_MIN_CHARS:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= _HEADER_SIMILARITY


def _boundary_signals(prev_head: str, prev_tail: str, curr_head: str) -> list[str]:
    """Names of the heuristics that fire on the boundary before ``curr_head``.

    Hints for the AI judgment, not a gate: a boundary with no signal is still
    judged (enclosure-to-enclosure cuts in court scans carry none).
    """
    signals = []
    if _signal_page_reset(prev_tail, curr_head):
        signals.append("page_reset")
    has_sig = bool(_RE_SIGNATURE.search(prev_tail))
    has_sal = bool(_RE_SALUTATION.search(curr_head))
    if has_sig and has_sal:
        signals.append("salutation_signature")
    elif has_sig:
        signals.append("signature_on_previous_page")
    elif has_sal:
        signals.append("salutation_on_page")
    if len(curr_head.strip()) < _BLANK_PAGE_CHARS:
        signals.append("blank_page")
    if _signal_az_change(prev_head, curr_head):
        signals.append("az_change")
    if _RE_ENCLOSURE.search(curr_head[:_MARKER_ZONE_CHARS]):
        signals.append("enclosure_marker")
    if _RE_TRANSMITTAL.search(curr_head):
        signals.append("transmittal_page")
    if _signal_date_line(prev_tail, curr_head):
        signals.append("date_line_change")
    if _signal_repeated_header(prev_head, curr_head):
        signals.append("repeated_header")
    return signals


# Cues that another letter starts on a page. The weaker start cues (a salutation
# or an "Anlage" mention alone) also turn up inside one long filing, which is why
# the slicer asks the AI about them; a hint without that judgement uses only these.
_PACKET_SIGNALS = frozenset(
    {"page_reset", "az_change", "transmittal_page", "salutation_signature"}
)


def likely_document_starts(page_texts: dict[int, str]) -> list[int]:
    """Pages after the first that open another letter, from the page text alone.

    A page counts when it shows a strong start cue against the page before it
    (page numbering restarts, a different Aktenzeichen, a transmission receipt,
    a signature followed by a salutation) or opens with a court's letterhead.
    No AI: this only decides whether the PDF is worth offering to split.
    """
    starts = []
    for page in sorted(page_texts):
        prev = page_texts.get(page - 1)
        if page == 1 or prev is None:
            continue
        text = page_texts[page]
        signals = _boundary_signals(
            prev[:_TEXT_HEAD_CHARS], prev[-_TEXT_TAIL_CHARS:], text[:_TEXT_HEAD_CHARS]
        )
        if _PACKET_SIGNALS.intersection(signals) or _page_court_letterhead(text):
            starts.append(page)
    return starts


# ---------------------------------------------------------------------------
# Court relays
# ---------------------------------------------------------------------------
# The sentence that makes a court letter a relay ("anbei wird Ihnen … übersandt")
# usually sits mid-page, outside the stored head and tail, so it is read from the
# full OCR text while it is still at hand and kept per page.
# The court name must open the page (markdown or scan noise may precede it).
_LETTERHEAD_CHARS = 80
_LETTERHEAD_MAX_OFFSET = 15
_RELAY_CUE_CHARS = 200
_RELAY_CUE_LOOKBACK = 60
_RELAY_CUE_PROMPT_CHARS = 120
_RE_ADDRESSEE_PREFIX = re.compile(r"\bAn(?:\s+(?:das|den))?\s*:?\s*$", re.IGNORECASE)
# Forwarding wording only: "Stellung nehmen" alone asks for a reply and "Abschrift"
# alone turns up in boilerplate about filing copies, so neither is a cue. The verb
# cues are tried first: "Bekanntgabe" also heads the title line of such covers
# ("Bekanntgabe Antragsschrift") and must not shadow the forwarding sentence.
_RE_RELAY_CUE = re.compile(
    r"übersende|übersandt|übersenden|\banbei\b|\banliegend|beigefügt"
    r"|in der Anlage|zur Kenntnisnahme",
    re.IGNORECASE,
)
_RE_RELAY_CUE_FALLBACK = re.compile(r"\bBekanntgabe\b", re.IGNORECASE)
_RE_SENTENCE_BREAK = re.compile(r"[.!?]\s|\n\s*\n")
_RE_SALUTATION_NAME = re.compile(
    r"Sehr\s+geehrte[rn]?\s+((?:Damen\s+und\s+Herren|Herr|Frau)[^,\n]{0,40})",
    re.IGNORECASE,
)


def _page_court_letterhead(text: str) -> bool:
    """The page opens with a court's name as its sender, not as an addressee
    ("An: Amtsgericht Ingolstadt" heads a filing to the court)."""
    head = text.strip()[:_LETTERHEAD_CHARS]
    at = court_name_offset(head)
    return (
        at is not None
        and at <= _LETTERHEAD_MAX_OFFSET
        and not _RE_ADDRESSEE_PREFIX.search(head[:at])
    )


def _page_relay_cue(text: str) -> str | None:
    """The sentence around the first forwarding phrase, flattened."""
    match = _RE_RELAY_CUE.search(text) or _RE_RELAY_CUE_FALLBACK.search(text)
    if match is None:
        return None
    # Scans often lack the full stop: the look-back is deliberately bounded, so a
    # title line before the sentence is not swept into the cue.
    start = max(0, match.start() - _RELAY_CUE_LOOKBACK)
    for brk in _RE_SENTENCE_BREAK.finditer(text, start, match.start()):
        start = brk.end()
    end_match = _RE_SENTENCE_BREAK.search(text, match.end())
    sentence = text[start : end_match.end() if end_match else len(text)]
    return " ".join(sentence.replace("*", " ").split())[:_RELAY_CUE_CHARS]


def _page_salutation(text: str) -> str | None:
    """Whom the page addresses ("herr hansen"), lower-cased."""
    match = _RE_SALUTATION_NAME.search(text)
    return " ".join(match.group(1).lower().split()) if match else None


# ---------------------------------------------------------------------------
# AI cut judgment
# ---------------------------------------------------------------------------


class _Boundary(NamedTuple):
    """The page boundary before ``page``, with the text the AI judges it on."""

    page: int
    prev_tail: str
    curr_head: str
    prev_head: str = ""
    signals: tuple[str, ...] = ()


def _judgment_prompt(b: _Boundary) -> str:
    signals = ", ".join(b.signals) or "none"
    return (
        f"Page {b.page - 1} starts:\n{b.prev_head[:_PREV_HEAD_CHARS]}\n\n"
        f"Page {b.page - 1} ends:\n{b.prev_tail}\n\n"
        f"Page {b.page} (the page in question) starts:\n{b.curr_head}\n\n"
        f"Heuristic signals: {signals}"
    )


async def _chat_json(
    client: httpx.AsyncClient,
    *,
    model: str,
    system_prompt: str,
    prompt: str,
    schema: type[BaseModel],
    max_tokens: int,
    num_ctx: int,
) -> dict:
    """One non-streaming, schema-constrained chat call; the parsed JSON object.

    Does not use call_json_ai: the slicer runs these as async tasks (parallel
    boundary judgments), non-streaming with a tight timeout, and every caller
    silently falls back on failure — different semantics from the sequential
    intelligence pipeline helpers.
    """
    params = await chat_provider.get_generate_params(
        model=model,
        prompt=prompt,
        system_prompt=system_prompt,
        stream=False,
        options={
            "num_ctx": num_ctx,
            "temperature": 0.1,
            "max_tokens": max_tokens,
            # The schema grammar keeps a reasoning model from thinking its
            # way past the timeout; it also drops the case-narrative preamble.
            "_response_schema": schema.model_json_schema(),
            "_schema_name": schema.__name__,
            "_include_user_context": False,
        },
    )
    ptype = await chat_provider.get_type()
    # A person waits for the review: counted against the host's limit, never queued.
    async with request_slot_async(
        chat_provider.host, role="chat", interactive=True, label="slice"
    ):
        resp = await client.post(
            params["url"],
            json=params["json"],
            headers=with_interactive_priority(
                params["headers"], chat_provider.base_url
            ),
        )
    resp.raise_for_status()
    data = resp.json()

    if ptype == ProviderType.OLLAMA:
        raw = data.get("response", "")
    elif ptype == ProviderType.ANTHROPIC:
        raw = "".join(
            b.get("text", "")
            for b in data.get("content", [])
            if b.get("type") == "text"
        )
    else:
        raw = data.get("choices", [{}])[0].get("message", {}).get("content", "")

    from app.services.intelligence._json import parse_json_response

    return parse_json_response(raw)


async def _ai_cut_judgment(b: _Boundary, model: str, client: httpx.AsyncClient) -> dict:
    try:
        return await _chat_json(
            client,
            model=model,
            system_prompt=SLICING_CUT_SYSTEM,
            prompt=_judgment_prompt(b),
            schema=CutJudgment,
            max_tokens=_AI_MAX_TOKENS,
            num_ctx=4096,
        )
    except Exception as exc:
        logger.debug("AI cut judgment failed: %s", describe_exception(exc))
        return _conservative_ai_failure(describe_exception(exc))


def _conservative_ai_failure(notes: str) -> dict:
    """The single fail-safe shape for a failed AI cut judgment — no cut
    proposed, not even a low one (``failed`` tells it apart from an answer of
    "no"). Used for both a single candidate's failure and, filled per
    candidate, for a whole-batch failure — the two failure modes must not
    disagree on which way to fail."""
    return {"is_new_document": False, "failed": True, "notes": notes}


async def _ai_cut_judgments(candidates: list[_Boundary], model: str) -> dict[int, dict]:
    gate = asyncio.Semaphore(_AI_CONCURRENCY)

    async def judge(b: _Boundary, client: httpx.AsyncClient) -> dict:
        async with gate:
            return await _ai_cut_judgment(b, model, client)

    async with httpx.AsyncClient(timeout=httpx.Timeout(_AI_TIMEOUT_SECONDS)) as client:
        results = await asyncio.gather(
            *(judge(b, client) for b in candidates), return_exceptions=True
        )
    out = {}
    for b, result in zip(candidates, results, strict=False):
        if isinstance(result, BaseException):
            out[b.page] = _conservative_ai_failure(describe_exception(result))
        else:
            out[b.page] = result
    return out


def _cut_confidence(signals: tuple[str, ...]) -> str:
    """How sure the page itself is about starting a document, from the heuristic signals.

    ``high``: a start cue is on the page (new Aktenzeichen, "Seite 1", salutation,
    an Anlage marker, a transmission receipt). ``low``: the page repeats the
    previous page's running header with the same date and shows no start cue — a
    continuation. Everything else is ``medium``, which includes enclosure-to-
    enclosure cuts that carry no signal at all.

    ``date_line_change`` is deliberately not a start cue — a date alone shifts for
    many reasons (a typo'd header, a rollover, OCR) — so it stays ``medium`` and
    reaches the model only as a hint.
    """
    found = set(signals)
    if found & _START_SIGNALS:
        return "high"
    # A repeated header only counts against the cut when the date did not change
    # too: two consecutive court Verfügungen share one letterhead but carry
    # different dates, and those stay "medium".
    if "repeated_header" in found and "date_line_change" not in found:
        return "low"
    return "medium"


def _combine_proposed_cuts(
    candidates: list[_Boundary],
    ai_results: dict[int, dict],
    page_count: int,
    marker_pages: frozenset[int] = frozenset(),
) -> list[dict]:
    """Merge judged boundaries with AI judgments into proposed_cuts.

    A candidate with no `ai_results` entry, an entry without a verdict, or a
    failed judgment gets no cut: an AI outage can never over-cut. When the AI
    answers "not a new document" but the page shows a start cue (see
    ``_START_SIGNALS``), the cut is still proposed as ``low`` so the review page
    shows the disagreement at its gap while it starts uncut.

    ``confidence`` comes from the signals (``_cut_confidence``), not from the
    model's self-report. Each cut also carries a ``kind``: ``letter`` (an
    independent letter) or ``attachment`` (travels with the preceding letter).
    Anything but an explicit ``letter`` from the AI is an attachment, as is
    every page in ``marker_pages`` (an Anlage/Annex marker or a
    transmission-receipt sheet was seen there).
    """
    proposed_cuts = []
    for cand in candidates:
        cut_page = cand.page
        # Validate cut page is in range (hallucination guard for any AI-injected values)
        if not (2 <= cut_page <= page_count):
            continue
        ai = ai_results.get(cut_page, {})
        ai_raw = ai.get("is_new_document", False)
        ai_agrees = (
            ai_raw
            if isinstance(ai_raw, bool)
            else str(ai_raw).strip().lower() in ("true", "1", "yes")
        )
        confidence = _cut_confidence(cand.signals)
        notes = ai.get("notes", "")
        if not ai_agrees:
            if (
                ai.get("failed")
                or "is_new_document" not in ai
                or not _START_SIGNALS.intersection(cand.signals)
            ):
                continue
            confidence = "low"
            notes = f"AI: continuation — {notes}".rstrip(" —")
            notes += f" (signals: {', '.join(cand.signals)})"
        kind = (
            "letter"
            if str(ai.get("kind", "")).strip().lower() == "letter"
            and cut_page not in marker_pages
            else "attachment"
        )
        proposed_cuts.append(
            {"page": cut_page, "confidence": confidence, "kind": kind, "notes": notes}
        )
    return proposed_cuts


# ---------------------------------------------------------------------------
# Outline pass: which parts are letters, which are enclosures
# ---------------------------------------------------------------------------


class _Part(NamedTuple):
    number: int  # 1-based, as the model sees it
    first: int  # 1-based page range, inclusive
    last: int


def _outline_parts(proposed_cuts: list[dict], page_count: int) -> list[_Part]:
    """The parts the review page starts with: every cut that is not low confidence."""
    starts = [1, *sorted(c["page"] for c in proposed_cuts if c["confidence"] != "low")]
    ends = [nxt - 1 for nxt in starts[1:]] + [page_count]
    return [
        _Part(i + 1, a, b) for i, (a, b) in enumerate(zip(starts, ends, strict=True))
    ]


def _outline_prompt(parts: list[_Part], pages: list[dict]) -> str | None:
    """Every part's first and last text, within a budget shared by all parts.

    None when there are too many parts for even the minimum per part to fit.
    """
    # At the floor (_OUTLINE_MIN_PART_CHARS each) the budget is exactly used up;
    # one part more and the prompt would outgrow the context, so skip.
    if len(parts) > _OUTLINE_BUDGET_CHARS // _OUTLINE_MIN_PART_CHARS:
        return None
    per_part = min(
        _OUTLINE_MAX_PART_CHARS,
        max(_OUTLINE_MIN_PART_CHARS, _OUTLINE_BUDGET_CHARS // len(parts)),
    )
    head_chars = per_part * 2 // 3
    tail_chars = per_part - head_chars
    blocks = []
    for part in parts:
        block = (
            f"Part {part.number} (pages {part.first}-{part.last}) starts:\n"
            f"{pages[part.first - 1]['text_head'][:head_chars].strip()}"
        )
        if part.last > part.first:
            block += (
                f"\n...ends:\n{pages[part.last - 1]['text_tail'][-tail_chars:].strip()}"
            )
        first_page = pages[part.first - 1]
        if first_page.get("court_letterhead") and first_page.get("relay_cue"):
            block += f"\nForwards: {first_page['relay_cue'][:_RELAY_CUE_PROMPT_CHARS]}"
        blocks.append(block)
    return "\n\n".join(blocks)


async def _ai_outline(prompt: str, n_parts: int, model: str) -> dict:
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(_OUTLINE_TIMEOUT_SECONDS)
    ) as client:
        return await _chat_json(
            client,
            model=model,
            system_prompt=SLICING_OUTLINE_SYSTEM,
            prompt=prompt,
            schema=SliceOutline,
            max_tokens=_OUTLINE_BASE_TOKENS + _OUTLINE_TOKENS_PER_PART * n_parts,
            num_ctx=_OUTLINE_NUM_CTX,
        )


def _apply_outline(
    proposed_cuts: list[dict],
    parts: list[_Part],
    outline: dict,
    marker_pages: frozenset[int],
) -> list[dict]:
    """Take each part's ``kind`` from the outline where it answered.

    A cut the outline did not answer for (malformed or missing entry, a low
    proposal, which is not a part yet) keeps the per-boundary kind, and a page
    with an Anlage/Annex marker stays an attachment whatever the outline says.
    """
    answers: dict[int, tuple[str, str]] = {}
    entries = outline.get("parts") if isinstance(outline, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("part"), int)
            and entry.get("kind") in ("letter", "forwarded", "attachment")
        ):
            answers[entry["part"]] = (entry["kind"], str(entry.get("notes") or ""))
    part_at = {p.first: p.number for p in parts[1:]}
    result = []
    for cut in proposed_cuts:
        answer = answers.get(part_at.get(cut["page"], 0))
        if answer is None or cut["page"] in marker_pages or answer[0] == cut["kind"]:
            result.append(cut)
            continue
        kind, why = answer
        notes = f"{cut['notes']} · outline: {why}".strip(" ·")
        result.append({**cut, "kind": kind, "notes": notes})
    return result


def _apply_relay_spans(
    proposed_cuts: list[dict], parts: list[_Part], pages: list[dict]
) -> list[dict]:
    """Fold what a court relay forwards under it.

    A part opening with a court letterhead and a forwarding sentence is a relay;
    every part after it travels with it until a court letter to the same
    recipient (salutation) follows: a ``letter`` there becomes ``forwarded``, an
    ``attachment`` stays one. The closing court letter which is a new letter and may be a relay
    itself. Letters the relay carries, addressed to anyone else or filed under
    another Aktenzeichen, stay inside: the court decides where it files what it
    forwards. Deterministic, like the marker-page rule: the outline model cannot
    see the forwarding sentence when it sits past the stored head. Only cuts that
    are parts are touched: a low-confidence proposal starts uncut and keeps its kind.
    """
    part_at = {p.first: p for p in parts[1:]}
    relay: dict | None = None
    flip: dict[int, str] = {}

    def facts(part: _Part) -> dict:
        return pages[part.first - 1]

    first = facts(parts[0]) if parts else {}
    if first.get("court_letterhead") and first.get("relay_cue"):
        relay = first
    for part in parts[1:]:
        page = facts(part)
        if relay is not None:
            closes = page.get("court_letterhead") and (
                relay.get("salutation") is None
                or page.get("salutation") == relay.get("salutation")
            )
            if closes:
                relay = None
            else:
                flip[part.first] = relay["relay_cue"]
        if relay is None and page.get("court_letterhead") and page.get("relay_cue"):
            relay = page
    result = []
    for cut in proposed_cuts:
        cue = flip.get(cut["page"])
        if cue is None or cut["page"] not in part_at or cut["kind"] != "letter":
            result.append(cut)
            continue
        notes = f"{cut['notes']} · relay: {cue[:60]}".strip(" ·")
        result.append({**cut, "kind": "forwarded", "notes": notes})
    return result


# ---------------------------------------------------------------------------
# Main prepare function
# ---------------------------------------------------------------------------


_PROGRESS_EVERY = 5
_VIEWER_DPI = 150


def render_page_png(pdf_path, page: int, dpi: int = _VIEWER_DPI) -> bytes | None:
    """Render one 1-based page of a PDF as PNG bytes (150 DPI by default); None when out of range."""
    import io

    pdf_doc = pdfium.PdfDocument(str(pdf_path))
    try:
        if not 0 < page <= len(pdf_doc):
            return None
        buf = io.BytesIO()
        pdf_doc[page - 1].render(scale=dpi / 72.0).to_pil().save(buf, format="PNG")
        return buf.getvalue()
    finally:
        pdf_doc.close()


def _write_progress(
    db: Session, source: IngestBatch | Document, done: int, total: int, phase: str
):
    """Record prep progress for the review page.

    Merges into the existing ``meta["slicing"]`` so ``dispatched_at`` /
    ``recovered`` (read by the stuck-prep sweep) survive.
    """
    _lock_row(db, source)
    meta = dict(source.meta or {})
    meta["slicing"] = {
        **meta.get("slicing", {}),
        "progress": {"done": done, "total": total, "phase": phase},
    }
    source.meta = meta
    db.commit()


def _propose_cuts(
    db: Session,
    source: IngestBatch | Document,
    page_data: list[dict[str, Any]],
    *,
    run_ids: dict[str, Any],
    batch_id: int | None,
) -> tuple[list[dict], int]:
    """The local model's proposal: judge every boundary, then the whole outline.

    Returns the cuts and how many page breaks the AI gave no answer for."""
    page_count = len(page_data)
    label = run_ids["kind"]
    source_id = source.id
    # Every boundary between page i and i+1 (cut position = i+1) gets judged;
    # the heuristic signals only travel with it as hints.
    candidates = [
        _Boundary(
            page=i + 2,
            prev_tail=page_data[i]["text_tail"],
            curr_head=page_data[i + 1]["text_head"],
            prev_head=page_data[i]["text_head"],
            signals=tuple(
                _boundary_signals(
                    page_data[i]["text_head"],
                    page_data[i]["text_tail"],
                    page_data[i + 1]["text_head"],
                )
            ),
        )
        for i in range(page_count - 1)
    ]
    if page_count > _AI_MAX_PAGES:
        signalled = [c for c in candidates if c.signals]
        logger.info(
            "prepare_slicing: %s %d has %d pages (> %d) — judging only the "
            "%d boundaries with a heuristic signal, skipping %d",
            label,
            source_id,
            page_count,
            _AI_MAX_PAGES,
            len(signalled),
            len(candidates) - len(signalled),
        )
        candidates = signalled
    marker_pages = {
        c.page for c in candidates if _ATTACHMENT_SIGNALS.intersection(c.signals)
    }

    # AI pass
    if candidates:
        _write_progress(db, source, page_count, page_count, "ai")
    chat_provider.reload_from_db(db)
    chat_cfg = get_chat_config(db)
    summary_model = chat_cfg.summary_model
    ai_results: dict[int, dict] = {}
    # Page breaks the AI gave no answer for; the review page says so.
    ai_failed = 0
    gate_label = f"slice:{label}:{source_id}"
    if candidates:
        slice_started = time.perf_counter()
        slice_error: str | None = None
        try:
            # A person is waiting, so do not queue behind pending ingest work.
            with model_gate(
                "qwen",
                host=config_host_key(chat_cfg),
                defer_to_ingest=False,
                label=gate_label,
            ):
                slice_started = time.perf_counter()
                ai_results = run_async(_ai_cut_judgments(candidates, summary_model))
            ai_failed = sum(1 for r in ai_results.values() if r.get("failed"))
        except Exception as exc:
            logger.warning("AI cut judgment batch failed: %s", describe_exception(exc))
            slice_error = describe_exception(exc)
            # No verdicts at all: _combine_proposed_cuts proposes nothing.
            ai_results = {}
            ai_failed = len(candidates)
        # One aggregate entry per slicing run — the candidates fan out to
        # many small parallel judgment calls (see _ai_cut_judgments), and
        # docs don't exist yet at this point, so per-call/per-doc rows
        # aren't meaningful here.
        record_run(
            **run_ids,
            stage="slice",
            batch_id=batch_id,
            model=summary_model,
            provider=chat_cfg.provider,
            duration_ms=int((time.perf_counter() - slice_started) * 1000),
            response_len=len(ai_results),
            status="error" if slice_error else "ok",
            error=slice_error[:200] if slice_error else None,
            external=is_external_endpoint(chat_cfg.base_url),
        )

    # Combine heuristic + AI into proposed_cuts
    proposed_cuts = _combine_proposed_cuts(
        candidates, ai_results, page_count, frozenset(marker_pages)
    )

    # Per-boundary judgments cannot see the cover letter before them, so
    # court-forwarded letters and service sheets come back as "letter".
    # One call over the whole outline decides which parts are enclosures.
    # Low-confidence proposals start uncut, so they are not parts: when
    # every cut is a continuation page there is a single part, no outline
    # call, and the kinds stay as judged.
    parts = _outline_parts(proposed_cuts, page_count)
    outline_prompt = _outline_prompt(parts, page_data) if len(parts) > 1 else None
    if outline_prompt is not None:
        outline_started = time.perf_counter()
        outline_error: str | None = None
        outline: dict = {}
        try:
            with model_gate(
                "qwen",
                host=config_host_key(chat_cfg),
                defer_to_ingest=False,
                label=gate_label,
            ):
                outline_started = time.perf_counter()
                outline = run_async(
                    _ai_outline(outline_prompt, len(parts), summary_model)
                )
        except Exception as exc:
            logger.warning("AI slice outline failed: %s", describe_exception(exc))
            outline_error = describe_exception(exc)
        if not isinstance(outline, dict):
            outline = {}
        record_run(
            **run_ids,
            stage="slice",
            batch_id=batch_id,
            model=summary_model,
            provider=chat_cfg.provider,
            duration_ms=int((time.perf_counter() - outline_started) * 1000),
            response_len=len(outline.get("parts") or []),
            status="error" if outline_error else "ok",
            error=outline_error[:200] if outline_error else None,
            external=is_external_endpoint(chat_cfg.base_url),
        )
        proposed_cuts = _apply_outline(
            proposed_cuts, parts, outline, frozenset(marker_pages)
        )

    if len(parts) > 1:
        proposed_cuts = _apply_relay_spans(proposed_cuts, parts, page_data)

    return proposed_cuts, ai_failed


def _lock_row(db: Session, source: IngestBatch | Document) -> None:
    """Lock the source and re-read it, so a ``meta`` write keeps the keys others
    (an agent's split suggestion) wrote meanwhile. Held until the commit."""
    # FOR UPDATE: KEY SHARE locks exclude neither each other nor a plain UPDATE.
    db.refresh(source, with_for_update=True)


def prepare(batch_id: int) -> None:
    """Render thumbnails, OCR, judge every page boundary with the AI, write proposed_cuts to batch.meta."""
    _prepare(IngestBatch, batch_id)


def prepare_document(doc_id: int) -> None:
    """The same proposal for one existing PDF document, written to ``doc.meta["slicing"]``.

    A PDF that arrived by email is already a document, so there is no batch to
    hold it. Its per-page OCR text is reused where the extractor kept it.
    """
    _prepare(Document, doc_id)


def _prepare(model: type[IngestBatch] | type[Document], source_id: int) -> None:
    from app.config import SessionLocal
    from app.services.ingestion import page_text as page_text_service

    label = "batch" if model is IngestBatch else "document"
    db: Session = SessionLocal()
    try:
        source = cast("IngestBatch | Document | None", db.get(model, source_id))
        if not source:
            logger.warning("prepare_slicing: %s %d not found", label, source_id)
            return
        known_text: dict[int, str] = {}
        if isinstance(source, IngestBatch):
            if source.status != IngestBatchStatus.AWAITING_SLICING:
                logger.info(
                    "prepare_slicing: batch %d not in AWAITING_SLICING, skipping",
                    source_id,
                )
                return
            stored_path = source.raw_source_path
            batch_id: int | None = source.id
            run_ids: dict[str, Any] = {"kind": "batch", "scope_id": str(source.id)}
        else:
            if (source.meta or {}).get("slicing", {}).get("status") != "preparing":
                logger.info(
                    "prepare_slicing: document %d has no pending split, skipping",
                    source_id,
                )
                return
            stored_path = source.file_path
            batch_id = source.ingest_batch_id
            known_text = page_text_service.page_texts(source)
            run_ids = {
                "kind": "document",
                "scope_id": str(source.id),
                "doc_id": source.id,
            }

        if not stored_path:
            # Raise (not return) so the handler below records slicing as failed
            # instead of leaving it "preparing" forever.
            raise ValueError(f"{label} {source_id} has no source PDF path")
        pdf_path = resolve_storage_path(stored_path)
        if not pdf_path.exists():
            raise FileNotFoundError(f"PDF not found at {pdf_path}")

        # A batch owns its folder; a document shares it with the email's other files.
        thumbs_dir = pdf_path.parent / (
            "thumbs" if isinstance(source, IngestBatch) else f"{pdf_path.stem}_thumbs"
        )
        thumbs_dir.mkdir(exist_ok=True)

        pdf_doc = pdfium.PdfDocument(str(pdf_path))
        page_count = len(pdf_doc)

        page_data: list[dict[str, Any]] = []

        try:
            for i in range(page_count):
                page = pdf_doc[i]
                bitmap = page.render(scale=_THUMBNAIL_DPI / 72.0)
                img = bitmap.to_pil()

                # OCR the full render: at thumbnail size the text is garbled
                # ("Sete 2", "freundichen") and the boundary regexes miss. A
                # document already read page by page keeps that reading.
                text = known_text.get(i + 1)
                if text is None:
                    text = _ocr_page_text(img)

                # Resize long edge to _THUMBNAIL_LONG_EDGE
                w, h = img.size
                long = max(w, h)
                if long > _THUMBNAIL_LONG_EDGE:
                    scale = _THUMBNAIL_LONG_EDGE / long
                    img = img.resize(
                        (int(w * scale), int(h * scale)), Image.Resampling.LANCZOS
                    )

                thumb_path = thumbs_dir / f"page_{i + 1}.png"
                img.save(str(thumb_path))

                page_data.append(
                    {
                        "text_head": text[:_TEXT_HEAD_CHARS],
                        "text_tail": text[-_TEXT_TAIL_CHARS:],
                        "blank": len(text.strip()) < _BLANK_PAGE_CHARS,
                        "court_letterhead": _page_court_letterhead(text),
                        "relay_cue": _page_relay_cue(text),
                        "salutation": _page_salutation(text),
                        "thumbnail_path": str(thumb_path),
                    }
                )
                if (i + 1) % _PROGRESS_EVERY == 0 or i + 1 == page_count:
                    _write_progress(db, source, i + 1, page_count, "ocr")
        finally:
            pdf_doc.close()

        suggestion = (
            (source.meta or {}).get(SPLIT_SUGGESTION_KEY)
            if isinstance(source, Document)
            else None
        )
        if suggestion and suggestion.get("page_count") != page_count:
            suggestion = None
        if suggestion:
            proposed_cuts, ai_failed = suggested_cuts(suggestion), 0
        else:
            proposed_cuts, ai_failed = _propose_cuts(
                db, source, page_data, run_ids=run_ids, batch_id=batch_id
            )

        _lock_row(db, source)
        meta = dict(source.meta or {})
        meta["slicing"] = {
            "status": "ready",
            "page_count": page_count,
            "pages": page_data,
            "proposed_cuts": proposed_cuts,
            "ai_failed": ai_failed,
            "suggested_by_agent": bool(suggestion),
        }
        source.meta = meta
        db.commit()
        logger.info(
            "prepare_slicing: %s %d ready — %d proposed cuts",
            label,
            source_id,
            len(proposed_cuts),
        )

    except Exception as exc:
        logger.error(
            "prepare_slicing %s %d failed: %s",
            label,
            source_id,
            describe_exception(exc),
            exc_info=True,
        )
        try:
            failed = cast(
                "IngestBatch | Document | None",
                db.get(model, source_id, populate_existing=True, with_for_update=True),
            )
            if failed:
                meta = dict(failed.meta or {})
                meta["slicing"] = {"status": "failed", "error": describe_exception(exc)}
                failed.meta = meta
                db.commit()
        except Exception:
            db.rollback()
        raise
    finally:
        db.close()
