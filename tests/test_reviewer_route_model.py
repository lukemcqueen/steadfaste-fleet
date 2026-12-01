#!/usr/bin/env python3
"""The reviewer default must be ROUTED, not pinned (Luke, 2026-11-30).

Operator request, verbatim: "For adversarial, I don't like that it's pinned.
Please use the same process to find the cheapest relevant pro model for reviews."

"Same process" = the daily AI brief cron's delivery routing: `jev route`
classifies the task (tier + specialty), the fleet's config/router-models.json
pool for that (tier, specialty) is the ordered candidate set. The resolver walks
that order, skips members matching `free_tier_policy.class` (currently flash),
and selects the first remaining member; pool ordering is expected to put the
cheapest relevant pro first, but the resolver does not compute prices or sort.
The 2026-10-18 operator directive (FLASH SHOULD NOT BE THE REVIEWER DEFAULT) is
therefore enforced independently of pool order.

This spec proves:
1. route_reviewer_model() selects the first eligible member in the routed pool
   and strips its `openrouter:` routing label.
2. The flash skip is a property of the resolver, not of a particular pool
   ordering: a pool with a flash member FIRST still resolves past it.
3. Every routing failure (jev missing, non-zero exit, bad JSON, missing
   tier/specialty, empty pool) returns "" — the caller falls back to
   REVIEWER_MODEL_DEFAULT, so the gate never silently changes its judge.
4. get_reviewer_model() honours the env override FIRST, then the routed
   default, then the canonical constant (fail-closed).
5. loop-gov's _reviewer_model/_light_reviewer_model resolve through the same
   routed canonical; the light tier ignores the deep env override
   (documented .env.example distinction) but follows the routed default.
6. The routed default is NEVER flash, on every routed tier.

Run: pytest tests/test_reviewer_route_model.py -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MODELS = REPO / "ops" / "scripts" / "fleet_lib" / "models.py"
MCP = REPO / "mcp-servers" / "loop-gov-mcp.py"
ADVERSARIAL_REVIEW = "ADVERSARIAL_REVIEWER_MODEL"
LIGHT = "ADVERSARIAL_REVIEW_LIGHT_MODEL"


def _models_mod() -> object:
    spec = importlib.util.spec_from_file_location("fleet_lib_route_under_test", MODELS)
    assert spec is not None and spec.loader is not None, f"cannot load {MODELS}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_mcp() -> object:
    spec = importlib.util.spec_from_file_location("gov_route_wiring", MCP)
    assert spec is not None and spec.loader is not None, f"cannot load {MCP}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def no_env(monkeypatch):
    """Hermetic: no reviewer env overrides, so the routed/canonical default is what is tested."""
    monkeypatch.delenv(ADVERSARIAL_REVIEW, raising=False)
    monkeypatch.delenv(LIGHT, raising=False)
    yield


def _fake_route_result(payload: dict):
    """A fake `jev route` stdout payload with a plausible shape."""
    return json.dumps(payload)


def _write_router_models(tmp_path, tiers, free_class="flash") -> str:
    """A minimal router-models.json with the pool shape the resolver reads."""
    doc = {"free_tier_policy": {"class": free_class}, "tiers": tiers}
    p = tmp_path / "router-models.json"
    p.write_text(json.dumps(doc))
    return str(p)


# ── 1. the routed pool walk ────────────────────────────────────────────────


def test_route_reviewer_model_walks_the_routed_pool_and_strips_the_label(monkeypatch, tmp_path):
    """hard/coding (the probe's classification for adversarial review) must pick the
    pool head, and the returned id must be BARE (the API consumes provider/model)."""
    mod = _models_mod()
    mod._clear_reviewer_route_cache()  # type: ignore[attr-defined]
    path = _write_router_models(tmp_path, {
        "hard": {"coding": [
            "openrouter:openai/gpt-6-luna",
            "openrouter:deepseek/deepseek-v4.1-flash-1017"]}})
    monkeypatch.setattr(mod, "_run_jev_route",
                        lambda prompt, current: json.loads(_fake_route_result(
                            {"tier": "hard", "specialty": "coding", "confidence": 0.72})))
    assert mod.route_reviewer_model(router_models_path=path) == "openai/gpt-6-luna"


def test_route_reviewer_model_skips_flash_even_when_it_is_first(monkeypatch, tmp_path):
    """The 2026-10-18 ban is a property of the RESOLVER, not of a particular pool
    order. Put the flash member first — the walk must still skip it."""
    mod = _models_mod()
    mod._clear_reviewer_route_cache()  # type: ignore[attr-defined]
    path = _write_router_models(tmp_path, {
        "hard": {"coding": [
            "openrouter:deepseek/deepseek-v4.1-flash-1017",
            "openrouter:openai/gpt-6-luna"]}})
    monkeypatch.setattr(mod, "_run_jev_route",
                        lambda prompt, current: {"tier": "hard", "specialty": "coding"})
    assert mod.route_reviewer_model(router_models_path=path) == "openai/gpt-6-luna"


def test_route_reviewer_model_never_returns_flash_on_any_tier(monkeypatch, tmp_path):
    """Medium pools may contain flash-class models; skip all of them and return the first
    remaining pool member. Pool order is expected to place the cheapest relevant pro first.
    """
    mod = _models_mod()
    mod._clear_reviewer_route_cache()  # type: ignore[attr-defined]
    path = _write_router_models(tmp_path, {
        "medium": {"coding": [
            "openrouter:deepseek/deepseek-v4-flash",
            "openrouter:deepseek/deepseek-v4-flash-0731",
            "openrouter:qwen/qwen3-coder-30b-a3b-instruct"]}})
    monkeypatch.setattr(mod, "_run_jev_route",
                        lambda prompt, current: {"tier": "medium", "specialty": "coding"})
    picked = mod.route_reviewer_model(router_models_path=path)
    assert picked == "qwen/qwen3-coder-30b-a3b-instruct"
    assert "flash" not in picked.lower()


def test_route_reviewer_model_falls_back_to_general_when_specialty_missing(monkeypatch, tmp_path):
    """A routed specialty with no dedicated pool falls back to the tier's general pool."""
    mod = _models_mod()
    mod._clear_reviewer_route_cache()  # type: ignore[attr-defined]
    path = _write_router_models(tmp_path, {
        "hard": {"general": ["openrouter:openai/gpt-6-luna"]}})
    monkeypatch.setattr(mod, "_run_jev_route",
                        lambda prompt, current: {"tier": "hard", "specialty": "vision"})
    assert mod.route_reviewer_model(router_models_path=path) == "openai/gpt-6-luna"


# ── 2. fail-closed: every routing failure returns "" ────────────────────────


def test_run_jev_route_empty_dict_on_missing_binary(monkeypatch):
    """The binary-missing case at its OWN seam: subprocess.run raising FileNotFoundError
    must be swallowed to {} so routing failure can never crash a close."""
    mod = _models_mod()

    def _raise_missing(*a, **k):
        raise FileNotFoundError("jev not found")

    import subprocess as _sp

    monkeypatch.setattr(_sp, "run", _raise_missing)
    assert mod._run_jev_route("p", "c") == {}  # type: ignore[attr-defined]


def test_run_jev_route_empty_dict_on_bad_json(monkeypatch):
    """Non-JSON stdout must be swallowed to {} (a malformed router reply is a routing
    failure, not a crash)."""
    mod = _models_mod()

    class _Proc:
        returncode = 0
        stdout = "not json at all"

    import subprocess as _sp

    monkeypatch.setattr(_sp, "run", lambda *a, **k: _Proc())
    assert mod._run_jev_route("p", "c") == {}  # type: ignore[attr-defined]


def test_route_reviewer_model_empty_when_tier_or_specialty_missing(monkeypatch, tmp_path):
    mod = _models_mod()
    mod._clear_reviewer_route_cache()  # type: ignore[attr-defined]
    monkeypatch.setattr(mod, "_run_jev_route",
                        lambda prompt, current: {"tier": "", "specialty": ""})
    path = _write_router_models(tmp_path, {"hard": {"coding": ["openrouter:openai/gpt-6-luna"]}})
    assert mod.route_reviewer_model(router_models_path=path) == ""


def test_route_reviewer_model_empty_when_pool_missing(monkeypatch, tmp_path):
    """A routed tier with no pool at all -> '' -> constant fallback (never an invented pick)."""
    mod = _models_mod()
    mod._clear_reviewer_route_cache()  # type: ignore[attr-defined]
    monkeypatch.setattr(mod, "_run_jev_route",
                        lambda prompt, current: {"tier": "hard", "specialty": "coding"})
    path = _write_router_models(tmp_path, {"medium": {"coding": ["openrouter:openai/gpt-6-luna"]}})
    assert mod.route_reviewer_model(router_models_path=path) == ""


def test_route_reviewer_model_empty_when_pool_is_all_flash(monkeypatch, tmp_path):
    """A routed pool with no eligible pro member is a routing failure, not a free pass
    to flash — fail closed to the canonical constant."""
    mod = _models_mod()
    mod._clear_reviewer_route_cache()  # type: ignore[attr-defined]
    monkeypatch.setattr(mod, "_run_jev_route",
                        lambda prompt, current: {"tier": "medium", "specialty": "research"})
    path = _write_router_models(tmp_path, {
        "medium": {"research": ["openrouter:deepseek/deepseek-v4-flash"]}})
    assert mod.route_reviewer_model(router_models_path=path) == ""


def test_run_jev_route_returns_empty_dict_on_nonzero_exit(monkeypatch):
    mod = _models_mod()

    class _Proc:
        returncode = 1
        stdout = ""

    import subprocess as _sp

    monkeypatch.setattr(_sp, "run", lambda *a, **k: _Proc())
    assert mod._run_jev_route("p", "c") == {}  # type: ignore[attr-defined]


# ── 3. get_reviewer_model: env FIRST, then routed, then constant ────────────


def test_get_reviewer_model_routed_default_when_no_env(monkeypatch, no_env):
    mod = _models_mod()
    monkeypatch.setattr(mod, "load_models_env", lambda: {})
    monkeypatch.setattr(mod, "route_reviewer_model", lambda: "openai/gpt-6-luna")
    assert mod.get_reviewer_model() == "openai/gpt-6-luna"


def test_get_reviewer_model_env_override_beats_routing(monkeypatch, no_env):
    mod = _models_mod()
    monkeypatch.setenv(ADVERSARIAL_REVIEW, "fake/model-x")
    monkeypatch.setattr(mod, "load_models_env", lambda: {})
    monkeypatch.setattr(mod, "route_reviewer_model", lambda: "openai/gpt-6-luna")
    assert mod.get_reviewer_model() == "fake/model-x"


def test_get_reviewer_model_falls_back_to_constant_when_routing_fails(monkeypatch, no_env):
    mod = _models_mod()
    monkeypatch.setattr(mod, "load_models_env", lambda: {})
    monkeypatch.setattr(mod, "route_reviewer_model", lambda: "")
    assert mod.get_reviewer_model() == mod.REVIEWER_MODEL_DEFAULT


def test_get_reviewer_default_ignores_the_deep_env_override(monkeypatch, no_env):
    """The light tier resolves the CANONICAL default — the routed pool pick or the
    constant — NOT this host's ADVERSARIAL_REVIEWER_MODEL override (documented
    .env.example distinction)."""
    mod = _models_mod()
    monkeypatch.setenv(ADVERSARIAL_REVIEW, "fake/model-x")
    monkeypatch.setattr(mod, "load_models_env", lambda: {})
    monkeypatch.setattr(mod, "route_reviewer_model", lambda: "openai/gpt-6-luna")
    assert mod.get_reviewer_default() == "openai/gpt-6-luna"
    # and when routing cannot answer, the default is the CONSTANT, not the override
    monkeypatch.setattr(mod, "route_reviewer_model", lambda: "")
    assert mod.get_reviewer_default() == mod.REVIEWER_MODEL_DEFAULT


# ── 4. loop-gov wiring: both tiers resolve through the routed canonical ─────


def test_loop_gov_reviewer_model_routes_when_no_env(monkeypatch, no_env):
    """The close-gate's _reviewer_model() must be the ROUTED default, not a pin."""
    mod = _load_mcp()
    import fleet_lib.models as _flm

    monkeypatch.setattr(_flm, "load_models_env", lambda: {})
    monkeypatch.setattr(_flm, "route_reviewer_model", lambda: "openai/gpt-6-luna")
    assert mod._reviewer_model() == "openai/gpt-6-luna"
    # recorded label agrees with what ran
    assert mod._reviewer_label({"always_review": True, "files": 1, "lines": 1}) == "openai/gpt-6-luna"


def test_loop_gov_reviewer_model_env_override_wins(monkeypatch, no_env):
    mod = _load_mcp()
    import fleet_lib.models as _flm

    monkeypatch.setenv(ADVERSARIAL_REVIEW, "fake/model-x")
    monkeypatch.setattr(_flm, "load_models_env", lambda: {})
    monkeypatch.setattr(_flm, "route_reviewer_model", lambda: "openai/gpt-6-luna")
    assert mod._reviewer_model() == "fake/model-x"


def test_loop_gov_falls_back_to_constant_when_routing_fails(monkeypatch, no_env):
    """Fail-closed: routing down -> the CANONICAL constant, never a cheaper default."""
    mod = _load_mcp()
    import fleet_lib.models as _flm

    monkeypatch.setattr(_flm, "load_models_env", lambda: {})
    monkeypatch.setattr(_flm, "route_reviewer_model", lambda: "")
    assert mod._reviewer_model() == mod.REVIEWER_MODEL_DEFAULT
    assert mod._light_reviewer_model() == mod.REVIEWER_MODEL_DEFAULT


def test_light_tier_uses_routed_default_and_ignores_deep_override(monkeypatch, no_env):
    """Light tier = transport/wait choice, not a different judge (2026-10-18). It follows
    the ROUTED canonical — and a host's ADVERSARIAL_REVIEWER_MODEL override must NOT
    leak into the light judge (the documented deliberate distinction)."""
    mod = _load_mcp()
    import fleet_lib.models as _flm

    monkeypatch.setenv(ADVERSARIAL_REVIEW, "deepseek/deepseek-v4-pro")
    monkeypatch.setattr(_flm, "load_models_env", lambda: {})
    monkeypatch.setattr(_flm, "route_reviewer_model", lambda: "openai/gpt-6-luna")
    assert mod._reviewer_model() == "deepseek/deepseek-v4-pro"  # deep env override wins deep
    assert mod._light_reviewer_model() == "openai/gpt-6-luna"  # light follows the routed default
    cx = {"always_review": False, "files": 3, "lines": 60}
    assert mod._tier(cx) == "light"
    assert mod._reviewer_label(cx) == "openai/gpt-6-luna"


def test_light_env_override_still_wins_over_routing(monkeypatch, no_env):
    """An explicit ADVERSARIAL_REVIEW_LIGHT_MODEL remains an auditable operator choice."""
    mod = _load_mcp()
    import fleet_lib.models as _flm

    monkeypatch.setenv(LIGHT, "deepseek/deepseek-v3.2")
    monkeypatch.setattr(_flm, "load_models_env", lambda: {})
    monkeypatch.setattr(_flm, "route_reviewer_model", lambda: "openai/gpt-6-luna")
    assert mod._light_reviewer_model() == "deepseek/deepseek-v3.2"
    assert mod._reviewer_model() == "openai/gpt-6-luna"  # deep tier unaffected


def test_loop_gov_resolves_reviewer_without_hardcoded_literal():
    """The DRY promise holds for the routing change: loop-gov names NO model literal —
    it imports the resolver. (Literal-free is asserted per surface in the DRY spec;
    here we prove the resolver is the imported one.)"""
    mod = _load_mcp()
    src = MCP.read_text()
    assert "openai/gpt-6-luna" not in src, "the routed pick must not become a loop-gov literal"
    assert mod._reviewer_model is not None


# ── 6. routing failures are REPORTED, not silently swallowed (ADV-15324) ────
# _run_jev_route still returns {} (fail-closed, "routing never raises"), but each
# failure mode must say WHY on stderr, so a fallback to the constant is visible.

def _stub_subprocess(monkeypatch, proc=None, exc=None):
    import subprocess as _sp

    def _run(*_a, **_k):
        if exc is not None:
            raise exc
        return proc

    monkeypatch.setattr(_sp, "run", _run)


def test_run_jev_route_warns_when_jev_cannot_be_run(monkeypatch, capsys):
    mod = _models_mod()
    _stub_subprocess(monkeypatch, exc=FileNotFoundError("jev"))
    assert mod._run_jev_route("p", "c") == {}  # type: ignore[attr-defined]
    err = capsys.readouterr().err
    assert "WARNING" in err and "cannot run" in err


def test_run_jev_route_warns_on_nonzero_exit(monkeypatch, capsys):
    mod = _models_mod()

    class _Proc:
        returncode = 2
        stdout = ""
        stderr = "boom"

    _stub_subprocess(monkeypatch, proc=_Proc())
    assert mod._run_jev_route("p", "c") == {}  # type: ignore[attr-defined]
    err = capsys.readouterr().err
    assert "exited 2" in err and "boom" in err


def test_run_jev_route_warns_on_non_json_output(monkeypatch, capsys):
    mod = _models_mod()

    class _Proc:
        returncode = 0
        stdout = "definitely not json"
        stderr = ""

    _stub_subprocess(monkeypatch, proc=_Proc())
    assert mod._run_jev_route("p", "c") == {}  # type: ignore[attr-defined]
    assert "non-JSON" in capsys.readouterr().err


def test_run_jev_route_warns_on_non_object_json(monkeypatch, capsys):
    mod = _models_mod()

    class _Proc:
        returncode = 0
        stdout = "[1, 2, 3]"
        stderr = ""

    _stub_subprocess(monkeypatch, proc=_Proc())
    assert mod._run_jev_route("p", "c") == {}  # type: ignore[attr-defined]
    assert "not an object" in capsys.readouterr().err


def test_run_jev_route_still_reports_a_tolerated_stub_without_stderr(monkeypatch, capsys):
    """A proc double lacking .stderr must not turn the warning into a crash."""
    mod = _models_mod()

    class _Proc:  # no stderr attribute, like a minimal fake
        returncode = 3
        stdout = ""

    _stub_subprocess(monkeypatch, proc=_Proc())
    assert mod._run_jev_route("p", "c") == {}  # type: ignore[attr-defined]
    assert "exited 3" in capsys.readouterr().err


def test_route_warns_when_jev_returns_no_tier(monkeypatch, capsys):
    """A non-empty answer missing tier/specialty is a distinct silent failure."""
    mod = _models_mod()
    mod._clear_reviewer_route_cache()  # type: ignore[attr-defined]
    monkeypatch.setattr(mod, "_run_jev_route", lambda p, c: {"unexpected": "shape"})
    assert mod.route_reviewer_model(router_models_path="/nonexistent") == ""  # type: ignore[attr-defined]
    assert "no tier/specialty" in capsys.readouterr().err


def test_route_warns_when_pool_has_no_non_flash_member(monkeypatch, tmp_path, capsys):
    mod = _models_mod()
    mod._clear_reviewer_route_cache()  # type: ignore[attr-defined]
    monkeypatch.setattr(mod, "_run_jev_route",
                        lambda p, c: {"tier": "medium", "specialty": "research"})
    path = _write_router_models(tmp_path, {
        "medium": {"research": ["openrouter:deepseek/deepseek-v4-flash"]}})
    assert mod.route_reviewer_model(router_models_path=path) == ""  # type: ignore[attr-defined]
    assert "no non-flash member" in capsys.readouterr().err


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
