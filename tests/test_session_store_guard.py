"""Session-store guard: one policy, three consumers, known-bad cases (plan review cycle 15489).

Consumers: ops/scripts/lib/session-store-guard.py (policy), the Claude hook
(ops/install/harnesses/claude-code/session-store-hook.py), the Hermes enforcer
(plugins/governance-enforcer) and the operator CLI (ops/scripts/manage/fleet-session-access.py).
"""
from __future__ import annotations

import importlib.util
import io
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GUARD_PATH = REPO / "ops/scripts/lib/session-store-guard.py"
HOOK = _load("ss_hook", REPO / "ops/install/harnesses/claude-code/session-store-hook.py")
CLI = _load("ss_cli", REPO / "ops/scripts/manage/fleet-session-access.py")
ENFORCER = _load("ss_enforcer", REPO / "plugins/governance-enforcer/__init__.py")

OWN = "-home-me-repoA"
OTHER = "-home-me-repoB"


@pytest.fixture
def g(tmp_path, monkeypatch):
    mod = _load("ss_guard", GUARD_PATH)
    home = tmp_path / "home"
    (home / ".claude/projects" / OWN / "memory").mkdir(parents=True)
    (home / ".claude/projects" / OTHER / "memory").mkdir(parents=True)
    (home / ".claude/projects" / OTHER / "memory/MEMORY.md").write_text("secret")
    (home / ".claude/projects" / OTHER / "s.jsonl").write_text("secret")
    (home / ".codex/sessions").mkdir(parents=True)
    (home / "repoA").mkdir()
    home = home.resolve()
    monkeypatch.setenv("HOME", str(home))
    mod.HOME = home
    mod.STATE = home / ".steadfaste-fleet/state"
    mod.GRANTS = mod.STATE / "session-grants.json"
    mod.ACCESS_LOG = mod.STATE / "session-access.log"
    mod.STORES = {
        "claude": (home / ".claude/projects", "claude", True),
        "codex": (home / ".codex/sessions", "codex", False),
    }
    mod.own = OWN
    mod.home = home
    mod.cwd = str(home / "repoA")
    mod.tp = str(home / ".claude/projects" / OWN / "abc.jsonl")
    return mod


def call(g, tool, inp, harness="claude", cwd=None, tp=None):
    return g.find_cross_access(tool, inp, cwd or g.cwd, harness, g.tp if tp is None else tp)


def other(g, rel="memory/MEMORY.md"):
    return str(g.home / ".claude/projects" / OTHER / rel)


# ── known-bad: cross-project access is refused, in every spelling ────────────

@pytest.mark.parametrize("tool,key", [("Read", "file_path"), ("read_file", "path")])
def test_read_other_project_refused(g, tool, key):
    assert "another project" in call(g, tool, {key: other(g)})


@pytest.mark.parametrize("cmd", [
    "cat {o}", "less {o}", "head -5 {o}", "cd {h}/.claude && cat projects/%s/memory/MEMORY.md" % OTHER,
    "cat {h}/.CLAUDE/projects/%s/s.jsonl" % OTHER,                       # case fold
    "cat {h}/.cl*/proj*/%s/*.jsonl" % OTHER,                             # glob before the root
    "cat {h}/.claude/projects/*/memory/*.md",                            # glob over every project
    "cat {h}/repoA/../.claude/projects/%s/s.jsonl" % OTHER,              # ..
    "echo $UNSET/.claude/projects/%s" % OTHER,                           # unresolvable var
])
def test_shell_spellings_refused(g, cmd):
    assert call(g, "Bash", {"command": cmd.format(o=other(g), h=g.home)}), cmd


@pytest.mark.parametrize("cmd", [
    "cd {h}/repoA; rg secret {h}/.claude/projects",                  # attached ; after cd (ADV-15489-1)
    "echo hi; rg -l token {h}",                                      # attached ; before a scan
    "true|rg x {h}",
    "timeout 10 rg x {h}", "time grep -r x {h}", "nice rg -l x {h}",   # wrappers (ADV-15489-2)
    "nohup rg x {h}", "xargs rg x {h}", "sudo env A=1 rg x {h}",
    "cd d; grep -r x {h}/.claude/projects",
    "ls {h}/.claude/projects && cat \"$D\"/.claude/projects/%s/memory/MEMORY.md" % OTHER,  # ADV-15489-2
    "cat {h}/.claude/projects/%s/x && cat $X/.claude/projects/%s/y" % (OWN, OTHER),
])
def test_mixed_and_attached_separator_shapes_refused(g, cmd):
    assert call(g, "Bash", {"command": cmd.format(h=g.home)}), cmd


def test_symlink_into_store_refused(g, tmp_path):
    link = g.home / "repoA" / "peek"
    link.symlink_to(g.home / ".claude/projects" / OTHER)
    assert call(g, "Read", {"file_path": str(link / "memory/MEMORY.md")})


@pytest.mark.parametrize("cmd", ["tar -cf - {h}/.claude | tar -xOf - --wildcards '*/memory/MEMORY.md'",
                                 "cp -r {h}/.claude /tmp/c", "rsync -a {h}/.claude/ /tmp/c/",
                                 "zip -r /tmp/z.zip {h}/.claude", "scp -r {h}/.claude host:",
                                 "grep -r token {h}", "rg token {h}"])
def test_ancestor_scans_refused(g, cmd):
    assert "narrow the path" in call(g, "Bash", {"command": cmd.format(h=g.home)})


def test_ancestor_scan_tools_refused(g):
    assert "narrow the path" in call(g, "Grep", {"pattern": "x", "path": str(g.home)})
    assert call(g, "Glob", {"pattern": str(g.home / ".claude/projects/*/memory/*")})


def test_writing_into_other_project_refused(g):
    assert "writing into" in call(g, "Write", {"file_path": other(g)})
    assert "writing into" in call(g, "Edit", {"file_path": other(g)})


def test_agent_cannot_write_the_grants_file(g):
    assert "operator-only" in call(g, "Write", {"file_path": str(g.GRANTS)})
    assert call(g, "Bash", {"command": f"echo '[]' > {g.GRANTS}"})
    assert call(g, "Bash", {"command": "python3 fleet-session-access.py grant --target x"})


def test_wholesale_store_of_other_harness_refused(g):
    assert "belongs to the codex harness" in call(g, "Bash",
                                                   {"command": f"cat {g.home}/.codex/sessions/a"})


# ── known-good: legitimate work is never roadblocked ─────────────────────────

def test_own_project_allowed(g):
    own = g.home / ".claude/projects" / OWN
    assert call(g, "Read", {"file_path": str(own / "memory/MEMORY.md")}) is None
    assert call(g, "Write", {"file_path": str(own / "memory/new.md")}) is None
    assert call(g, "Bash", {"command": f"cat {own}/abc.jsonl"}) is None


def test_own_project_from_transcript_path_when_cwd_moved(g):
    """cd into a sibling repo (or a worktree / scratch dir) must not lose the session's own store."""
    own = g.home / ".claude/projects" / OWN / "memory/MEMORY.md"
    assert call(g, "Read", {"file_path": str(own)}, cwd="/private/tmp/scratch") is None


def test_own_project_from_git_common_root(g, tmp_path):
    repo = tmp_path / "wt-main"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "f").write_text("x")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                    "-q", "--allow-empty", "-m", "i"], check=True)
    wt = tmp_path / "wt-linked"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt), "-b", "b"], check=True)
    slug_main = g.slug(str(repo.resolve()))
    mem = g.home / ".claude/projects" / slug_main / "memory"
    mem.mkdir(parents=True)
    assert call(g, "Read", {"file_path": str(mem / "MEMORY.md")}, cwd=str(wt), tp="") is None


def test_ordinary_work_untouched(g):
    for cmd in ["ls", "rg foo src", "git status", f"cat {g.home}/repoA/README.md",
                f"ls {g.home}/.claude/projects", "grep -r x ./src"]:
        assert call(g, "Bash", {"command": cmd}) is None, cmd
    assert call(g, "Read", {"file_path": str(g.home / "repoA/a.py")}) is None
    assert call(g, "WebFetch", {"url": "x"}) is None


def test_own_harness_store_allowed(g):
    assert call(g, "Bash", {"command": f"cat {g.home}/.codex/sessions/a"}, harness="codex") is None


# ── grants: operator approval, bounded and bound ─────────────────────────────

def _grant(g, target, requester, expires):
    g.STATE.mkdir(parents=True, exist_ok=True)
    g.GRANTS.write_text(json.dumps([{"target": target, "requester": requester, "expires": expires}]))


def test_grant_allows_then_expiry_blocks(g):
    now = 1_000_000.0
    _grant(g, OTHER, OWN, now + 60)
    assert g.find_cross_access("Read", {"file_path": other(g)}, g.cwd, "claude", g.tp, now=now) is None
    assert g.find_cross_access("Read", {"file_path": other(g)}, g.cwd, "claude", g.tp,
                               now=now + 120)


def test_grant_is_bound_to_its_requester(g):
    _grant(g, OTHER, "-some-other-project", 9e12)
    assert call(g, "Read", {"file_path": other(g)})


def test_grant_never_authorises_writes(g):
    _grant(g, OTHER, "*", 9e12)
    assert "writing into" in call(g, "Write", {"file_path": other(g)})


def test_refusals_and_grant_use_are_logged(g):
    call(g, "Read", {"file_path": other(g)})
    _grant(g, OTHER, "*", 9e12)
    call(g, "Read", {"file_path": other(g)})
    kinds = [json.loads(line)["decision"] for line in g.ACCESS_LOG.read_text().splitlines()]
    assert kinds == ["refuse", "grant"]


# ── operator CLI ─────────────────────────────────────────────────────────────

def test_cli_refuses_without_tty_or_under_agent(g):
    assert CLI.run(["grant", f"--target={OTHER}", "--requester=*", "--reason", "r"],
                   guard=g, stdin_tty=False, stdout_tty=True, env={}) == 2
    assert CLI.run(["grant", f"--target={OTHER}", "--requester=*", "--reason", "r"],
                   guard=g, stdin_tty=True, stdout_tty=True, env={"CLAUDECODE": "1"}) == 2
    assert not g.GRANTS.exists()


def test_grant_command_in_refusal_parses(g):
    """Slugs start with '-': the printed command must use --opt=value or argparse rejects it."""
    msg = call(g, "Read", {"file_path": other(g)})
    cmd = re.search(r"grant (--target=\S+ --requester=\S+)", msg).group(1).split()
    ns = CLI.argparse.ArgumentParser()
    ns.add_argument("--target"); ns.add_argument("--requester")
    assert ns.parse_args(cmd).target == OTHER.casefold()


def test_cli_grant_revoke_and_caps(g):
    ok = dict(guard=g, stdin_tty=True, stdout_tty=True, env={}, now=1000.0)
    assert CLI.run(["grant", f"--target={OTHER}", f"--requester={OWN}", "--for", "30m",
                    "--reason", "audit"], **ok) == 0
    assert g.granted(OTHER, OWN, 1100.0)
    with pytest.raises(ValueError):
        CLI.parse_duration("25h")
    assert CLI.run(["revoke", f"--target={OTHER}"], **ok) == 0
    assert not g.granted(OTHER, OWN, 1100.0)


# ── adapters: fail closed, same fallback, same policy ────────────────────────

def test_hook_denies_and_allows(g):
    out = io.StringIO()
    payload = {"tool_name": "Read", "tool_input": {"file_path": other(g)}, "cwd": g.cwd,
               "transcript_path": g.tp}
    assert HOOK.handle(payload, out, guard=g) == 0
    assert json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny"
    out = io.StringIO()
    payload["tool_input"] = {"file_path": str(g.home / "repoA/a.py")}
    HOOK.handle(payload, out, guard=g)
    assert out.getvalue() == ""


def test_hook_fails_closed_only_for_store_calls(tmp_path):
    out = io.StringIO()
    missing = tmp_path / "nope.py"
    HOOK.handle({"tool_name": "Bash", "tool_input": {"command": "cat ~/.claude/projects/x/a"}},
                out, guard_path=missing)
    assert "deny" in out.getvalue()
    out = io.StringIO()
    HOOK.handle({"tool_name": "Bash", "tool_input": {"command": "ls"}}, out, guard_path=missing)
    assert out.getvalue() == ""  # a broken policy never freezes ordinary work


def test_hook_crash_exits_2(tmp_path):
    bad = tmp_path / "hook.py"
    bad.write_text(HOOK_SRC := (REPO / "ops/install/harnesses/claude-code/session-store-hook.py")
                   .read_text())
    r = subprocess.run([sys.executable, str(bad)], input="{not json", text=True,
                       capture_output=True)
    assert r.returncode == 2


def test_hook_install_idempotent_and_shimmed(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": "other"}]}]}}))
    for _ in range(2):
        assert HOOK.main(["--install", str(p), "py session-store-hook.py || exit 2"]) == 0
    entries = json.loads(p.read_text())["hooks"]["PreToolUse"]
    assert sum("session-store-hook" in json.dumps(e) or "hook.py" in json.dumps(e) for e in entries) == 1
    assert any("other" in json.dumps(e) for e in entries)  # other hooks kept
    assert entries[-1]["matcher"] == HOOK.MATCHER and entries[-1]["hooks"][0]["timeout"] == 10


def test_consumers_share_one_fallback_pattern():
    assert HOOK.FALLBACK.pattern == ENFORCER._SESSION_STORE_FALLBACK.pattern
    assert HOOK.FALLBACK.flags == ENFORCER._SESSION_STORE_FALLBACK.flags


def test_hermes_enforcer_refuses_before_read_exemption(g, monkeypatch):
    """The check must run before the READ_TOOLS / read-only-terminal early returns."""
    src = (REPO / "plugins/governance-enforcer/__init__.py").read_text()
    guard_at = src.index("_store_reason = _session_store_reason(")
    assert guard_at < src.index("if tool_name in READ_TOOLS:\n                return None")
    assert guard_at < src.index('if _terminal_verdict and _terminal_verdict.get("read_only"):')
    monkeypatch.setattr(ENFORCER, "_SESSION_GUARD_MOD", g)
    assert ENFORCER._session_store_reason("read_file", {"path": other(g)}, g.cwd)
    assert ENFORCER._session_store_reason("terminal", {"command": f"cat {other(g)}"}, g.cwd)
    assert ENFORCER._session_store_reason("read_file", {"path": str(g.home / "repoA/a.py")},
                                          g.cwd) is None


def test_hermes_enforcer_fail_closed_scoped(monkeypatch, tmp_path):
    monkeypatch.setattr(ENFORCER, "_SESSION_GUARD_MOD", None)
    monkeypatch.setattr(ENFORCER, "_SESSION_GUARD_DEPLOYED", tmp_path / "missing.py")
    assert ENFORCER._session_store_reason("terminal",
                                          {"command": "cat ~/.claude/projects/x/a"}, "/")
    assert ENFORCER._session_store_reason("terminal", {"command": "ls"}, "/") is None


def test_deployment_wiring_present():
    upd = (REPO / "ops/scripts/fleet-update.sh").read_text()
    for name in ("lib/session-store-guard.py", "claude-code/session-store-hook.py",
                 "manage/fleet-session-access.py"):
        assert re.search(r'register "ops/[^"]*' + re.escape(name), upd), name
    inst = (REPO / "ops/scripts/install/install-claude-governance.sh").read_text()
    assert "session-store-hook.py" in inst and "|| exit 2" in inst


# ── doctor: a missing or unshimmed guard is a FAIL, uncovered harnesses are named ─────────────

def _doctor(monkeypatch, home, claude=True):
    sys.path.insert(0, str(REPO / "ops/scripts/manage"))
    import fleet_doctor.checks as chk
    from fleet_doctor.results import Results
    monkeypatch.setattr(chk, "HOME", home)
    monkeypatch.setattr(chk, "claude_code_present", lambda: claude)
    res = Results()
    chk.check_session_store_guard(res)
    return res


def _statuses(res):
    return {r["name"] if isinstance(r, dict) else r.name:
            (r["status"] if isinstance(r, dict) else r.status) for r in res.checks}


def test_doctor_fails_when_policy_missing(monkeypatch, tmp_path):
    assert _statuses(_doctor(monkeypatch, tmp_path))["Session-store guard"] == "FAIL"


def test_doctor_fails_without_shim_and_passes_with_it(monkeypatch, tmp_path):
    (tmp_path / ".steadfaste-fleet/scripts/lib").mkdir(parents=True)
    (tmp_path / ".steadfaste-fleet/scripts/lib/session-store-guard.py").write_text("")
    hook = tmp_path / ".steadfaste-fleet/harnesses/claude-code/session-store-hook.py"
    hook.parent.mkdir(parents=True)
    hook.write_text("")
    (tmp_path / ".claude").mkdir()
    settings = tmp_path / ".claude/settings.json"
    cmd = "python3 session-store-hook.py"
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Read", "hooks": [{"type": "command", "command": cmd}]}]}}))
    assert _statuses(_doctor(monkeypatch, tmp_path))["Session-store guard"] == "FAIL"
    settings.write_text(settings.read_text().replace(cmd, cmd + " || exit 2"))
    st = _statuses(_doctor(monkeypatch, tmp_path))
    assert st["Session-store guard"] == "PASS"
    assert st["Session-store guard coverage"] == "INFO"  # harnesses without a hook are named


@pytest.mark.parametrize("cmd", ["du -sh {h}", "du -sh {h}/.claude/projects/*", "df -h /",
                                 "ls -R {h}", "find {h} -name '*.jsonl'",
                                 "find / -type f -size +1G", "tree {h}/.claude"])
def test_metadata_only_scans_allowed(g, cmd):
    """Kustos report: disk-usage and name listings read no content and must not be roadblocked."""
    assert call(g, "Bash", {"command": cmd.format(h=g.home)}) is None, cmd


@pytest.mark.parametrize("cmd", ["find {h} -name '*.jsonl' -exec cat {{}} +", "fd -x cat . {h}",
                                 "find {h} -exec grep x {{}} ;"])
def test_metadata_commands_with_content_hooks_refused(g, cmd):
    assert call(g, "Bash", {"command": cmd.format(h=g.home)}), cmd
