"""Phase 1 of docs/plans/model-selection.md: one resolver for every agent.

The OpenRouter picks must equal today's (the literal table below), the other
providers are hand-set lists, and a flash-class reviewer override is refused.
"""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts"))

from fleet_lib import model_select as ms  # noqa: E402
from fleet_lib import models  # noqa: E402

CATALOG = REPO / "config" / "model-catalog.json"

PINNED = {
    "baseline": "openrouter:qwen/base-30b",
    "free_tier_policy": {"class": "flash"},
    "effort": {
        "enabled": True,
        "levels": ["low", "low", "medium", "high"],
        "models": {"deep/v4-flash": ["none", "low", "medium", "high"]},
    },
    "tiers": {
        "simple": {"general": ["openrouter:oai/oss-20b"],
                   "vision": ["openrouter:mist/ministral-3b"]},
        "medium": {"general": ["openrouter:deep/v4-flash", "openrouter:qwen/base-30b"],
                   "research": ["openrouter:deep/v4-flash-0731"]},
        "hard": {"general": ["openrouter:oai/luna", "openrouter:ant/haiku"],
                 "coding": ["openrouter:oai/luna", "openrouter:deep/v41-flash"]},
    },
}

# (tier, specialty, model, effort)
PARITY = [
    ("small", "general", "oai/oss-20b", "low"),
    ("small", "vision", "mist/ministral-3b", "low"),
    ("small", "coding", "oai/oss-20b", "low"),        # no coding pool: general
    ("medium", "general", "deep/v4-flash", "low"),
    ("medium", "research", "deep/v4-flash-0731", "low"),
    ("high", "general", "oai/luna", "medium"),
    ("high", "coding", "oai/luna", "medium"),
    ("escalate", "coding", "oai/luna", "high"),       # escalate copies hard
]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A hermetic host: pinned router list, repo catalog, no machine choice."""
    router = tmp_path / "router-models.json"
    router.write_text(json.dumps(PINNED))
    machine = tmp_path / "models.json"
    monkeypatch.setattr(models, "_FLEET_ROUTER_MODELS", str(router))
    monkeypatch.setattr(models, "load_models_env", lambda: {})
    for name in ("SESSION_MODEL", "SESSION_PROVIDER", "ADVERSARIAL_REVIEWER_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ms, "ROUTER_MODELS_PATH", router)
    monkeypatch.setattr(ms, "MACHINE_PATH", machine)
    monkeypatch.setattr(ms, "CATALOG_PATH", CATALOG)
    models._clear_reviewer_route_cache()
    yield {"router": router, "machine": machine, "tmp": tmp_path}
    models._clear_reviewer_route_cache()


@pytest.mark.parametrize("tier,specialty,model,effort", PARITY)
def test_openrouter_picks_match_today(env, tier, specialty, model, effort):
    pick = ms.resolve("hermes", tier=tier, specialty=specialty)
    assert (pick["provider"], pick["model"], pick["effort"]) == ("openrouter", model, effort)


def test_per_model_effort_and_disabled_effort(env):
    env["router"].write_text(json.dumps(
        {**PINNED, "tiers": {"simple": {"general": ["openrouter:deep/v4-flash"]}}}))
    assert ms.resolve("hermes", tier="small")["effort"] == "none"
    env["router"].write_text(json.dumps({**PINNED, "effort": {"enabled": False}}))
    assert ms.resolve("hermes", tier="small")["effort"] == ""


def test_candidates_are_the_whole_pool_in_order(env):
    assert ms.resolve("hermes", tier="medium")["candidates"] == [
        "deep/v4-flash", "qwen/base-30b"]


def test_no_tier_is_todays_session_pick(env, monkeypatch):
    pick = ms.resolve("codex")
    assert pick["model"] == models.resolve_session_target()["model"] == "qwen/base-30b"
    monkeypatch.setenv("SESSION_MODEL", "other/model-x")
    assert ms.resolve("codex")["model"] == "other/model-x"


def test_session_label_names_the_provider(env, monkeypatch):
    monkeypatch.setenv("SESSION_MODEL", "nous:org/model-y")
    pick = ms.resolve("codex")
    assert (pick["provider"], pick["model"]) == ("nous", "org/model-y")


def test_claude_code_defaults_to_the_jev_lanes(env):
    got = [(p["model"], p["effort"]) for p in
           (ms.resolve("claude-code", tier=t)
            for t in ("small", "medium", "high", "escalate"))]
    assert got == [("haiku", "low"), ("sonnet", "medium"),
                   ("opus", "medium"), ("opus", "high")]
    assert ms.resolve("claude-code")["model"] == "sonnet"  # no tier: medium


def test_provider_order_machine_then_fleet_agent_then_default(env):
    assert ms.provider_for("claude-code") == ("anthropic", "fleet agent")
    assert ms.provider_for("some-new-agent") == ("openrouter", "fleet default")
    env["machine"].write_text(json.dumps({"agents": {"claude-code": "openrouter"}}))
    assert ms.provider_for("claude-code") == ("openrouter", "this machine")
    assert ms.resolve("claude-code", tier="small")["model"] == "oai/oss-20b"


def test_reviewer_provider_does_not_follow_the_agent(env, monkeypatch):
    env["machine"].write_text(json.dumps({"agents": {"claude-code": "anthropic"}}))
    monkeypatch.setenv("ADVERSARIAL_REVIEWER_MODEL", "org/judge-pro")
    pick = ms.resolve("claude-code", role="reviewer")
    assert (pick["provider"], pick["model"]) == ("openrouter", "org/judge-pro")


@pytest.mark.parametrize("kwargs,machine,reason", [
    ({"tier": "huge"}, None, "unknown tier"),
    ({"role": "poet"}, None, "unknown role"),
    ({"tier": "small"}, {"agents": {"codex": "nope"}}, "unknown provider"),
    ({"tier": "small"}, {"agents": {"codex": "openai"}}, "no models"),
    ({"role": "reviewer"}, {"roles": {"reviewer": "anthropic"}}, "reviewer"),
    ({"tier": "small"}, "{not json", "models.json"),
    ({"tier": "small"}, {"agents": ["codex"]}, "models.json"),
])
def test_refusals_say_why(env, kwargs, machine, reason):
    if machine is not None:
        env["machine"].write_text(
            machine if isinstance(machine, str) else json.dumps(machine))
    with pytest.raises(ms.ModelSelectionError, match=reason):
        ms.resolve("codex", **kwargs)


def test_unpatched_paths_are_paths():
    for path in (ms.CATALOG_PATH, ms.ROUTER_MODELS_PATH, ms.MACHINE_PATH):
        assert isinstance(path, Path), path


def test_missing_catalog_is_refused(env, monkeypatch):
    monkeypatch.setattr(ms, "CATALOG_PATH", env["tmp"] / "absent.json")
    with pytest.raises(ms.ModelSelectionError, match="absent.json"):
        ms.resolve("codex", tier="small")


def test_repo_catalog_resolves_every_tier_and_names_real_agents(env, monkeypatch):
    monkeypatch.setattr(ms, "ROUTER_MODELS_PATH", REPO / "config" / "router-models.json")
    live = json.loads((REPO / "config" / "router-models.json").read_text())["tiers"]
    for specialty in ("general", "coding", "vision", "writing", "research"):
        for tier, source in (("small", "simple"), ("medium", "medium"),
                             ("high", "hard"), ("escalate", "hard")):
            want = models._strip_routing_label(live[source][specialty][0])[0]
            assert ms.resolve("hermes", tier=tier, specialty=specialty)["model"] == want
    registry = (REPO / "ops" / "install" / "harnesses" / "registry.yaml").read_text()
    known = set(re.findall(r"^  - name: (\S+)", registry, re.M))
    assert set(json.loads(CATALOG.read_text())["agents"]) <= known


# ── reviewer: the flash ban covers overrides ─────────────────────────────────

def test_flash_reviewer_override_is_ignored_with_a_warning(env, monkeypatch, capsys):
    monkeypatch.setattr(models, "get_reviewer_default", lambda: "org/judge-default")
    monkeypatch.setenv("ADVERSARIAL_REVIEWER_MODEL", "openrouter:deep/V4-Flash")
    assert models.get_reviewer_model() == "org/judge-default"
    err = capsys.readouterr().err
    assert "ADVERSARIAL_REVIEWER_MODEL" in err and "flash" in err
    monkeypatch.setenv("ADVERSARIAL_REVIEWER_MODEL", "org/judge-pro")
    assert models.get_reviewer_model() == "org/judge-pro"


def test_flash_light_override_is_ignored(env, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "loop_gov_light_ban", REPO / "mcp-servers" / "loop-gov-mcp.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setattr(server, "get_reviewer_default", lambda: "org/judge-default")
    monkeypatch.setenv("ADVERSARIAL_REVIEW_LIGHT_MODEL", "deep/v4-flash")
    assert server._light_reviewer_model() == "org/judge-default"
    monkeypatch.setenv("ADVERSARIAL_REVIEW_LIGHT_MODEL", "org/light-pro")
    assert server._light_reviewer_model() == "org/light-pro"


# ── deployment ───────────────────────────────────────────────────────────────

def test_fleet_update_deploys_both_files():
    text = (REPO / "ops" / "scripts" / "fleet-update.sh").read_text()
    for source in ("ops/scripts/fleet_lib/model_select.py", "config/model-catalog.json"):
        assert re.search(rf'^register "{re.escape(source)}"', text, re.M), source


def test_deployed_layout_finds_its_catalog(tmp_path):
    scripts = tmp_path / "deploy" / "scripts"
    shutil.copytree(REPO / "ops" / "scripts" / "fleet_lib", scripts / "fleet_lib",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "deploy" / "config").mkdir()
    shutil.copy(CATALOG, tmp_path / "deploy" / "config" / "model-catalog.json")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "from fleet_lib import model_select as m; print(m.CATALOG_PATH)")
    out = subprocess.run([sys.executable, "-c", code, str(scripts)],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == str((tmp_path / "deploy" / "config" / "model-catalog.json").resolve())


def test_a_labelled_tier_entry_names_its_own_provider(env):
    env["router"].write_text(json.dumps(
        {**PINNED, "tiers": {"simple": {"general": ["nous:org/model-z"]}}}))
    pick = ms.resolve("hermes", tier="small")
    assert (pick["provider"], pick["model"]) == ("nous", "org/model-z")
