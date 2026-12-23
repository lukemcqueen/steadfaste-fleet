"""Doctor check `check_write_gate`: the interactive write gate is really on, per harness.

Every host here is a temp HOME with a FAKE install-codex-governance.sh; the real codex never runs.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))
from fleet_doctor import checks, cli  # noqa: E402
from fleet_doctor.results import Results  # noqa: E402

CODEX_INSTALLER = REPO / "ops/scripts/install/install-codex-governance.sh"
CLAUDE_CMD = "python3 /x/harnesses/claude-code/write-gate-hook.py"
ACTIVE = "codex write gate: ACTIVE: Codex reports the hook enabled and trusted"
UNTRUSTED = ("codex write gate: NOT ACTIVE: Codex reports enabled=True trust=untrusted and SKIPS the hook. "
             "Operator step: run `codex`, open /hooks, trust the fleet write gate.")


class Host:
    def __init__(self, home, monkeypatch):
        self.home, self.mp = home, monkeypatch
        self.root = home / ".steadfaste-fleet"
        self.settings = home / ".claude" / "settings.json"
        self.put("scripts/lib/write-gate.py")
        self.present()

    def put(self, rel, text=""):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def present(self, claude=False, codex=False, plugin=()):
        self.mp.setattr(checks, "claude_code_present", lambda: claude)
        self.mp.setattr(checks, "codex_present", lambda: codex)
        self.mp.setattr(checks, "plugin_harness_present", lambda h: h in plugin)

    def plugin(self, harness, output, code):
        self.present(plugin=(harness,))
        self.put("harnesses/opencode/fleet-write-gate.js")
        script = f'[ "$1" = --check ] || exit 99\ncat <<\'EOT\'\n{output}\nEOT\nexit {code}\n'
        self.put("scripts/install-opencode-governance.sh", script)
        self.put(f"scripts/install-{harness}-governance.sh", script)

    def claude(self, command=CLAUDE_CMD + " || exit 2", event="PreToolUse"):
        self.present(claude=True)
        self.put("harnesses/claude-code/write-gate-hook.py")
        self.settings.parent.mkdir(exist_ok=True)
        self.settings.write_text(json.dumps({"hooks": {event: [
            {"matcher": "Bash|Write", "hooks": [{"type": "command", "command": command}]}]}}))

    def codex(self, output, code):
        self.present(codex=True)
        self.put("harnesses/codex/write-gate-hook.py")
        self.put("scripts/install-codex-governance.sh",
                 f'[ "$1" = --check ] || exit 99\ncat <<\'EOT\'\n{output}\nEOT\nexit {code}\n')

    def run(self):
        res = Results()
        checks.check_write_gate(res)
        assert len({c["name"] for c in res.checks}) == len(res.checks)  # dispositions key on the name
        return {c["name"]: c for c in res.checks}


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "HOME", tmp_path)
    monkeypatch.setattr(checks, "FLEET_REPO", REPO)
    return Host(tmp_path, monkeypatch)


def _only(got, name, status):
    """`name` has `status`, and nothing claims the gate is active."""
    assert got[name]["status"] == status, got
    assert not [c for c in got.values() if c["status"] == "PASS"], got
    return got[name]


def test_core_not_deployed_fails(host):
    host.claude()
    (host.root / "scripts/lib/write-gate.py").unlink()
    assert "fleet-update.sh" in _only(host.run(), "Write gate", "FAIL")["fix"]


def test_no_harness_runs_nothing(host, monkeypatch):
    monkeypatch.setattr(checks, "_run_group", lambda *a: pytest.fail("ran a command"))
    got = host.run()
    assert got["Write gate"]["status"] == "PASS"
    assert "none of the harnesses" in got["Write gate"]["detail"]


# ── Claude Code ──────────────────────────────────────────────────────────────

def test_claude_registered_with_shim_passes(host):
    host.claude()
    assert host.run()["Write gate"]["detail"] == "active in: claude-code"


def test_claude_hook_not_deployed_fails(host):
    host.claude()
    (host.root / "harnesses/claude-code/write-gate-hook.py").unlink()
    assert "not deployed" in _only(host.run(), "Write gate (claude-code)", "FAIL")["detail"]


def test_claude_without_shim_fails(host):
    host.claude(command=CLAUDE_CMD)
    assert "|| exit 2" in _only(host.run(), "Write gate (claude-code)", "FAIL")["detail"]


@pytest.mark.parametrize("kw", [{"event": "PostToolUse"}, {"command": "other.py || exit 2"}])
def test_claude_not_registered_fails(host, kw):
    host.claude(**kw)
    assert "not registered" in _only(host.run(), "Write gate (claude-code)", "FAIL")["detail"]


def test_claude_no_settings_file_fails(host):
    host.claude()
    host.settings.unlink()
    _only(host.run(), "Write gate (claude-code)", "FAIL")


@pytest.mark.parametrize("raw", [b"{not json", b"\xff\xfe", b"[]", b'{"hooks": []}',
                                 b'{"hooks": {"PreToolUse": 3}}', b'{"hooks": {"PreToolUse": ["x"]}}'])
def test_claude_unreadable_settings_fails(host, raw):
    host.claude()
    host.settings.write_bytes(raw)
    _only(host.run(), "Write gate (claude-code)", "FAIL")


# ── Codex ────────────────────────────────────────────────────────────────────

def test_codex_active_passes(host):
    host.codex(ACTIVE, 0)
    assert host.run()["Write gate"]["detail"] == "active in: codex"


def test_codex_untrusted_warns_with_the_operator_step(host):
    host.codex(UNTRUSTED, 1)
    fix = _only(host.run(), "Write gate (codex)", "WARN")["fix"]
    assert "run `codex`" in fix and "/hooks" in fix
    assert "install-codex-governance.sh --check" in fix


@pytest.mark.parametrize("output", [
    "codex write gate: NOT registered in /h/.codex/hooks.json",
    "codex write gate: registered but DIFFERS from this version in /h/.codex/hooks.json",
    "codex write gate: NOT ACTIVE: Codex did not load the hook.",
    "ERROR: codex write gate: cannot use /h/.codex/hooks.json: bad - left untouched"])
def test_codex_not_registered_fails(host, output):
    host.codex(output, 1)
    assert "install-codex-governance.sh" in _only(host.run(), "Write gate (codex)", "FAIL")["fix"]


@pytest.mark.parametrize("output,code", [
    ("codex write gate: COULD NOT VERIFY: codex app-server did not answer in 30 s", 1),
    ("ERROR: codex write gate: needs codex >= 0.179.0 (a failing hook must block); found '0.1.0'", 1),
    ("", 1), ("something new", 0)])
def test_codex_unproven_warns_never_passes(host, output, code):
    host.codex(output, code)
    _only(host.run(), "Write gate (codex)", "WARN")


def test_codex_installer_says_absent_is_not_active(host):
    host.codex("codex write gate: codex not found - nothing to wire, nothing verified (not a fault).", 0)
    got = host.run()
    assert "Write gate (codex)" not in got and "active in" not in got["Write gate"]["detail"]


@pytest.mark.parametrize("rel", ["scripts/install-codex-governance.sh", "harnesses/codex/write-gate-hook.py"])
def test_codex_file_not_deployed_fails(host, rel):
    host.codex(ACTIVE, 0)
    (host.root / rel).unlink()
    assert "fleet-update.sh" in _only(host.run(), "Write gate (codex)", "FAIL")["fix"]


def test_codex_hanging_check_warns_and_leaves_no_process(host, monkeypatch):
    """The hang is a CHILD of the shell holding the pipe: killing only the shell would still block."""
    host.codex(ACTIVE, 0)
    pidfile = host.home / "pid"
    host.put("scripts/install-codex-governance.sh", f'sleep 60 &\necho $! > "{pidfile}"\nwait\n')
    monkeypatch.setattr(checks, "_WRITE_GATE_CODEX_TIMEOUT", 2)
    start = time.monotonic()
    got = host.run()
    assert time.monotonic() - start < 20
    assert "did not finish in 2 s" in _only(got, "Write gate (codex)", "WARN")["detail"]
    pid = pidfile.read_text().strip()
    for _ in range(50):
        state = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True).stdout.strip()
        if not state or state.startswith("Z"):
            break
        time.sleep(0.1)
    else:
        pytest.fail("the hung child survived the timeout")


def test_messages_matched_here_are_the_installers_own():
    """The check reads the installer's text; a reworded message must fail here, not degrade silently."""
    text = CODEX_INSTALLER.read_text()
    for part in ('print(f"codex write gate: {text}")', 'f"ACTIVE: Codex reports', "NOT ACTIVE: Codex reports",
                 "NOT registered", "registered but DIFFERS", "did not load the hook", "cannot use {path}",
                 "needs codex >=", "codex write gate: codex not found"):
        assert part in text, part


@pytest.mark.parametrize("where", [None, "home/.local/bin", "home/bin", "sys", "path"])
def test_codex_presence_agrees_with_the_installer(tmp_path, monkeypatch, where):
    for d in ("home", "sys", "path"):
        (tmp_path / d).mkdir()
    if where:
        exe = tmp_path / where / "codex"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    env = {"HOME": str(tmp_path / "home"), "PATH": f"{tmp_path / 'path'}:/usr/bin:/bin",
           "MCP_CLI_FALLBACK_DIRS": str(tmp_path / "sys")}
    helper = REPO / "ops/scripts/install/mcp-surface.inc.sh"
    shell = subprocess.run(["/bin/bash", "-c", f'. "{helper}"; resolve_cli codex'], env=env,
                           capture_output=True, text=True)
    monkeypatch.setattr(checks, "HOME", tmp_path / "home")
    for key in ("PATH", "MCP_CLI_FALLBACK_DIRS"):
        monkeypatch.setenv(key, env[key])
    assert checks.codex_present() is bool(where) is bool(shell.stdout.strip())


# ── reporting ────────────────────────────────────────────────────────────────

def test_one_bad_harness_does_not_hide_the_other(host):
    host.claude()
    host.codex(UNTRUSTED, 1)
    host.present(claude=True, codex=True)
    got = host.run()
    assert got["Write gate"]["detail"] == "active in: claude-code"
    assert got["Write gate (codex)"]["status"] == "WARN"
    host.codex(ACTIVE, 0)
    host.present(claude=True, codex=True)
    assert host.run()["Write gate"]["detail"] == "active in: claude-code, codex"


def test_a_crashing_probe_warns(host, monkeypatch):
    def boom():
        raise RuntimeError("boom")
    monkeypatch.setitem(checks._WRITE_GATE_PROBES, "codex", boom)
    assert "boom" in _only(host.run(), "Write gate (codex)", "WARN")["detail"]


def test_coverage_names_ungated_and_unverified_harnesses(host, monkeypatch, tmp_path):
    reg = tmp_path / "repo/ops/install/harnesses/registry.yaml"
    reg.parent.mkdir(parents=True)
    gate = "    capabilities:\n      governance-gate:\n        adapter: x\n"
    reg.write_text("harnesses:\n  - name: hermes\n  - name: codex\n" + gate + "  - name: newone\n" + gate
                   + "  - name: bare\n    why: no governance-gate:\n"
                   + "governance_gate_gaps:\n  - name: elsewhere\n")
    monkeypatch.setattr(checks, "FLEET_REPO", tmp_path / "repo")
    line = host.run()["Write gate coverage"]
    assert line["status"] == "INFO"
    assert line["detail"] == ("no interactive write gate, commit-time hooks only: bare; "
                              "gate declared but not verified here: newone")
    reg.unlink()
    assert "cannot list" in host.run()["Write gate coverage"]["detail"]


def test_coverage_matches_the_real_registry(host):
    import yaml
    data = yaml.safe_load((REPO / "ops/install/harnesses/registry.yaml").read_text())["harnesses"]
    gaps = sorted(h["name"] for h in data if "governance-gate" not in (h.get("capabilities") or {})
                  and h["name"] != "hermes")
    assert gaps
    assert ("commit-time hooks only: " + ", ".join(gaps)) in host.run()["Write gate coverage"]["detail"]


@pytest.mark.parametrize("args", [[], ["--quick"]])
def test_registered_in_full_and_quick_runs(monkeypatch, args):
    """Run the real CLI with every check stubbed: only the lists in main() are under test."""
    ran = []
    for name in [n for n in vars(cli) if n.startswith("check_")]:
        def stub(res, _name=name):
            ran.append(_name)
        monkeypatch.setattr(cli, name, stub)
    monkeypatch.setattr(sys, "argv", ["fleet-doctor.py", "--json", *args])
    with pytest.raises(SystemExit) as done:
        cli.main()
    assert done.value.code == 0
    assert ran.count("check_write_gate") == 1


# ── opencode / kilo (one plugin, one installer, two entry points) ────────────────────────────────
PLUGIN_INSTALLER = (REPO / "ops/scripts/install/install-opencode-governance.sh").read_text()


@pytest.mark.parametrize("harness", ["opencode", "kilo"])
def test_plugin_current_passes(host, harness):
    host.plugin(harness, f"{harness} write gate: installed and current: /x ({harness} 1.2.3)", 0)
    got = host.run()["Write gate"]
    assert got["status"] == "PASS" and harness in got["detail"]


@pytest.mark.parametrize("line", ["NOT installed in /x", "/x DIFFERS from the deployed plugin",
                                  "ERROR: /a or /b is not deployed (run fleet-update.sh)"])
def test_plugin_missing_or_stale_fails(host, line):
    host.plugin("kilo", f"kilo write gate: {line}", 1)
    assert "install-kilo-governance.sh" in _only(host.run(), "Write gate (kilo)", "FAIL")["fix"]


def test_plugin_unverified_version_warns_never_passes(host):
    host.plugin("opencode", "ERROR: opencode write gate: NOT GATED: /o is version 3.0.0; the plugin "
                            "is verified only for these versions and later ones of the same major: 1.15.10 2.5.1", 1)
    got = host.run()
    _only(got, "Write gate (opencode)", "WARN")
    assert "Write gate" not in got


def test_plugin_second_ungated_binary_warns(host):
    host.plugin("opencode", "WARNING: opencode write gate: /b/opencode (version 3.0.0) is NOT gated\n"
                            "opencode write gate: installed and current: /x (opencode 1.15.10)", 0)
    assert "/b/opencode" in _only(host.run(), "Write gate (opencode)", "WARN")["detail"]


@pytest.mark.parametrize("first,second,status", [
    ("1.15.10", "2.5.1", "PASS"), ("2.5.1", None, "PASS"),
    ("1.15.10", "3.0.0", "WARN"), ("3.0.0", None, "WARN"), ("2.5.0", None, "WARN")])
def test_the_real_installer_decides_which_opencode_versions_are_gated(host, first, second, status):
    host.plugin("opencode", "", 0)
    for name in ("install-opencode-governance.sh", "mcp-surface.inc.sh"):
        host.put(f"scripts/{name}", (REPO / "ops/scripts/install" / name).read_text())
    for place, version in ((".opencode/bin", first), ("brew", second)):
        if version:
            cli = host.home / place / "opencode"
            cli.parent.mkdir(parents=True)
            cli.write_text(f"#!/bin/sh\necho {version}\n")
            cli.chmod(0o755)
    host.mp.setenv("HOME", str(host.home))
    host.mp.setenv("PATH", f"{host.home}/brew:/usr/bin:/bin")
    host.mp.setenv("MCP_CLI_FALLBACK_DIRS", "")
    host.mp.delenv("XDG_CONFIG_HOME", raising=False)
    plugin_dir = host.home / ".config/opencode/plugin"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "fleet-write-gate.js").write_bytes(
        (host.root / "harnesses/opencode/fleet-write-gate.js").read_bytes())
    got = host.run()
    if status == "PASS":
        assert got["Write gate"]["status"] == "PASS"
    else:
        assert (second or first) in _only(got, "Write gate (opencode)", "WARN")["detail"]


@pytest.mark.parametrize("output,code", [("something new", 0), ("installed and current", 1), ("", 3)])
def test_plugin_unproven_warns_never_passes(host, output, code):
    host.plugin("kilo", output, code)
    got = host.run()
    _only(got, "Write gate (kilo)", "WARN")
    assert "Write gate" not in got


def test_plugin_installer_says_absent_is_not_reported(host):
    host.plugin("kilo", "kilo write gate: kilo not found - nothing to wire, nothing verified (not a fault).", 0)
    assert "Write gate (kilo)" not in host.run()


@pytest.mark.parametrize("rel", ["scripts/install-kilo-governance.sh", "scripts/install-opencode-governance.sh",
                                 "harnesses/opencode/fleet-write-gate.js"])
def test_plugin_file_not_deployed_fails(host, rel):
    host.plugin("kilo", "unused", 0)
    (host.root / rel).unlink()
    assert rel in _only(host.run(), "Write gate (kilo)", "FAIL")["detail"]


@pytest.mark.parametrize("text", ["not found - nothing to wire", "NOT GATED:", "installed and current",
                                  "NOT installed", "DIFFERS", "is not deployed", "WARNING:"])
def test_plugin_messages_matched_here_are_the_installers_own(text):
    assert text in PLUGIN_INSTALLER


def test_kilo_entry_point_calls_the_shared_installer_for_kilo():
    wrapper = (REPO / "ops/scripts/install/install-kilo-governance.sh").read_text()
    assert 'install-opencode-governance.sh" kilo "$@"' in wrapper
