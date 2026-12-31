#!/usr/bin/env python3
"""The Codex adapter of the write gate (codex/write-gate-hook.py) and its installer.

The adapter must hand each payload to the shared gate unchanged in meaning, block when the gate
gives no answer, and hold no policy. The installer must keep the user's hooks and must never call
an untrusted hook active. Everything runs in a temp HOME; no real codex is needed.
"""
from __future__ import annotations

import errno
import importlib.util
import io
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOK_PY = REPO / "ops/install/harnesses/codex/write-gate-hook.py"
CORE_PY = REPO / "ops/scripts/lib/write-gate.py"
INSTALLER = REPO / "ops/scripts/install/install-codex-governance.sh"
_spec = importlib.util.spec_from_file_location("codex_write_gate_hook", HOOK_PY)
HOOK = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(HOOK)

# Recorded from codex-cli 0.179.0 (docs/evidence/write-gate-codex-probe-2026-12-23.txt); only the
# ids and the cwd are shortened.
BASE = {"session_id": "s", "turn_id": "t", "transcript_path": None, "cwd": "/work/repo",
        "hook_event_name": "PreToolUse", "model": "openai/gpt-5.6-luna",
        "permission_mode": "default", "tool_use_id": "exec-1"}
SHELL = {**BASE, "tool_name": "Bash", "tool_input": {"command": "echo hi > live-shell.txt"}}
PATCH = {**BASE, "tool_name": "apply_patch", "tool_target_is_remote": False, "tool_input": {
    "command": "*** Begin Patch\n*** Add File: patched.txt\n+hello\n*** End Patch\n"}}


def _home(tmp_path: Path, core_body: str = "return None") -> Path:
    """A temp HOME with the hook deployed and a stand-in gate that records its event."""
    home = tmp_path / "home"
    fleet = home / ".steadfaste-fleet"
    (fleet / "harnesses/codex").mkdir(parents=True)
    (fleet / "scripts/lib").mkdir(parents=True)
    shutil.copy(HOOK_PY, fleet / "harnesses/codex/write-gate-hook.py")
    (fleet / "scripts/lib/write-gate.py").write_text(
        "import json\nclass ProcessPressure(Exception): pass\n"
        "def decide(event, *, in_process_classification):\n"
        "    assert in_process_classification\n"
        f"    open({str(tmp_path / 'event.json')!r}, 'w').write(json.dumps(event))\n"
        f"    {core_body}\n")
    return home


def _answer(decision: str, message: str = "") -> str:
    return f"return {{'decision': {decision!r}, 'message': {message!r}}}"


def _hook(home: Path, stdin, **env):
    if not isinstance(stdin, str):
        stdin = json.dumps(stdin)
    return subprocess.run(
        [sys.executable, str(home / ".steadfaste-fleet/harnesses/codex/write-gate-hook.py")],
        input=stdin, text=True, capture_output=True, timeout=60,
        env={**os.environ, "HOME": str(home), **env})


# ── payload -> event -> native block ─────────────────────────────────────────

@pytest.mark.parametrize("payload,event", [
    (SHELL, {"harness": "codex", "kind": "shell", "cwd": "/work/repo",
             "command": "echo hi > live-shell.txt"}),
    (PATCH, {"harness": "codex", "kind": "write", "cwd": "/work/repo", "paths": ["patched.txt"]}),
])
def test_recorded_payload_is_translated_and_blocked(tmp_path, payload, event):
    r = _hook(_home(tmp_path, _answer("deny", "because \u2014 no lock")), payload)
    assert json.loads((tmp_path / "event.json").read_text()) == event
    assert (r.returncode, r.stdout, r.stderr) == (2, "", "because \u2014 no lock\n")


@pytest.mark.parametrize("payload", [SHELL, PATCH])
def test_allow_is_silent(tmp_path, payload):
    r = _hook(_home(tmp_path, _answer("allow")), payload)
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def test_every_file_a_patch_touches_is_named():
    patch = ("*** Begin Patch\n*** Update File: a b.md\n*** Move to: /other/moved.md\n@@\n-x\n+y\n"
             "*** End of File\n*** Delete File: b.md\n  *** Add File: c.md\n+*** odd content\n"
             "*** End Patch")
    assert HOOK.patch_paths(patch) == ["a b.md", "/other/moved.md", "b.md", "c.md"]


@pytest.mark.parametrize("tool", ["mcp__loop-governance__begin_change", "update_plan"])
def test_other_tools_never_reach_the_gate(tmp_path, tool):
    r = _hook(_home(tmp_path, "raise SystemExit(1)"), {**BASE, "tool_name": tool, "tool_input": {}})
    assert (r.returncode, r.stdout) == (0, "")
    assert not (tmp_path / "event.json").exists()


# ── every failure blocks ─────────────────────────────────────────────────────

@pytest.mark.parametrize("body", [
    "raise SystemExit(2)", "raise SystemExit(0)", "raise RuntimeError('x')",
    "print('not json'); return {'decision': 'allow'}", "return {}", "return []",
    "return {'decision': 'maybe'}", "return None"])
def test_no_usable_answer_blocks(tmp_path, body):
    r = _hook(_home(tmp_path, body), SHELL)
    assert r.returncode == 2 and r.stdout == "" and "failed closed" in r.stderr


def test_missing_core_blocks(tmp_path):
    home = _home(tmp_path)
    (home / ".steadfaste-fleet/scripts/lib/write-gate.py").unlink()
    r = _hook(home, SHELL)
    assert r.returncode == 2 and "failed closed" in r.stderr


@pytest.mark.parametrize("payload", [
    "", "{not json", "[]", {**BASE}, {**SHELL, "tool_input": {}}, {**SHELL, "tool_input": "ls"},
    {**SHELL, "cwd": "relative"}, {**SHELL, "cwd": None},
    {**PATCH, "tool_input": {"command": "*** Begin Patch\n*** End Patch"}},
    {**PATCH, "tool_input": {"command": "*** Begin Patch\n*** Add File:\n*** End Patch"}},
    {**PATCH, "tool_input": {"command": "*** Add File: a\n*** Copy File: b\n"}}])
def test_unverified_payload_blocks_even_when_the_gate_would_allow(tmp_path, payload):
    r = _hook(_home(tmp_path, _answer("allow")), payload)
    assert r.returncode == 2 and "failed closed" in r.stderr


def test_child_timeouts_fit_within_codex_timeout():
    """The external hook deadline covers the gate's bounded child calls."""
    limits = [float(re.search(rf"^{n} = ([\d.]+)", CORE_PY.read_text(), re.M).group(1))
              for n in ("CLASSIFY_TIMEOUT", "LOCK_TIMEOUT")]
    registered = int(re.search(r'"timeout": (\d+)', INSTALLER.read_text()).group(1))
    assert sum(limits) < registered


# ── the repo's real gate, with a scripted lock answer ────────────────────────

def _real_home(tmp_path):
    home = _home(tmp_path)
    fleet = home / ".steadfaste-fleet"
    shutil.copy(CORE_PY, fleet / "scripts/lib/write-gate.py")
    shutil.copy(REPO / "ops/scripts/loop-gov-classify.py", fleet / "scripts")
    service = fleet / "services/fleet-governance"
    service.mkdir(parents=True)
    shutil.copy(REPO / "ops/services/fleet-governance/write_class.py", service)
    return home


@pytest.mark.parametrize("command,override,expected_launches", [
    ("git status --short", False, []),
    ("python3 ~/.steadfaste-fleet/scripts/adversarial-review.py --cycle-id 7 "
     "--reviewer-id plan-probe --material-file /tmp/probe.md --review", False, []),
    ("touch governed.txt", False, ["loop-gov.py"]),
    ("git status --short", True, ["external-classifier.py"]),
])
def test_process_pressure_allows_default_reads_and_sanctioned_reviews_only(
        tmp_path, monkeypatch, capsys, command, override, expected_launches):
    home = _real_home(tmp_path)
    work = tmp_path / "work"
    (work / ".git").mkdir(parents=True)
    payload = {**SHELL, "cwd": str(work), "tool_input": {"command": command}}
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FLEET_CLASSIFY_CLI", raising=False)
    monkeypatch.delenv("FLEET_GOVERNANCE_CLI", raising=False)
    if override:
        monkeypatch.setenv("FLEET_CLASSIFY_CLI", str(tmp_path / "external-classifier.py"))
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    launches = []

    def refuse_launch(argv, **kwargs):
        launches.append(Path(argv[1]).name)
        raise BlockingIOError(errno.EAGAIN, os.strerror(errno.EAGAIN))

    monkeypatch.setattr(subprocess, "Popen", refuse_launch)
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(home / ".steadfaste-fleet/harnesses/codex/write-gate-hook.py"), run_name="__main__")
    assert result.value.code == (2 if expected_launches else 0)
    output = capsys.readouterr()
    assert output.out == ""
    assert launches == expected_launches
    if expected_launches:
        assert "GOVERNANCE RESOURCE EXHAUSTED" in output.err
        assert "EAGAIN" in output.err
    else:
        assert output.err == ""


@pytest.mark.parametrize("lock_rc,payload,blocked", [
    (1, SHELL, "GOVERNANCE LOCK REQUIRED"), (1, PATCH, "GOVERNANCE LOCK REQUIRED"),
    (0, SHELL, None), (0, PATCH, None), (3, PATCH, "GOVERNANCE UNAVAILABLE"),
    (1, {**SHELL, "tool_input": {"command": "git status --short"}}, None)])
def test_real_core(tmp_path, lock_rc, payload, blocked):
    home = _real_home(tmp_path)
    lock = tmp_path / "lock.py"
    lock.write_text(f"import sys\nprint('{{}}')\nsys.exit({lock_rc})\n")
    work = tmp_path / "work"
    (work / ".git").mkdir(parents=True)
    r = _hook(home, {**payload, "cwd": str(work)}, FLEET_GOVERNANCE_CLI=str(lock),
              FLEET_GOVERNANCE_PYTHON=sys.executable, FLEET_CLASSIFY_CLI="")
    assert r.returncode == (2 if blocked else 0), r.stderr
    assert (blocked or "") in r.stderr


def test_missing_classifier_contract_blocks_even_with_a_lock(tmp_path):
    home = _real_home(tmp_path)
    (home / ".steadfaste-fleet/services/fleet-governance/write_class.py").unlink()
    lock = tmp_path / "lock.py"
    lock.write_text("raise AssertionError('classification must happen first')\n")
    work = tmp_path / "work"
    (work / ".git").mkdir(parents=True)
    result = _hook(home, {**SHELL, "cwd": str(work)}, FLEET_GOVERNANCE_CLI=str(lock), FLEET_CLASSIFY_CLI="")
    assert result.returncode == 2 and result.stdout == ""
    assert "WRITE-CLASSIFICATION UNAVAILABLE" in result.stderr


# ── installer ────────────────────────────────────────────────────────────────

# Answers --version, and hooks/list from hooks.json the way codex 0.179.0 does.
FAKE_CODEX = '''#!{python}
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli " + os.environ.get("FAKE_VERSION", "0.179.0")); sys.exit(0)
assert sys.argv[1:] == ["app-server"], sys.argv
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("id") == 0:
        print(json.dumps({{"id": 0, "result": {{}}}}), flush=True)
    if msg.get("method") == "hooks/list":
        with open(os.environ["CODEX_HOME"] + "/hooks.json") as fh:
            groups = json.load(fh)["hooks"]["PreToolUse"]
        hooks = [dict(command=h["command"], enabled=True, trustStatus=os.environ.get("FAKE_TRUST", "untrusted"))
                 for g in groups for h in g["hooks"]]
        print(json.dumps({{"id": 1, "result": {{"data": [
            {{"cwd": "/", "hooks": hooks, "warnings": [], "errors": []}}]}}}}), flush=True)
'''
USER_GROUP = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": "mine.sh"}]}


@pytest.fixture
def host(tmp_path):
    home = _home(tmp_path, _answer("allow"))
    bindir = home / ".local/bin"
    bindir.mkdir(parents=True)
    (bindir / "codex").write_text(FAKE_CODEX.format(python=sys.executable))
    (bindir / "codex").chmod(0o755)
    codex_home = tmp_path / "codex home"
    codex_home.mkdir()

    def run(*args, **env):
        return subprocess.run(
            ["bash", str(INSTALLER), *args], text=True, capture_output=True, timeout=120,
            env={"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(home), "MCP_CLI_FALLBACK_DIRS": "",
                 "CODEX_HOME": str(codex_home), "FLEET_PYTHON": sys.executable, **env})
    run.hooks = codex_home / "hooks.json"
    run.home = home
    run.codex = bindir / "codex"
    return run


def _backups(host) -> list:
    return list(host.hooks.parent.glob("hooks.json.bak-*"))


def test_install_registers_a_failing_closed_hook_and_is_idempotent(host):
    r = host()
    assert r.returncode == 0, r.stderr
    [group] = json.loads(host.hooks.read_text())["hooks"]["PreToolUse"]
    [handler] = group["hooks"]
    assert group["matcher"] == "^(Bash|apply_patch)$"
    assert handler["onFailure"] == "block" and handler["command"].endswith("write-gate-hook.py || exit 2")
    before = host.hooks.read_bytes()
    assert "already registered" in host().stdout
    assert host.hooks.read_bytes() == before and _backups(host) == []
    # The registered line itself runs, through a shell, as Codex runs it.
    done = subprocess.run(["sh", "-c", handler["command"]], input=json.dumps(SHELL), text=True,
                          env={**os.environ, "HOME": str(host.home)}, timeout=60)
    assert done.returncode == 0


def test_untrusted_is_never_reported_active(host):
    r = host()
    assert "NOT ACTIVE" in r.stdout and "/hooks" in r.stdout
    assert host("--check").returncode == 1
    r = host("--check", FAKE_TRUST="modified")
    assert r.returncode == 1 and "NOT ACTIVE" in r.stdout
    r = host("--check", FAKE_TRUST="trusted")
    assert r.returncode == 0 and " ACTIVE" in r.stdout


def test_users_hooks_survive_install_and_removal(host):
    mine = {"description": "mine", "hooks": {"PreToolUse": [USER_GROUP], "Stop": [{"hooks": []}]}}
    host.hooks.write_text(json.dumps(mine))
    assert host().returncode == 0
    data = json.loads(host.hooks.read_text())
    assert data["hooks"]["PreToolUse"][0] == USER_GROUP and len(data["hooks"]["PreToolUse"]) == 2
    assert json.loads(_backups(host)[0].read_text()) == mine
    assert host("--remove").returncode == 0
    assert json.loads(host.hooks.read_text()) == mine
    assert "nothing to remove" in host("--remove").stdout


def test_a_stale_entry_is_updated_in_place(host):
    stale = {"matcher": "^Bash$", "hooks": [
        {"type": "command", "command": "py /old/harnesses/codex/write-gate-hook.py"}]}
    host.hooks.write_text(json.dumps({"hooks": {"PreToolUse": [stale, USER_GROUP]}}))
    r = host("--check", FAKE_TRUST="trusted")
    assert r.returncode == 1 and "DIFFERS" in r.stdout
    assert host().returncode == 0
    ours, user = json.loads(host.hooks.read_text())["hooks"]["PreToolUse"]
    assert user == USER_GROUP and ours["hooks"][0]["onFailure"] == "block"


def test_removal_of_the_only_hook_needs_no_codex_and_no_deployed_files(host):
    assert host().returncode == 0
    shutil.rmtree(host.home / ".steadfaste-fleet")
    host.codex.unlink()
    assert host("--remove").returncode == 0
    assert not host.hooks.exists()


def test_check_changes_nothing(host):
    r = host("--check")
    assert r.returncode == 1 and "NOT registered" in r.stdout and not host.hooks.exists()


def test_refusals_leave_the_file_alone(host):
    host.hooks.write_text("{broken")
    r = host()
    assert r.returncode == 1 and "left untouched" in r.stderr and host.hooks.read_text() == "{broken"
    host.hooks.unlink()
    r = host(FAKE_VERSION="0.172.0")
    assert r.returncode == 1 and "needs codex" in r.stderr
    (host.home / ".steadfaste-fleet/scripts/lib/write-gate.py").unlink()
    r = host()
    assert r.returncode == 1 and "not deployed" in r.stderr
    assert host("--bogus").returncode == 2
    assert not host.hooks.exists()


def test_absent_codex_is_not_a_fault(host):
    host.codex.unlink()
    r = host()
    assert r.returncode == 0 and "codex not found" in r.stdout and not host.hooks.exists()


# ── drift: a translator, not a second policy ─────────────────────────────────

POLICY_WORDS = ["read_only", "sanctioned", "db_mutation", "check_repo_lock", "other_locks",
                "loop-gov", "begin_change", "FLEET_SESSION_REPO", "locks.json", ".git\"",
                "git status", "GOVERNANCE LOCK REQUIRED"]


def _policy_in(source: str) -> list:
    return [word for word in POLICY_WORDS if word in source]


def test_adapter_holds_no_policy():
    assert _policy_in(HOOK_PY.read_text()) == []


def test_the_drift_guard_can_fail():
    assert _policy_in(CORE_PY.read_text())
