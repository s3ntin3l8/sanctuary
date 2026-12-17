"""Which requests take a slot of which host, and whether they wait for it."""

import contextlib
from unittest.mock import patch

import httpx
import pytest
from pydantic import BaseModel

from app.services.ingestion import slicer
from app.services.intelligence import _ai_call


class _Answer(BaseModel):
    ok: bool = True


def _recorder(events: list):
    @contextlib.contextmanager
    def slot(host, **kwargs):
        events.append(("slot", host, kwargs))
        yield "key"
        events.append(("slot-released", host))

    @contextlib.asynccontextmanager
    async def slot_async(host, **kwargs):
        events.append(("slot", host, kwargs))
        yield "key"
        events.append(("slot-released", host))

    return slot, slot_async


@pytest.mark.unit
def test_background_ai_call_takes_the_chat_hosts_slot_inside_the_gate(tmp_path):
    events: list = []
    slot, _ = _recorder(events)

    @contextlib.contextmanager
    def gate(*_a, **_k):
        events.append(("gate",))
        yield
        events.append(("gate-released",))

    def handler(request):
        events.append(("http",))
        return httpx.Response(200, text="")

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client

    with (
        patch.object(_ai_call, "request_slot", slot),
        patch.object(_ai_call, "model_gate", gate),
        patch.object(_ai_call.chat_provider, "base_url", "http://GPU-Box:11434"),
        patch.object(_ai_call.chat_provider, "host_name", ""),
        patch.object(
            _ai_call.httpx,
            "Client",
            lambda **kw: real_client(transport=transport, **kw),
        ),
        patch.object(_ai_call, "DATA_DIR", tmp_path),
    ):
        with contextlib.suppress(Exception):  # an empty body is fine here
            _ai_call._stream_response(
                params={"url": "http://x/api", "json": {}, "headers": {}},
                ptype=None,
                debug_label="doc:1:enrich",
                resolved_model="m",
                ingest_batch_id=None,
            )

    kinds = [e[0] for e in events]
    assert kinds.index("gate") < kinds.index("slot") < kinds.index("http")
    slot_event = next(e for e in events if e[0] == "slot")
    assert slot_event[1] == "gpu-box"
    assert not slot_event[2].get("interactive")  # a background call waits


@pytest.mark.unit
@pytest.mark.asyncio
async def test_slicer_call_is_interactive_on_the_chat_host():
    events: list = []
    _, slot_async = _recorder(events)

    def handler(request):
        return httpx.Response(200, json={"response": '{"ok": true}'})

    async def get_params(**_k):
        return {"url": "http://x/api", "json": {}, "headers": {}}

    async def get_type():
        return slicer.ProviderType.OLLAMA

    with (
        patch.object(slicer, "request_slot_async", slot_async),
        patch.object(slicer.chat_provider, "get_generate_params", get_params),
        patch.object(slicer.chat_provider, "get_type", get_type),
        patch.object(slicer.chat_provider, "base_url", "http://localhost:11434"),
        patch.object(slicer.chat_provider, "host_name", ""),
    ):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            out = await slicer._chat_json(
                client,
                model="m",
                system_prompt="s",
                prompt="p",
                schema=_Answer,
                max_tokens=10,
                num_ctx=10,
            )

    assert out == {"ok": True}
    slot_event = next(e for e in events if e[0] == "slot")
    assert slot_event[1] == "localhost"
    assert slot_event[2]["interactive"] is True
