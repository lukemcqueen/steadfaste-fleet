"""Fleet-wide things do not carry the Hermes name (docs/plans/fleet-naming.md)."""
import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

SHIMS = ("hermes_models", "hermes_paths", "hermes_tz")
OLD_IMPORT = re.compile(r"^\s*(?:from|import)\s+(?:%s)\b" % "|".join(SHIMS), re.M)


def _tracked(*patterns):
    out = subprocess.run(["git", "ls-files", "-z", "--", *patterns], cwd=REPO,
                         capture_output=True, text=True, check=True).stdout
    return [REPO / p for p in out.split("\0") if p]


def _production_python():
    return [p for p in _tracked("*.py")
            if p.relative_to(REPO).parts[0] != "tests" and p.is_file()]


def test_no_caller_imports_a_hermes_named_helper():
    shim_files = {REPO / "ops" / "scripts" / f"{name}.py" for name in SHIMS}
    offenders = sorted(
        str(p.relative_to(REPO)) for p in _production_python()
        if p not in shim_files
        and OLD_IMPORT.search(p.read_text(errors="replace"))
        # fleet_lib docstrings show the old import as the thing being replaced
        and p.parent.name != "fleet_lib")
    assert offenders == []


def test_shims_still_work_for_one_release():
    code = ("from hermes_tz import format_timestamp, get_timezone\n"
            "from hermes_paths import ensure_scripts_path\n"
            "from hermes_models import get_model, load_models_env\n")
    subprocess.run(["python3", "-c", code], cwd=REPO / "ops" / "scripts", check=True)


# ── Stage 2: variables ───────────────────────────────────────────
NGINX = REPO / "ops" / "install" / "deploy" / "nginx"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("env,expected", [
    ({"FLEET_SERVICES": "bus"}, "bus"),
    ({"HERMES_SERVICES": "grafana"}, "grafana"),
    ({"FLEET_SERVICES": "bus", "HERMES_SERVICES": "grafana"}, "bus"),
    ({}, None),
])
def test_services_setting_prefers_the_fleet_name(monkeypatch, env, expected):
    mod = _load(NGINX / "hermes-services-apply.py", "services_apply_naming")
    monkeypatch.delenv("FLEET_SERVICES", raising=False)
    monkeypatch.delenv("HERMES_SERVICES", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert mod.services_setting() == expected

    line = next(l for l in (NGINX / "install-nginx-full.sh").read_text().splitlines()
                if l.startswith("SERVICES_SETTING="))
    out = subprocess.run(["bash", "-c", f'set -u\n{line}\nprintf %s "$SERVICES_SETTING"'],
                         env={"PATH": "/usr/bin:/bin", **env},
                         capture_output=True, text=True, check=True).stdout
    assert out == (expected or "")


def test_agent_name_wins_over_the_old_alias(monkeypatch):
    mod = _load(REPO / "ops" / "scripts" / "agent-daily-bible-reading.py", "bible_naming")
    monkeypatch.setenv("AGENT_NAME", "new")
    monkeypatch.setenv("HERMES_AGENT_NAME", "old")
    assert mod.detect_agent_name() == "new"
    monkeypatch.delenv("AGENT_NAME")
    assert mod.detect_agent_name() == "old"


def test_retired_internal_names_are_gone():
    retired = re.compile(
        r"\b_?HERMES_(STATE|TZ_PATH|CRONS_SCRIPT|FLEET_ENV)\b|\b_HERMES_FLEET_REPO\b")
    offenders = sorted(
        str(p.relative_to(REPO))
        for p in _tracked("*.py", "*.sh")
        if p.relative_to(REPO).parts[0] != "tests" and p.is_file()
        and retired.search(p.read_text(errors="replace")))
    assert offenders == []


@pytest.mark.parametrize("script", ["session_mine.py", "lessons.py", "offline_code.py"])
@pytest.mark.parametrize("layout", ["repo", "deployed"])
def test_offline_scripts_find_fleet_lib_on_their_own(tmp_path, script, layout):
    """No PYTHONPATH and an empty HOME: only the script's own location helps."""
    if layout == "repo":
        target = REPO / "ops" / "offline" / script
    else:
        target = tmp_path / "deploy" / "offline" / script
        target.parent.mkdir(parents=True)
        shutil.copy(REPO / "ops" / "offline" / script, target)
        shutil.copytree(REPO / "ops" / "scripts" / "fleet_lib",
                        tmp_path / "deploy" / "scripts" / "fleet_lib")
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run([sys.executable, str(target), "--help"], cwd=home,
                          env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True, timeout=60)
    assert "ModuleNotFoundError" not in proc.stderr, proc.stderr
