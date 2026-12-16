"""harness.py `allowed <h>` (plan H4) and its bash caller fleet_harness_allowed."""
from __future__ import annotations

import subprocess
import sys

import yaml

from fleet_fixture import REPO

HARNESS = REPO / "ops" / "scripts" / "fleet" / "harness.py"
REGISTRY = REPO / "ops" / "install" / "harnesses" / "registry.yaml"


def allowed(env, name):
    return env.run([sys.executable, HARNESS, "allowed", name])


def test_hermes_presence_is_the_three_fleet_has_hermes_signals():
    reg = yaml.safe_load(REGISTRY.read_text())
    hermes = next(h for h in reg["harnesses"] if h["name"] == "hermes")
    assert hermes["presence"] == ["cmd:hermes", "$FLEET_DEPLOY_HOME/hermes-agent/venv/bin/hermes",
                                  "~/.hermes/config.yaml"]


def test_absent_present_and_opted_out(fleet_env):
    r = allowed(fleet_env, "hermes")
    assert r.returncode == 1 and "absent" in r.stdout
    venv = fleet_env.deploy / "hermes-agent" / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "hermes").write_text("#!/bin/sh\n")
    (venv / "hermes").chmod(0o755)          # a binary probe counts only when executable
    r = allowed(fleet_env, "hermes")
    assert r.returncode == 0, r.stdout + r.stderr
    marker = fleet_env.deploy / "state" / "harness-optout" / "hermes"
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    r = allowed(fleet_env, "hermes")
    assert r.returncode == 1 and "opted out" in r.stdout


def test_cmd_string_presence_counts(fleet_env):
    assert allowed(fleet_env, "codex").returncode == 1
    fleet_env.stub("codex")
    assert allowed(fleet_env, "codex").returncode == 0


def test_unknown_harness_is_exit_2(fleet_env):
    assert allowed(fleet_env, "no-such-harness").returncode == 2


def test_fleet_py_can_import_it():
    sys.path.insert(0, str(HARNESS.parent))
    try:
        import harness  # noqa: F401
        assert callable(harness.harness_allowed) and callable(harness.optout_marker)
    finally:
        sys.path.remove(str(HARNESS.parent))


def test_bash_caller_uses_harness_py(fleet_env):
    r = fleet_env.bash(f'. "{REPO}/ops/scripts/install/paths.inc.sh"; '
                       "fleet_harness_allowed claude-code && echo yes || echo no")
    assert r.stdout.strip() == "no", r.stderr
    fleet_env.stub("claude")
    r = fleet_env.bash(f'. "{REPO}/ops/scripts/install/paths.inc.sh"; '
                       "fleet_harness_allowed claude-code && echo yes || echo no")
    assert r.stdout.strip() == "yes", r.stderr
    marker = fleet_env.deploy / "state" / "harness-optout" / "claude-code"
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    r = fleet_env.bash(f'. "{REPO}/ops/scripts/install/paths.inc.sh"; '
                       "fleet_harness_allowed claude-code && echo yes || echo no")
    assert r.stdout.strip() == "no"


def test_generated_docs_are_current():
    r = subprocess.run([sys.executable, REPO / "ops/install/harnesses/generate-harnesses.py",
                        "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


# ── "cannot evaluate" is never "not allowed" (impl review c11920 ADV-1/ADV-4) ──

def _tree(env, harness_body=None):
    """paths.inc.sh in <t>/install/ with <t>/fleet/harness.py beside it; no resolver lib."""
    import shutil
    t = env.tmp / "t"
    (t / "install").mkdir(parents=True)
    (t / "fleet").mkdir()
    shutil.copy2(REPO / "ops/scripts/install/paths.inc.sh", t / "install" / "paths.inc.sh")
    if harness_body is None:
        shutil.copy2(HARNESS, t / "fleet" / "harness.py")
    else:
        (t / "fleet" / "harness.py").write_text(harness_body)
    return t


def _ask(env, t, name="claude-code", **kw):
    return env.bash(f'. "{t}/install/paths.inc.sh"; '
                    f"fleet_harness_allowed {name} && echo yes || echo no", **kw)


STALE = ("import argparse\n"
         "ap = argparse.ArgumentParser()\n"
         "ap.add_argument('cmd', choices=['list', 'show'])\n"
         "ap.add_argument('name', nargs='?')\n"
         "ap.parse_args()\n")


def test_stale_harness_py_without_allowed_is_cannot_evaluate(fleet_env):
    t = _tree(fleet_env, STALE)
    r = _ask(fleet_env, t)
    assert r.stdout.strip() == "yes", "no opt-out marker → the fallback allows"
    assert "cannot evaluate harness_allowed(claude-code)" in r.stderr
    assert "exited 2 without a verdict" in r.stderr
    marker = fleet_env.deploy / "state" / "harness-optout" / "claude-code"
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    assert _ask(fleet_env, t).stdout.strip() == "no"


def test_yaml_less_interpreter_is_never_used(fleet_env):
    t = _tree(fleet_env)
    noyaml = fleet_env.tmp / "noyaml"
    noyaml.mkdir()
    (noyaml / "yaml.py").write_text("raise ImportError('no yaml here')\n")
    (fleet_env.sysbin / "python3").write_text(
        f'#!/bin/sh\nPYTHONPATH="{noyaml}" exec "{sys.executable}" "$@"\n')
    r = _ask(fleet_env, t)
    assert "(no python3 that imports yaml)" in r.stderr
    assert r.stdout.strip() == "yes"


def test_missing_harness_py_names_the_reason_not_an_rc(fleet_env):
    t = _tree(fleet_env)
    (t / "fleet" / "harness.py").unlink()
    r = _ask(fleet_env, t)
    assert "(harness.py not found)" in r.stderr and "rc=" not in r.stderr


def test_unknown_harness_is_a_verdict_not_a_fallback(fleet_env):
    r = fleet_env.bash(f'. "{REPO}/ops/scripts/install/paths.inc.sh"; '
                       "fleet_harness_allowed no-such-harness && echo yes || echo no")
    assert r.stdout.strip() == "no" and "cannot evaluate" not in r.stderr


def test_hermes_presence_parity_with_fleet_has_hermes(fleet_env):
    """A non-executable venv hermes is absent to BOTH probes."""
    venv = fleet_env.deploy / "hermes-agent" / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "hermes").write_text("#!/bin/sh\n")
    (venv / "hermes").chmod(0o644)
    assert allowed(fleet_env, "hermes").returncode == 1
    r = fleet_env.bash(f'. "{REPO}/ops/scripts/install/paths.inc.sh"; '
                       "fleet_has_hermes && echo yes || echo no")
    assert r.stdout.strip() == "no"
    (venv / "hermes").chmod(0o755)
    assert allowed(fleet_env, "hermes").returncode == 0
    r = fleet_env.bash(f'. "{REPO}/ops/scripts/install/paths.inc.sh"; '
                       "fleet_has_hermes && echo yes || echo no")
    assert r.stdout.strip() == "yes"
