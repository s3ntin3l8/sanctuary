"""Shared runs.jsonl index writer for every model-call family.

``runs.jsonl`` (under ``DATA_DIR/ai_debug/``) is a machine-readable index of
every AI model call made anywhere in the app — chat/JSON completions, OCR
extraction, embedding generation, and the slicer's page-boundary judgments.
One JSON line per call/run, so jq filters and log greps work uniformly
regardless of which family made the call.

This module owns the writer only. The chat pipeline
(``app.services.intelligence._ai_call``) additionally writes a full-payload
``.md`` debug block per call via ``_write_block`` — that stays chat-only;
non-chat callers get an index row here but no markdown dump.

Living here (not in ``intelligence._ai_call``) because ingestion/embedding
code now needs to call it too, and importing a writer out of the chat
pipeline would point the dependency backwards.
"""

import json
import logging
from datetime import datetime

from app.config import DATA_DIR
from app.core.private_files import append_line_locked
from app.services.intelligence.prompts import PROMPT_VERSION
from app.services.timezone_service import get_user_tz

logger = logging.getLogger(__name__)


def record_run(
    *,
    kind: str,
    scope_id: str,
    stage: str,
    model: str,
    provider: str,
    duration_ms: int,
    status: str,
    doc_id: int | None = None,
    batch_id: int | None = None,
    case_id: str | None = None,
    response_len: int = 0,
    error: str | None = None,
    ttfb_ms: int | None = None,
    thinking_len: int = 0,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    reasoning_tokens: int | None = None,
    watchdog: str | None = None,
    stop_reason: str | None = None,
    started_at: str | None = None,
    external: bool = False,
    cache_read_tokens: int | None = None,
    cache_write_tokens: int | None = None,
    refusal_category: str | None = None,
    batch: bool = False,
) -> None:
    """Append one entry to runs.jsonl.

    Shared by chat, OCR, embed, and slice callers — chat-only fields
    (``ttfb_ms``, ``thinking_len``, token counts, ``watchdog``, ``stop_reason``) default to
    None/0 for non-chat callers so the schema stays uniform.

    ``doc_id``/``batch_id``/``case_id`` carry the same three-ID
    cross-referencing the chat pipeline uses: pass whichever are known so a
    doc's OCR row joins its chat rows under the same filters.

    ``external`` marks a call whose prompt left this machine: every caller
    passes ``is_external_endpoint`` of the base URL it called (False for a
    local engine that makes no request), so the egress is visible in the index.

    ``prompt_tokens`` is the whole prompt; ``cache_read_tokens`` and
    ``cache_write_tokens`` are the part of it served from / written to the
    provider's prompt cache (None when the provider does not report them).
    ``refusal_category`` is set when the model refused (``stop_reason``
    ``refusal``); such a call is logged as ``status="error"``.

    ``batch`` marks an answer that came out of an Anthropic message batch
    (the verifier's automatic checks) instead of an immediate request.

    ``stop_reason``, the cache counts and ``refusal_category`` are file-only:
    they are in ``runs.jsonl`` but not part of ``DebugLogRow`` or the
    Settings -> AI -> Logs page.
    """
    entry = {
        "ts": started_at or datetime.now(get_user_tz()).isoformat(timespec="seconds"),
        "prompt_version": PROMPT_VERSION,
        "kind": kind,
        "scope_id": scope_id,
        "stage": stage,
        "doc_id": doc_id,
        "batch_id": batch_id,
        "case_id": case_id,
        "model": model,
        "provider": provider,
        "duration_ms": duration_ms,
        "ttfb_ms": ttfb_ms,
        "response_len": response_len,
        "thinking_len": thinking_len,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "status": status,
        "error": error,
        "watchdog": watchdog,
        "stop_reason": stop_reason,
        "external": external,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "refusal_category": refusal_category,
        "batch": batch,
    }
    line = json.dumps(entry, ensure_ascii=False) + "\n"

    # Resolved at call time (not module import time) so DATA_DIR overrides —
    # e.g. tests/conftest.py's isolate_data_dir fixture — take effect.
    index_file = DATA_DIR / "ai_debug" / "runs.jsonl"
    try:
        append_line_locked(index_file, line)
    except OSError:
        # Telemetry, often called from a ``finally``: never replace the call's
        # own exception.
        logger.warning("Could not append to the AI run index", exc_info=True)
