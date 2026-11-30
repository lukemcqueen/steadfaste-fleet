#!/usr/bin/env python3
"""The gateway's pi backend resolves its DEFAULT model through the same
plumbing as the Hermes session model (fleet_lib.models), not a hardcoded
gateway.yaml pin.

Measured defect (2026-11-30, cycle gateway-model-fleet-plumbing): the deployed
gateway.yaml pinned model "openrouter/moonshotai/kimi-k2.6", which pi's
models-store does not contain — every dispatch exited 1 with
'Model "moonshotai/kimi-k2.6" not found for provider "openrouter"' and the
human got no reply. The fix: when a backend spec has NO model pin, the default
comes from fleet_lib.models.get_session_model() (SESSION_MODEL env →
~/.steadfaste-fleet/.env → config/router-models.json baseline, label-stripped)
— the identical source Hermes materializes into model.default. An explicit
spec.model pin and the per-chat /model override keep priority.

Run: python3 -m pytest tests/test_gateway_model_fleet_plumbing.py -q
"""
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "ops" / "scripts"))

from fleet_gateway.agents import AgentSpec, CommandBackend  # noqa: E402


def _backend(model: str = "") -> CommandBackend:
    spec = AgentSpec.from_dict({
        "name": "pi",
        "kind": "command",
        "command": ["/usr/bin/pi"],
        "model_args": ["--model", "{model}"],
        "model": model,
    })
    return CommandBackend(spec)


def _inbound(model_override: str = "") -> dict:
    return {"model_override": model_override, "channel_user_id": 1, "body": "hi"}


def test_default_resolves_through_fleet_lib_when_spec_has_no_pin(monkeypatch):
    """No model: in spec → the fleet session model (same source as Hermes)."""
    be = _backend(model="")
    import fleet_lib.models as fm
    monkeypatch.setattr(fm, "get_session_model",
                        lambda: {"model": "qwen/qwen3-coder-30b-a3b-instruct",
                                 "provider": "openrouter", "source": "baseline"})
    assert be._model(_inbound()) == "qwen/qwen3-coder-30b-a3b-instruct"


def test_explicit_spec_pin_wins_over_fleet_default(monkeypatch):
    """A deliberately pinned model in gateway.yaml is the operator's override."""
    be = _backend(model="moonshotai/kimi-k3")
    import fleet_lib.models as fm
    monkeypatch.setattr(fm, "get_session_model",
                        lambda: {"model": "qwen/qwen3-coder-30b-a3b-instruct",
                                 "provider": "openrouter", "source": "baseline"})
    assert be._model(_inbound()) == "moonshotai/kimi-k3"


def test_chat_model_override_wins_over_everything(monkeypatch):
    """The /model command's per-chat override beats both pin and fleet default."""
    be = _backend(model="moonshotai/kimi-k3")
    import fleet_lib.models as fm
    monkeypatch.setattr(fm, "get_session_model",
                        lambda: {"model": "qwen/qwen3-coder-30b-a3b-instruct",
                                 "provider": "openrouter", "source": "baseline"})
    assert be._model(_inbound(model_override="deepseek/deepseek-v4-flash-0731")) == \
        "deepseek/deepseek-v4-flash-0731"


def test_argv_builds_with_fleet_default(monkeypatch):
    """_argv passes the resolved fleet model to the --model flag."""
    be = _backend(model="")
    import fleet_lib.models as fm
    monkeypatch.setattr(fm, "get_session_model",
                        lambda: {"model": "qwen/qwen3-coder-30b-a3b-instruct",
                                 "provider": "openrouter", "source": "baseline"})
    argv = be._argv("hello", session_id="s1", model=be._model(_inbound()))
    assert "--model" in argv
    assert argv[argv.index("--model") + 1] == "qwen/qwen3-coder-30b-a3b-instruct"
    assert argv[-1] == "hello"


def test_fleet_lib_imports_under_system_python39(monkeypatch):
    """The daemon runs under /usr/bin/python3 (3.9 on macOS), and fleet_lib
    uses PEP 604 unions in annotations. Without `from __future__ import
    annotations` the def line raises TypeError at import time and the gateway's
    lazy import silently falls back to '' — the fleet model default died this
    way (2026-11-30, cycle gateway-model-39-fix). The future import must stay;
    this test guards it by asserting the annotation is a lazy string."""
    import fleet_lib.models as fm
    import inspect
    sig = inspect.signature(fm.resolve_session_target)
    ann = sig.parameters["source_env"].annotation
    # Under 3.10+ with the future import this is the string 'dict[str, str] | None';
    # the KEY property is that it is NOT evaluated eagerly (which is what the 3.9
    # def line would do without the future import).
    assert isinstance(ann, str), (
        f"resolve_session_target annotation evaluated eagerly ({ann!r}) — the "
        "from __future__ import annotations in fleet_lib/models.py must stay or "
        "the fleet-gateway daemon (python 3.9) cannot import fleet_lib")


def test_no_model_anywhere_raises_visible_error(monkeypatch):
    """No pin, no override, and fleet_lib cannot resolve → the existing loud
    ValueError (a silent empty --model is the failure we must not ship)."""
    be = _backend(model="")
    import fleet_lib.models as fm
    monkeypatch.setattr(fm, "get_session_model", lambda: {"model": ""})
    with pytest.raises(ValueError, match="no model to pass"):
        be._argv("hello", session_id="s1", model=be._model(_inbound()))
