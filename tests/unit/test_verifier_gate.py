"""Which model gate the verifier's request takes (``verifier._gate_for``)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services.ai_config import VerifierConfig
from app.services.intelligence import verifier


def _cfg(base_url="http://gpu-box:1234", model="vm"):
    return VerifierConfig(
        id="v", label="v", base_url=base_url, provider="auto", api_key="k", model=model
    )


def _chat(base_url="http://gpu-box:1234", model="chat-model"):
    return SimpleNamespace(base_url=base_url, host_name="", summary_model=model)


def _gate(cfg, chat):
    with patch("app.services.ai_config.get_chat_config", return_value=chat):
        return verifier._gate_for(None, cfg)


@pytest.mark.unit
def test_another_model_on_the_chat_host_takes_the_verifier_family():
    assert _gate(_cfg(), _chat()) == ("verifier", "gpu-box")


@pytest.mark.unit
def test_the_chat_model_itself_runs_next_to_chat_calls():
    assert _gate(_cfg(model="chat-model"), _chat()) == ("qwen", "gpu-box")


@pytest.mark.unit
def test_the_same_model_name_on_another_host_is_not_the_chat_model():
    assert _gate(_cfg("http://other:1234", "chat-model"), _chat()) == (
        "verifier",
        "other",
    )


@pytest.mark.unit
def test_an_external_endpoint_takes_no_gate():
    assert _gate(_cfg("https://api.anthropic.com"), _chat()) is None
