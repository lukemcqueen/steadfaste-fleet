"""The codex/kilo/opencode fleet entrypoints run on macOS AND Linux, from the
deployed copy, under the minimal PATH that cron/launchd/systemd give them.

Hermetic: a tmp HOME, stub CLIs, the test's own python as the fleet venv, the
session model from the env. No real CLI, key or network is touched.
"""
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "ops" / "scripts"
WRAPPERS = ("codex", "kilo", "opencode")
MINIMAL_PATH = "/usr/bin:/bin"


def _deploy(tmp_path):
    """Lay the wrappers out the way fleet-update deploys them."""
    d = tmp_path / "home" / ".steadfaste-fleet" / "scripts"
    d.mkdir(parents=True)
    for w in WRAPPERS:
        shutil.copy2(SCRIPTS / f"{w}-fleet", d / f"{w}-fleet")
    shutil.copytree(SCRIPTS / "fleet_lib", d / "fleet_lib")
    return d


def _stub(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\necho "{path} $*"\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run(script, home, **extra):
    env = {"HOME": str(home), "PATH": MINIMAL_PATH,
           "OPENROUTER_API_KEY": "test-not-a-key",
           "SESSION_MODEL": "openrouter:qwen/qwen3-coder",
           "FLEET_VENV_PYTHON": sys.executable, **extra}
    return subprocess.run(["bash", str(script), "--version"], env=env,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("name,override", [("codex", "CODEX_FLEET_BIN"),
                                           ("kilo", "KILO_FLEET_BIN"),
                                           ("opencode", "OPENCODE_FLEET_BIN")])
def test_deployed_wrapper_runs_under_a_minimal_path(tmp_path, name, override):
    d = _deploy(tmp_path)
    home = tmp_path / "home"
    cli = tmp_path / "bin" / name
    _stub(cli)
    r = _run(d / f"{name}-fleet", home, **{override: str(cli)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert str(cli) in r.stdout and r.stdout.rstrip().endswith("--version")
    if name != "opencode":  # opencode-fleet passes --model only to an opencode v1
        assert "--model qwen/qwen3-coder" in r.stdout


@pytest.mark.parametrize("name", ["codex", "kilo"])
def test_wrapper_finds_a_user_npm_global_install(tmp_path, name):
    """Linux: `npm install -g` with a user prefix lands in ~/.npm-global/bin,
    which a cron/systemd PATH never contains."""
    for earlier in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        if os.access(f"{earlier}/{name}", os.X_OK):
            pytest.skip(f"a host {name} in {earlier} is searched first")
    d = _deploy(tmp_path)
    home = tmp_path / "home"
    _stub(home / ".npm-global" / "bin" / name)
    r = _run(d / f"{name}-fleet", home)
    assert r.returncode == 0, r.stdout + r.stderr
    assert ".npm-global/bin/" + name in r.stdout


@pytest.mark.parametrize("name", ["codex", "kilo"])
def test_wrapper_searches_the_linux_install_locations(name):
    src = (SCRIPTS / f"{name}-fleet").read_text()
    for loc in ("/usr/local/bin/", "/usr/bin/", ".npm-global/bin/", "NVM_BIN",
                "npm prefix -g", ".local/bin/", "/opt/homebrew/bin/"):
        assert loc in src, f"{name}-fleet does not search {loc}"


@pytest.mark.parametrize("name", WRAPPERS)
def test_wrapper_finds_python_outside_a_minimal_path(name):
    src = (SCRIPTS / f"{name}-fleet").read_text()
    assert "/usr/local/bin/python3" in src


def test_every_wrapper_is_deployed_by_fleet_update():
    upd = (SCRIPTS / "fleet-update.sh").read_text()
    for w in WRAPPERS:
        assert (f'register "ops/scripts/{w}-fleet"' in upd), f"{w}-fleet is never deployed"


def test_lean_index_declares_a_valid_hermes_plugin_kind():
    import yaml
    kind = yaml.safe_load((REPO / "plugins/lean-index/plugin.yaml").read_text())["kind"]
    assert kind in {"backend", "exclusive", "model-provider", "platform", "standalone"}
