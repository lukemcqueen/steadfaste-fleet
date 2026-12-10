"""Phase 2 of docs/plans/model-selection.md: `fleet model use|reset|status|explain`."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts"))

from fleet_lib import model_cli as cli  # noqa: E402
from fleet_lib import model_select as ms  # noqa: E402
from fleet_lib import models  # noqa: E402

ROUTER = {
    "baseline": "openrouter:qwen/base-30b",
    "free_tier_policy": {"class": "flash"},
    "effort": {"enabled": False},
    "tiers": {t: {"general": [f"openrouter:org/{t}-model"]} for t in ("simple", "medium", "hard")},
}


@pytest.fixture
def host(tmp_path, monkeypatch):
    catalog = tmp_path / "model-catalog.json"
    shutil.copy(REPO / "config" / "model-catalog.json", catalog)
    router = tmp_path / "router-models.json"
    router.write_text(json.dumps(ROUTER))
    machine = tmp_path / "state" / "models.json"
    monkeypatch.setattr(ms, "CATALOG_PATH", catalog)
    monkeypatch.setattr(ms, "ROUTER_MODELS_PATH", router)
    monkeypatch.setattr(ms, "MACHINE_PATH", machine)
    monkeypatch.setattr(cli, "FLEET_CATALOG_PATH", catalog)
    monkeypatch.setattr(models, "_FLEET_ROUTER_MODELS", str(router))
    monkeypatch.setattr(models, "load_models_env", lambda: {})
    monkeypatch.setattr(models, "_run_jev_route", lambda *a: {})
    models._clear_reviewer_route_cache()
    keys = {"OPENROUTER_API_KEY": "sk-or-SECRET"}
    monkeypatch.setattr(cli, "_key_value", lambda name: keys.get(name, ""))
    for name in ("SESSION_MODEL", "SESSION_PROVIDER", "ADVERSARIAL_REVIEWER_MODEL"):
        monkeypatch.delenv(name, raising=False)
    return {"catalog": catalog, "machine": machine, "keys": keys}


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out + out.err


def test_use_for_one_agent_changes_only_this_machine(host, capsys):
    before = host["catalog"].read_text()
    code, text = run(capsys, "use", "openrouter", "--agent", "claude-code")
    assert code == 0, text
    assert json.loads(host["machine"].read_text()) == {"agents": {"claude-code": "openrouter"}}
    assert host["catalog"].read_text() == before
    assert ms.provider_for("claude-code") == ("openrouter", "this machine")
    # No adapter applies the choice yet; the command must not imply otherwise.
    assert "no agent applies it yet" in text.lower()


def test_use_without_agent_moves_every_agent_on_this_machine(host, capsys):
    host["keys"]["ANTHROPIC_API_KEY"] = "sk-ant-SECRET"
    code, text = run(capsys, "use", "anthropic")
    assert code == 0, text
    assert ms.provider_for("codex") == ("anthropic", "this machine")
    assert ms.provider_for("claude-code") == ("anthropic", "this machine")
    assert ms.provider_for("codex", role="reviewer") == ("openrouter", "fleet role")


def test_a_specific_agent_beats_the_machine_default(host, capsys):
    run(capsys, "use", "openrouter", "--agent", "codex")
    host["keys"]["ANTHROPIC_API_KEY"] = "x"
    code, text = run(capsys, "use", "anthropic")
    assert code == 0
    assert ms.provider_for("codex") == ("openrouter", "this machine")
    assert "codex" in text   # said, not silent


def test_fleet_flag_changes_the_repo_catalog_not_the_machine(host, capsys):
    before = host["catalog"].read_text().splitlines()
    code, text = run(capsys, "use", "openrouter", "--agent", "claude-code", "--fleet")
    assert code == 0, text
    assert not host["machine"].exists()
    assert json.loads(host["catalog"].read_text())["agents"]["claude-code"] == "openrouter"
    changed = set(host["catalog"].read_text().splitlines()) ^ set(before)
    assert len(changed) == 2, changed     # a one-line diff, not a reformat
    assert "commit" in text.lower()


@pytest.mark.parametrize("argv,reason", [
    (["use", "nope"], "unknown provider"),
    (["use", "openrouter", "--agent", "clade-code"], "unknown agent"),
    (["use", "anthropic", "--agent", "codex"], "ANTHROPIC_API_KEY"),
    (["use", "anthropic"], "ANTHROPIC_API_KEY"),
    (["use", "openai", "--agent", "codex"], "no models"),
    (["use", "anthropic", "--role", "reviewer"], "reviewer"),
    (["use", "openrouter", "--role", "poet"], "unknown role"),
    (["use", "openrouter", "--agent", "codex", "--role", "reviewer"], "not both"),
])
def test_refusals_change_nothing_and_say_why(host, capsys, argv, reason):
    before = host["catalog"].read_text()
    code, text = run(capsys, *argv)
    assert code != 0 and reason.lower() in text.lower(), text
    assert not host["machine"].exists()
    assert host["catalog"].read_text() == before


def test_the_agents_own_subscription_needs_no_key(host, capsys):
    code, text = run(capsys, "use", "anthropic", "--agent", "claude-code")
    assert code == 0, text


def test_reset_removes_the_machine_choice(host, capsys):
    run(capsys, "use", "openrouter", "--agent", "claude-code")
    code, _ = run(capsys, "reset", "--agent", "claude-code")
    assert code == 0
    assert ms.provider_for("claude-code") == ("anthropic", "fleet agent")


def test_status_shows_each_agent_and_never_a_key(host, capsys):
    code, text = run(capsys, "status")
    assert code == 0, text
    assert re.search(r"claude-code\s+anthropic\s+sonnet\s+fleet agent", text), text
    assert re.search(r"codex\s+openrouter\s+qwen/base-30b\s+fleet default", text), text
    assert re.search(r"reviewer", text)
    assert "SECRET" not in text


def test_explain_shows_the_pick(host, capsys):
    code, text = run(capsys, "explain", "--agent", "codex", "--tier", "high")
    assert code == 0, text
    assert "org/hard-model" in text and "openrouter" in text and "fleet default" in text


def test_fleet_command_runs_it_from_the_repo_and_a_deployed_copy(tmp_path):
    deploy = tmp_path / "deploy"
    scripts = deploy / "scripts"
    shutil.copytree(REPO / "ops" / "scripts" / "fleet_lib", scripts / "fleet_lib",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(REPO / "ops" / "scripts" / "fleet" / "fleet.py", scripts / "fleet.py")
    (deploy / "config").mkdir()
    shutil.copy(REPO / "config" / "model-catalog.json", deploy / "config")
    env = {**os.environ, "HOME": str(tmp_path / "home"), "FLEET_AGENT": "ci"}
    for entry in (REPO / "ops" / "scripts" / "fleet" / "fleet.py", scripts / "fleet.py"):
        done = subprocess.run(
            [sys.executable, str(entry), "model", "explain", "--agent", "claude-code",
             "--tier", "small"], capture_output=True, text=True, env=env, timeout=60)
        assert done.returncode == 0 and "haiku" in done.stdout, done.stdout + done.stderr


def test_fleet_update_deploys_the_command():
    text = (REPO / "ops" / "scripts" / "fleet-update.sh").read_text()
    assert re.search(r'^register "ops/scripts/fleet_lib/model_cli.py"', text, re.M)


def test_fleet_cli_starts_on_the_system_python(tmp_path):
    """macOS ships python 3.9, where `str | None` in a signature needs the future import."""
    source = (REPO / "ops" / "scripts" / "fleet" / "fleet.py").read_text()
    assert re.search(r"^from __future__ import annotations$", source, re.M)
