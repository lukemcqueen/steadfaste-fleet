"""Both consumers of ops/scripts/lib/git-hook-bypass.py refuse the same vectors and fail closed.

Consumers: the Hermes enforcer (plugins/governance-enforcer: _git_hook_bypass_reason) and the
Claude Code PreToolUse hook (ops/install/harnesses/claude-code/no-verify-hook.py). The vector
tables are imported from tests/test_git_hook_bypass.py so the module and its consumers cannot
drift. Cycle 11598 (plan review ADV-11598-10/19/28/30).
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_git_hook_bypass as V  # noqa: E402  (vector tables + fake alias lookup)

HOOK_PATH = REPO / "ops" / "install" / "harnesses" / "claude-code" / "no-verify-hook.py"
ENFORCER_PATH = REPO / "plugins" / "governance-enforcer" / "__init__.py"
DETECTOR_PATH = REPO / "ops" / "scripts" / "lib" / "git-hook-bypass.py"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HOOK = _load("no_verify_hook", HOOK_PATH)
ENFORCER = _load("governance_enforcer_for_consumers", ENFORCER_PATH)


@pytest.fixture
def detector(monkeypatch):
    mod = _load("git_hook_bypass_consumer", DETECTOR_PATH)
    monkeypatch.setattr(mod, "_default_alias_lookup", V.fake_lookup)
    return mod


# ── same vectors through both consumers ──────────────────────────────────────

@pytest.mark.parametrize("cmd", V.BLOCK)
def test_enforcer_blocks(cmd, detector, monkeypatch):
    monkeypatch.setattr(ENFORCER, "_GIT_BYPASS_MOD", detector)
    assert ENFORCER._git_hook_bypass_reason(cmd, "/tmp") is not None, cmd


@pytest.mark.parametrize("cmd", V.ALLOW)
def test_enforcer_allows(cmd, detector, monkeypatch):
    monkeypatch.setattr(ENFORCER, "_GIT_BYPASS_MOD", detector)
    assert ENFORCER._git_hook_bypass_reason(cmd, "/tmp") is None, cmd


def _hook_decision(cmd, detector):
    out = io.StringIO()
    rc = HOOK.handle({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": "/tmp"},
                     out, detector=detector)
    assert rc == 0
    text = out.getvalue().strip()
    return json.loads(text) if text else None


@pytest.mark.parametrize("cmd", V.BLOCK)
def test_claude_hook_denies(cmd, detector):
    d = _hook_decision(cmd, detector)
    assert d and d["hookSpecificOutput"]["permissionDecision"] == "deny", cmd


@pytest.mark.parametrize("cmd", V.ALLOW)
def test_claude_hook_allows(cmd, detector):
    assert _hook_decision(cmd, detector) is None, cmd


def test_claude_hook_ignores_other_tools(detector):
    out = io.StringIO()
    HOOK.handle({"tool_name": "Write", "tool_input": {"content": "git push --no-verify"}},
                out, detector=detector)
    assert out.getvalue() == ""


# ── fail closed ──────────────────────────────────────────────────────────────

FALLBACK_BLOCK = ["git commit -n -m x", "git commit -an -m x", "git push --no-verify",
                  "git push --no-verif", "export GIT_CONFIG_GLOBAL=/x", "GIT_DIR=/x git status",
                  "HOME=/tmp git commit -m x", "env -i git commit -m x", "sudo git push",
                  "git -c core.hooksPath=/dev/null commit -m x", "git commit-tree x",
                  "unset HOME", "git -c alias.ci=x ci"]
FALLBACK_ALLOW = ["git status", "git commit -m x -- a", "ls -la", "git push origin main",
                  "export PATH=/usr/bin:$PATH"]


def test_fallback_patterns_identical():
    assert HOOK.FALLBACK.pattern == ENFORCER._GIT_BYPASS_FALLBACK.pattern
    assert HOOK.FALLBACK.flags == ENFORCER._GIT_BYPASS_FALLBACK.flags


@pytest.mark.parametrize("cmd", FALLBACK_BLOCK)
def test_enforcer_fails_closed_without_detector(cmd, monkeypatch, tmp_path):
    monkeypatch.setattr(ENFORCER, "_GIT_BYPASS_MOD", None)
    monkeypatch.setattr(ENFORCER, "_GIT_BYPASS_DEPLOYED", tmp_path / "absent.py")
    assert ENFORCER._git_hook_bypass_reason(cmd, "/tmp") is not None, cmd


@pytest.mark.parametrize("cmd", FALLBACK_ALLOW)
def test_enforcer_fallback_allows_plain(cmd, monkeypatch, tmp_path):
    monkeypatch.setattr(ENFORCER, "_GIT_BYPASS_MOD", None)
    monkeypatch.setattr(ENFORCER, "_GIT_BYPASS_DEPLOYED", tmp_path / "absent.py")
    assert ENFORCER._git_hook_bypass_reason(cmd, "/tmp") is None, cmd


def test_enforcer_fails_closed_when_detector_raises(monkeypatch):
    class Boom:
        @staticmethod
        def find_bypass(command, cwd=None):
            raise RuntimeError("boom")
    monkeypatch.setattr(ENFORCER, "_GIT_BYPASS_MOD", Boom)
    assert ENFORCER._git_hook_bypass_reason("git push --no-verify", "/tmp") is not None
    assert ENFORCER._git_hook_bypass_reason("git status", "/tmp") is None


def test_enforcer_loads_only_the_deployed_copy():
    assert ENFORCER._GIT_BYPASS_DEPLOYED == (
        Path.home() / ".steadfaste-fleet" / "scripts" / "lib" / "git-hook-bypass.py")
    assert HOOK.DETECTOR == ENFORCER._GIT_BYPASS_DEPLOYED


@pytest.mark.parametrize("cmd", FALLBACK_BLOCK)
def test_claude_hook_fails_closed_without_detector(cmd, tmp_path):
    assert HOOK.judge(cmd, "/tmp", detector_path=tmp_path / "absent.py") is not None, cmd


def test_claude_hook_fails_closed_when_detector_raises():
    class Boom:
        @staticmethod
        def find_bypass(command, cwd=None):
            raise RuntimeError("boom")
    assert HOOK.judge("git push --no-verify", "/tmp", detector=Boom) is not None


# ── process level: exactly what Claude Code runs ─────────────────────────────

def _run_hook(stdin: str, home: Path):
    env = {**os.environ, "HOME": str(home)}
    return subprocess.run([sys.executable, str(HOOK_PATH)], input=stdin, text=True,
                          capture_output=True, env=env, timeout=30)


def _payload(cmd):
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": "/tmp",
                       "hook_event_name": "PreToolUse"})


def test_process_denies_with_deployed_detector(tmp_path):
    lib = tmp_path / ".steadfaste-fleet" / "scripts" / "lib"
    lib.mkdir(parents=True)
    shutil.copy(DETECTOR_PATH, lib / "git-hook-bypass.py")
    p = _run_hook(_payload("git push --no-verif origin main"), tmp_path)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    p = _run_hook(_payload("git status"), tmp_path)
    assert p.returncode == 0 and p.stdout.strip() == "", p.stdout + p.stderr


def test_process_denies_without_detector(tmp_path):
    p = _run_hook(_payload("git push --no-verify"), tmp_path)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_process_malformed_input_blocks_with_exit_2(tmp_path):
    p = _run_hook("{not json", tmp_path)
    assert p.returncode == 2, (p.returncode, p.stdout, p.stderr)
    assert "failed closed" in p.stderr


# ── installer ────────────────────────────────────────────────────────────────

def test_install_is_idempotent_and_keeps_other_hooks(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"hooks": {
        "PostToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": "x"}]}],
        "PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "y"}]}],
    }, "theme": "dark"}))
    for _ in range(2):
        subprocess.run([sys.executable, str(HOOK_PATH), "--install", str(settings),
                        "python3 /deployed/no-verify-hook.py"], check=True, capture_output=True)
    data = json.loads(settings.read_text())
    pre = data["hooks"]["PreToolUse"]
    assert sum("no-verify-hook.py" in h["command"] for e in pre for h in e["hooks"]) == 1
    assert any(e["matcher"] == "Edit" for e in pre)
    assert data["hooks"]["PostToolUse"][0]["matcher"] == "Read"
    assert data["theme"] == "dark"
    assert HOOK.is_installed(data)


def test_installed_shim_blocks_when_hook_is_broken(tmp_path):
    """The installed command is `<python> <hook> || exit 2`; a hook file that cannot even be
    parsed, or a missing interpreter, must still block (exit 2), never exit 1/127 (ADV-62)."""
    broken = tmp_path / "no-verify-hook.py"
    broken.write_text("def oops(:\n")
    for cmd in (f"{sys.executable} {broken} || exit 2",
                f"/nonexistent/python3 {HOOK_PATH} || exit 2"):
        p = subprocess.run(["/bin/sh", "-c", cmd], input=_payload("git status"), text=True,
                           capture_output=True, timeout=30)
        assert p.returncode == 2, (cmd, p.returncode, p.stderr)


def test_installer_uses_the_exit_2_shim():
    text = (REPO / "ops" / "scripts" / "install" / "install-claude-governance.sh").read_text()
    assert 'NV_CMD="$(printf \'%q %q\' "$PY_CMD" "$NO_VERIFY_HOOK") || exit 2"' in text
    # the quoted command a path with a space produces is still valid and still blocks
    q = subprocess.run(["bash", "-c", 'printf "%q %q" "$0" "$1"', sys.executable,
                        "/no such/dir/no-verify-hook.py"], capture_output=True, text=True).stdout
    p = subprocess.run(["/bin/sh", "-c", q + " || exit 2"], input="{}", text=True,
                       capture_output=True, timeout=30)
    assert p.returncode == 2
