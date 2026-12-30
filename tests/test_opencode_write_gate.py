#!/usr/bin/env python3
"""The OpenCode/Kilo adapter of the write gate (opencode/fleet-write-gate.js) and its installer.

The plugin must hand each native call to the shared gate unchanged in meaning, block when the gate
gives no answer, and hold no policy. The installer must touch only its own file. Everything runs
in a temp HOME. The plugin runs under node, through the one hook the harness itself calls: the 1.x
one (`server`, also Kilo's) or the 2.x one (`setup`).

FLEET_E2E_HARNESS=1 adds the end-to-end cases: the REAL opencode 1.x, 2.x and kilo binaries, driven by a
scripted local model, load the installed plugin and the real gate. Run them after a harness
upgrade: the plugin API is theirs, and only execution proves it still blocks.
"""
from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "ops/install/harnesses/opencode/fleet-write-gate.js"
CORE_PY = REPO / "ops/scripts/lib/write-gate.py"
INSTALLER = REPO / "ops/scripts/install/install-opencode-governance.sh"
NODE = shutil.which("node") or shutil.which("bun")
needs_js = pytest.mark.skipif(NODE is None, reason="neither node nor bun is installed")

# The arguments below are as recorded from opencode 1.15.10 and 2.5.1 and kilo 7.8.32
# (docs/evidence/write-gate-opencode-kilo-probe-2026-12-23.txt), with the paths shortened.
WORK = "/work/repo"
PATCH = ("*** Begin Patch\n*** Add File: PATCH_RAN\n+x\n*** Update File: base.txt\n"
         "*** Move to: PATCH_MOVED\n@@\n-base\n+moved\n*** End Patch")
SHELL = ("bash", {"command": "touch /work/repo/SHELL_RAN", "description": "touch"})

DRIVER = """
import fs from "node:fs"
import { pathToFileURL } from "node:url"
const { plugin, ctx, calls, api } = JSON.parse(fs.readFileSync(0, "utf8"))
const mod = await import(pathToFileURL(plugin))
let hooks = {}
if (api === 2) {
  const tool = { hook: async (name, run) => { hooks[name] = run } }
  await mod.default.setup({ ...ctx, tool })
} else hooks = await mod.default.server(ctx)
const run = Object.values(hooks)[0]
const results = []
for (const [tool, args] of calls) {
  const id = { sessionID: "s", callID: "c" }
  try {
    await (api === 2 ? run({ tool, input: args, ...id }) : run({ tool, ...id }, { args }))
    results.push(null)
  } catch (error) { results.push(error.message) }
}
console.log(JSON.stringify({ exports: Object.keys(mod), shape: Object.keys(mod.default),
                             hooks: Object.keys(hooks), results }))
"""


def _home(tmp_path: Path, core_body: str = "") -> Path:
    """A temp HOME with the plugin deployed and a stand-in gate that records its events."""
    home = tmp_path / "home"
    fleet = home / ".steadfaste-fleet"
    (fleet / "harnesses/opencode").mkdir(parents=True)
    (fleet / "scripts/lib").mkdir(parents=True)
    shutil.copy(PLUGIN, fleet / "harnesses/opencode" / PLUGIN.name)
    (fleet / "scripts/lib/write-gate.py").write_text(
        "import json, sys, time\nevent = json.load(sys.stdin)\n"
        f"open({str(tmp_path / 'events')!r}, 'a').write(json.dumps(event) + '\\n')\n" + core_body)
    return home


def _answer(decision: str, message: str = "") -> str:
    return f"print(json.dumps({{'decision': {decision!r}, 'message': {message!r}}}))\n"


def _call(home: Path, *calls, harness="opencode", ctx=None, source=None, api=1, **env) -> list:
    """What each call's hook did: None = the tool may run, else the text it was blocked with."""
    dest = home / ".config" / harness / "plugin" / PLUGIN.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(source or PLUGIN.read_text())
    (home / ".config/package.json").write_text('{"type": "module"}')
    (home / "driver.mjs").write_text(DRIVER)
    if ctx is None:
        ctx = {"location": {"directory": WORK}} if api == 2 else {"directory": WORK}
    r = subprocess.run(
        [NODE, str(home / "driver.mjs")], text=True, capture_output=True, timeout=90,
        input=json.dumps({"plugin": str(dest), "ctx": ctx, "calls": calls, "api": api}),
        env={**os.environ, "HOME": str(home), "FLEET_GOVERNANCE_PYTHON": sys.executable, **env})
    assert r.returncode == 0 and r.stderr == "", r.stderr
    answer = json.loads(r.stdout)
    # What the hosts load: the default export alone, with an id and one function per plugin API.
    assert answer["exports"] == ["default"] and answer["shape"] == ["id", "server", "setup"]
    assert answer["hooks"] == ["execute.before" if api == 2 else "tool.execute.before"]
    return answer["results"]


def _events(tmp_path: Path) -> list:
    log = tmp_path / "events"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


# ── native call -> event -> native block ─────────────────────────────────────

@needs_js
@pytest.mark.parametrize("tool,args,event", [
    (*SHELL, {"kind": "shell", "command": "touch /work/repo/SHELL_RAN", "cwd": WORK}),
    ("bash", {"command": "touch REL_RAN", "workdir": "sub", "description": "wd"},
     {"kind": "shell", "command": "touch REL_RAN", "cwd": f"{WORK}/sub"}),
    ("bash", {"command": "ls", "workdir": "/other"}, {"kind": "shell", "command": "ls", "cwd": "/other"}),
    ("write", {"filePath": "/work/repo/WRITE_RAN", "content": "x"},
     {"kind": "write", "paths": ["/work/repo/WRITE_RAN"], "cwd": WORK}),
    ("write", {"filePath": "rel/x.txt", "content": "x"},
     {"kind": "write", "paths": [f"{WORK}/rel/x.txt"], "cwd": WORK}),
    # The harness does not expand `~`; the gate does. The plugin must send what the harness writes.
    ("write", {"filePath": "~/x.txt", "content": "x"},
     {"kind": "write", "paths": [f"{WORK}/~/x.txt"], "cwd": WORK}),
    ("edit", {"filePath": "/work/repo/base.txt", "oldString": "base", "newString": "EDIT_RAN"},
     {"kind": "write", "paths": ["/work/repo/base.txt"], "cwd": WORK}),
    ("apply_patch", {"patchText": PATCH},
     {"kind": "write", "cwd": WORK,
      "paths": [f"{WORK}/PATCH_RAN", f"{WORK}/base.txt", f"{WORK}/PATCH_MOVED"]}),
    ("background_process", {"action": "start", "command": "touch BG_RAN", "description": "bg"},
     {"kind": "shell", "command": "touch BG_RAN", "cwd": WORK}),
    ("background_process", {"action": "restart", "id": "bgp_1"},
     {"kind": "write", "paths": [WORK], "cwd": WORK}),
])
def test_recorded_call_is_translated_and_blocked(tmp_path, tool, args, event):
    home = _home(tmp_path, _answer("deny", "because \u2014 no lock"))
    assert _call(home, [tool, args]) == ["because \u2014 no lock"]
    assert _events(tmp_path) == [{"harness": "opencode", **event}]


PATCH_2X = ("*** Begin Patch\n*** Add File: ~/new.md\n+x\n  *** Update File:  a b.md \r\n"
            "*** Move to: /other/moved.md\n@@\n-x\n+y\n*** End Patch")
AUTOMATION = {"name": "a", "trigger": {"type": "at", "at": "in 1 days"}}


@needs_js
@pytest.mark.parametrize("tool,args,event", [
    ("shell", {"command": "touch A"}, {"kind": "shell", "command": "touch A", "cwd": WORK}),
    ("shell", {"command": "touch A", "workdir": "sub"},
     {"kind": "shell", "command": "touch A", "cwd": f"{WORK}/sub"}),
    ("shell", {"command": "ls", "workdir": "~"}, {"kind": "shell", "command": "ls", "cwd": "HOME"}),
    ("write", {"path": "rel/x.txt", "content": "x"},
     {"kind": "write", "paths": [f"{WORK}/rel/x.txt"], "cwd": WORK}),
    # 2.x writes `~/x` in the home directory, and `~x` as a literal name.
    ("write", {"path": "~/x.txt", "content": "x"}, {"kind": "write", "paths": ["HOME/x.txt"], "cwd": WORK}),
    ("write", {"path": "~x", "content": "x"}, {"kind": "write", "paths": [f"{WORK}/~x"], "cwd": WORK}),
    # Only the argument the host uses counts: a 1.x name beside it must not divert the check.
    ("edit", {"path": "/work/repo/base.txt", "filePath": "/tmp/x", "oldString": "a", "newString": "b"},
     {"kind": "write", "paths": ["/work/repo/base.txt"], "cwd": WORK}),
    ("patch", {"patchText": PATCH_2X},
     {"kind": "write", "paths": ["HOME/new.md", f"{WORK}/a b.md", "/other/moved.md"], "cwd": WORK}),
    ("automation_create", {**AUTOMATION, "action": {"type": "shell", "command": "touch A"}},
     {"kind": "shell", "command": "touch A", "cwd": WORK}),
    ("automation.create", {**AUTOMATION, "action": {"type": "shell", "command": "touch A"}},
     {"kind": "shell", "command": "touch A", "cwd": WORK}),
    ("opencode_worktree_create", {"name": "w"},
     {"kind": "shell", "command": "git worktree add", "cwd": WORK}),
    ("opencode_worktree_remove", {"directory": "/work/tree"},
     {"kind": "write", "paths": ["/work/tree"], "cwd": WORK}),
    ("generate_image", {"prompt": "p", "path": "i.png"},
     {"kind": "write", "paths": [f"{WORK}/i.png"], "cwd": WORK}),
])
def test_recorded_2x_call_is_translated_and_blocked(tmp_path, tool, args, event):
    home = _home(tmp_path, _answer("deny", "no lock"))
    assert _call(home, [tool, args], api=2) == ["no lock"]
    expected = json.loads(json.dumps(event).replace("HOME", str(home)))
    assert _events(tmp_path) == [{"harness": "opencode", **expected}]


@needs_js
def test_other_2x_tools_never_reach_the_gate(tmp_path):
    calls = [[t, {}] for t in ("read", "glob", "grep", "subagent", "execute", "webfetch", "skill",
                               "automation_list", "loop-governance_begin_change")]
    # The tool calls of these two pass the hook themselves when the automation fires.
    calls += [["automation_create", {**AUTOMATION, "action": {"type": "prompt", "prompt": "p"}}],
              ["automation_create", {**AUTOMATION, "action": {"type": "code", "code": "return"}}],
              ["generate_image", {"prompt": "p"}]]
    assert _call(_home(tmp_path, "sys.exit(1)\n"), *calls, api=2) == [None] * len(calls)
    assert _events(tmp_path) == []


@needs_js
def test_allow_lets_the_call_through_and_kilo_is_named(tmp_path):
    assert _call(_home(tmp_path, _answer("allow")), SHELL, harness="kilo") == [None]
    assert _events(tmp_path)[0]["harness"] == "kilo"


@needs_js
def test_every_file_a_patch_touches_is_named(tmp_path):
    patch = ("*** Begin Patch\r\n*** Update File: a b.md\r\n*** Move to: /other/moved.md\n@@\n-x\n+y\n"
             "*** Delete File:b.md\n  *** Add File: odd\u2028name.md\n+*** odd content\n*** End Patch")
    _call(_home(tmp_path, _answer("allow")), ["apply_patch", {"patchText": patch}])
    assert _events(tmp_path)[0]["paths"] == [
        f"{WORK}/a b.md", "/other/moved.md", f"{WORK}/b.md", f"{WORK}/odd\u2028name.md"]


@needs_js
def test_other_tools_never_reach_the_gate(tmp_path):
    calls = [[t, {}] for t in ("read", "glob", "grep", "task", "webfetch", "todowrite",
                               "loop-governance_begin_change")]
    calls += [["background_process", {"action": a}] for a in ("list", "status", "logs", "stop")]
    assert _call(_home(tmp_path, "sys.exit(1)\n"), *calls) == [None] * len(calls)
    assert _events(tmp_path) == []


# ── every failure blocks ─────────────────────────────────────────────────────

@needs_js
@pytest.mark.parametrize("body", [
    "sys.exit(2)", "sys.exit(1)", "raise RuntimeError('x')", "print('not json')", "print('{}')",
    "print('[]')", "print('null')", "print(json.dumps({'decision': 'maybe'}))", "",
    "import os; os.kill(os.getpid(), 9)", _answer("allow") + "sys.exit(3)"])
def test_no_usable_answer_blocks(tmp_path, body):
    [blocked] = _call(_home(tmp_path, body + "\n"), SHELL)
    assert blocked and "failed closed" in blocked


@needs_js
@pytest.mark.parametrize("body,passes", [
    (_answer("allow"), True), ("sys.exit(2)", False), ("print('not json')", False), ("", False)])
def test_the_2x_hook_blocks_without_a_usable_answer(tmp_path, body, passes):
    [blocked] = _call(_home(tmp_path, body + "\n"), ["shell", {"command": "ls"}], api=2)
    assert blocked is None if passes else "failed closed" in blocked


@needs_js
@pytest.mark.parametrize("tool,args,ctx", [
    ("shell", {}, None), ("shell", None, None), ("write", {}, None), ("write", {"filePath": "/tmp/x"}, None),
    ("patch", {"patchText": "nothing here"}, None), ("opencode_worktree_remove", {}, None),
    ("automation_create", {"action": {"type": "shell"}}, None),
    ("shell", {"command": "touch x"}, {}), ("shell", {"command": "touch x"}, {"location": {}})])
def test_a_2x_call_it_cannot_read_is_refused_by_the_real_gate(tmp_path, tool, args, ctx):
    home = _home(tmp_path)
    shutil.copy(CORE_PY, home / ".steadfaste-fleet/scripts/lib/write-gate.py")
    [blocked] = _call(home, [tool, args], ctx=ctx, api=2)
    assert blocked and ("failed closed" in blocked or "CANNOT DETERMINE" in blocked)


@needs_js
def test_missing_gate_or_python_blocks(tmp_path):
    home = _home(tmp_path, _answer("allow"))
    [blocked] = _call(home, SHELL, FLEET_GOVERNANCE_PYTHON=str(tmp_path / "none"))
    assert blocked and "failed closed" in blocked
    (home / ".steadfaste-fleet/scripts/lib/write-gate.py").unlink()
    [blocked] = _call(home, SHELL)
    assert blocked and "failed closed" in blocked


def _ends(pid, within=5):
    end = time.monotonic() + within
    while time.monotonic() < end:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if not state or state.startswith("Z"):          # gone, or dead and waiting for its new parent
            return True
        time.sleep(0.05)
    return False


@needs_js
def test_a_hanging_gate_is_killed_and_blocks(tmp_path):
    pid = tmp_path / "grandchild"
    body = ("import subprocess\nchild = subprocess.Popen(['sleep', '60'])\n"
            f"open({str(pid)!r}, 'w').write(str(child.pid))\ntime.sleep(60)\n")
    fast = PLUGIN.read_text().replace("CORE_TIMEOUT_MS = 30_000", "CORE_TIMEOUT_MS = 1_500")
    assert fast != PLUGIN.read_text()
    began = time.monotonic()
    [blocked] = _call(_home(tmp_path, body), SHELL, source=fast)
    assert blocked and "no verdict in 1.5 s" in blocked and time.monotonic() - began < 15
    assert _ends(int(pid.read_text())), "the gate's grandchild outlived the timeout"


@needs_js
@pytest.mark.parametrize("tool,args,ctx", [
    ("bash", {}, None), ("bash", None, None), ("write", {}, None), ("write", {"filePath": 7}, None),
    ("apply_patch", {"patchText": "nothing here"}, None), ("apply_patch", {}, None),
    (*SHELL, {}), (*SHELL, {"directory": "relative"})])
def test_a_call_it_cannot_read_is_refused_by_the_real_gate(tmp_path, tool, args, ctx):
    home = _home(tmp_path)
    shutil.copy(CORE_PY, home / ".steadfaste-fleet/scripts/lib/write-gate.py")
    # A setup that threw would leave the harness ungated, so even an empty ctx must reach the hook.
    [blocked] = _call(home, [tool, args], ctx=ctx)
    assert blocked and ("failed closed" in blocked or "CANNOT DETERMINE" in blocked)


@needs_js
def test_the_timeout_exceeds_the_gates_own_budget():
    core = CORE_PY.read_text()
    budget = sum(float(re.search(rf"^{n} = ([\d.]+)", core, re.M)[1])
                 for n in ("CLASSIFY_TIMEOUT", "LOCK_TIMEOUT"))
    ours = int(re.search(r"CORE_TIMEOUT_MS = ([\d_]+)", PLUGIN.read_text())[1].replace("_", "")) / 1000
    assert ours > budget


# ── installer ────────────────────────────────────────────────────────────────

VERSION = {"opencode": "1.15.10", "kilo": "7.8.32"}


@pytest.fixture(params=["opencode", "kilo"])
def host(tmp_path, request):
    name = request.param
    home = _home(tmp_path, _answer("allow"))
    bindir = home / ".local/bin"
    bindir.mkdir(parents=True)

    def cli(version, path=bindir / name):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\necho {version}\n")
        path.chmod(0o755)

    def run(*args, target=name, **env):
        return subprocess.run(
            ["bash", str(INSTALLER), *([] if target == "opencode" else [target]), *args],
            text=True, capture_output=True, timeout=60,
            env={"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(home), "MCP_CLI_FALLBACK_DIRS": "",
                 "XDG_CONFIG_HOME": str(tmp_path / "my config"), **env})
    cli(VERSION[name])
    run.name, run.home, run.cli, run.bin = name, home, cli, bindir / name
    run.dir = tmp_path / "my config" / name / "plugin"
    run.dest = run.dir / PLUGIN.name
    run.source = home / ".steadfaste-fleet/harnesses/opencode" / PLUGIN.name
    return run


def test_install_check_and_remove(host):
    r = host("--check")
    assert r.returncode == 1 and "NOT installed" in r.stdout and not host.dir.exists()
    r = host()
    assert r.returncode == 0, r.stderr
    assert host.dest.read_bytes() == PLUGIN.read_bytes()
    assert host("--check").returncode == 0
    before = host.dest.stat().st_mtime_ns
    assert "installed and current" in host().stdout
    assert host.dest.stat().st_mtime_ns == before and os.listdir(host.dir) == [PLUGIN.name]
    assert host("--remove").returncode == 0 and os.listdir(host.dir) == []
    assert "nothing to remove" in host("--remove").stdout


def test_the_users_files_survive(host):
    host.dir.mkdir(parents=True)
    (host.dir / "mine.js").write_text("export const Mine = async () => ({})\n")
    config = host.dir.parent / f"{host.name}.json"
    config.write_text('{"plugin": ["mine"]}')
    host.dest.write_text("// an older version, edited by hand\n")
    r = host("--check")
    assert r.returncode == 1 and "DIFFERS" in r.stdout
    assert host().returncode == 0 and host.dest.read_bytes() == PLUGIN.read_bytes()
    [saved] = host.dir.glob(f"{PLUGIN.name}.bak-*")
    assert saved.read_text() == "// an older version, edited by hand\n"
    assert not re.search(r"\.(ts|js)$", saved.name), "the harness would load the backup"
    assert host("--remove").returncode == 0 and not host.dest.exists()
    assert (host.dir / "mine.js").exists() and config.read_text() == '{"plugin": ["mine"]}'


def test_a_link_is_replaced_by_a_copy(host):
    host.dir.mkdir(parents=True)
    host.dest.symlink_to(host.source)
    assert host("--check").returncode == 1
    assert host().returncode == 0 and not host.dest.is_symlink()
    assert host.source.read_bytes() == PLUGIN.read_bytes()


def test_removing_one_harness_keeps_the_other(host):
    other = "kilo" if host.name == "opencode" else "opencode"
    host.cli(VERSION[other], host.bin.parent / other)
    assert host().returncode == 0 and host(target=other).returncode == 0
    assert host("--remove").returncode == 0 and not host.dest.exists()
    assert host("--check", target=other).returncode == 0


@pytest.mark.parametrize("version", ["2.5.0", "3.0.0", "8.0.0", "1.15.9", "7.8.31", "garbage"])
def test_an_unverified_version_is_refused_loudly(host, version):
    host.cli(version)
    for args in ((), ("--check",)):
        r = host(*args)
        assert r.returncode == 1 and "NOT GATED" in r.stderr and not host.dest.exists()


def test_a_second_binary_that_skips_the_plugin_is_named(host, tmp_path):
    second = tmp_path / "second" / host.name
    host.cli("99.0.0", second)
    r = host(PATH=f"{host.bin.parent}:{second.parent}:/usr/bin:/bin")
    assert r.returncode == 0 and f"{second} (version 99.0.0) is NOT gated" in r.stdout


@pytest.mark.parametrize("first,second", [("1.15.10", "2.5.1"), ("2.6.0", "1.16.0")])
def test_both_opencode_lines_are_gated_by_one_install(tmp_path, first, second):
    home = _home(tmp_path, _answer("allow"))
    for place, version in ((".opencode/bin", first), ("brew", second)):
        cli = home / place / "opencode"
        cli.parent.mkdir(parents=True)
        cli.write_text(f"#!/bin/sh\necho {version}\n")
        cli.chmod(0o755)
    env = {"PATH": f"{home}/brew:/usr/bin:/bin", "HOME": str(home), "MCP_CLI_FALLBACK_DIRS": ""}
    for args in ((), ("--check",)):
        r = subprocess.run(["bash", str(INSTALLER), *args], env=env, text=True, capture_output=True, timeout=60)
        assert r.returncode == 0 and "NOT gated" not in r.stdout + r.stderr, r.stdout + r.stderr
    assert (home / ".config/opencode/plugin" / PLUGIN.name).read_bytes() == PLUGIN.read_bytes()


def test_undeployed_files_absent_cli_and_bad_options(host):
    (host.home / ".steadfaste-fleet/scripts/lib/write-gate.py").unlink()
    r = host()
    assert r.returncode == 1 and "not deployed" in r.stderr and not host.dest.exists()
    assert host("--bogus").returncode == 2 and host("--check", "x").returncode == 2
    host.bin.unlink()
    r = host()
    assert r.returncode == 0 and "not found" in r.stdout and not host.dest.exists()


def test_removal_needs_no_cli_and_no_deployed_files(host):
    assert host().returncode == 0
    shutil.rmtree(host.home / ".steadfaste-fleet")
    host.bin.unlink()
    assert host("--remove").returncode == 0 and not host.dest.exists()


# ── drift: a translator, not a second policy ─────────────────────────────────

POLICY_WORDS = ["read_only", "sanctioned", "db_mutation", "check_repo_lock", "other_locks",
                "loop-gov", "begin_change", "FLEET_SESSION_REPO", "locks.json", ".git\"",
                "git status", "GOVERNANCE LOCK REQUIRED"]


def _policy_in(source: str) -> list:
    return [word for word in POLICY_WORDS if word in source]


def test_plugin_holds_no_policy_and_kilo_has_no_copy():
    assert _policy_in(PLUGIN.read_text()) == []
    assert [p.name for p in (REPO / "ops/install/harnesses/kilo").iterdir()] == ["README.md"]


def test_the_drift_guard_can_fail():
    assert _policy_in(CORE_PY.read_text())


# ── end to end: the real harness, plugin and gate ────────────────────────────

e2e = pytest.mark.skipif(os.environ.get("FLEET_E2E_HARNESS") != "1", reason="set FLEET_E2E_HARNESS=1")


def _scripted_model(steps: list, results: list):
    """An OpenAI-compatible server that makes the harness call `steps`, one per turn."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            answers = [m for m in body["messages"] if m["role"] == "tool"]
            results[:] = [json.dumps(m["content"], ensure_ascii=False) for m in answers] or results
            if body.get("tools") and len(answers) < len(steps):
                name, args = steps[len(answers)]
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": f"call_{len(answers)}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}]}
                finish = "tool_calls"
            else:
                delta, finish = {"role": "assistant", "content": "finished"}, "stop"
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for d, f in ((delta, None), ({}, finish)):
                chunk = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m",
                         "choices": [{"index": 0, "delta": d, "finish_reason": f}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    return server


def _real_binary(name: str, major: str):
    """The installed binary of that major version: a host can have several opencode copies."""
    places = [Path.home() / ".opencode/bin", *map(Path, os.environ["PATH"].split(os.pathsep)),
              Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    for cli in (place / name for place in places):
        if cli.is_file():
            said = subprocess.run([str(cli), "--version"], text=True, capture_output=True, timeout=60)
            if re.search(rf"(?<![\d.]){major}\.\d+\.\d+", said.stdout):
                return cli
    return None


@e2e
@pytest.mark.parametrize("locked", [False, True], ids=["no-lock", "locked"])
@pytest.mark.parametrize("name,major", [("opencode", "1"), ("opencode", "2"), ("kilo", "7")],
                         ids=["opencode1", "opencode2", "kilo"])
def test_real_harness_is_gated(tmp_path, name, major, locked):
    real = _real_binary(name, major)
    if not real:
        pytest.skip(f"{name} {major}.x is not installed")
    v2 = major == "2"
    home = _home(tmp_path)
    fleet = home / ".steadfaste-fleet"
    shutil.copy(CORE_PY, fleet / "scripts/lib/write-gate.py")
    # The real gate and the real classifier; only the lock answer is a stand-in.
    lock = tmp_path / "lock.py"
    lock.write_text(f"import sys\nprint('{{}}')\nsys.exit({0 if locked else 1})\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "base.txt").write_text("base\n")
    env = {**os.environ, "HOME": str(home), "FLEET_GOVERNANCE_CLI": str(lock),
           "FLEET_CLASSIFY_CLI": str(REPO / "ops/scripts/loop-gov-classify.py"),
           "FLEET_GOVERNANCE_PYTHON": sys.executable, "NO_COLOR": "1",
           "PWD": str(repo)}  # the harness works in $PWD, not in the directory it is started in
    for var in ("CONFIG", "DATA", "STATE", "CACHE"):
        env[f"XDG_{var}_HOME"] = str(home / f"xdg-{var.lower()}")
    # MCP_CLI_FALLBACK_DIRS is untouched: the installer must find the real binary by itself.
    if name == "opencode":
        (home / ".opencode/bin").mkdir(parents=True)
        (home / ".opencode/bin/opencode").symlink_to(real)
    # A harness installs its plugin SDK from npm into a config dir before it loads any plugin, and
    # waits for it (13 s to minutes). Our plugin does not use the SDK: show it as installed.
    sdk = {"dependencies": {{"opencode": "@opencode-ai/plugin", "kilo": "@kilocode/plugin"}[name]:
                            VERSION[name]}}
    for config_dir in (home / "xdg-config" / name, home / f".{name}"):
        (config_dir / "node_modules").mkdir(parents=True)
        (config_dir / "package.json").write_text(json.dumps(sdk))
        (config_dir / "package-lock.json").write_text(
            json.dumps({"lockfileVersion": 3, "packages": {"": sdk}}))
    done = subprocess.run(["bash", str(INSTALLER), name], env=env, text=True, capture_output=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr

    def drive(model, steps):
        results: list = []
        server = _scripted_model(steps, results)
        config = tmp_path / "config.json"
        config.write_text(json.dumps({
            "model": f"stub/{model}", "small_model": f"stub/{model}", "permission": "allow",
            "provider": {"stub": {
                "npm": "@ai-sdk/openai-compatible", "name": "stub",
                "options": {"baseURL": f"http://127.0.0.1:{server.server_port}/v1", "apiKey": "stub"},
                "models": {model: {"name": model, "tool_call": True,
                                   "limit": {"context": 200000, "output": 8000}}}}}}))
        # Its own process group: kilo's launcher leaves its child running when it is killed.
        # --standalone: 2.x would otherwise leave a background service running.
        proc = subprocess.Popen([str(real), *(["--standalone"] if v2 else []), "run", "-m", f"stub/{model}", "go"], cwd=repo,
                                env={**env, f"{name.upper()}_CONFIG": str(config)},
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            out, _ = proc.communicate(timeout=240)
        finally:
            try:
                os.killpg(proc.pid, 9)
            except OSError:
                pass
            server.shutdown()
        assert len(results) == len(steps), out
        return results

    shell, patch, file = ("shell", "patch", "path") if v2 else ("bash", "apply_patch", "filePath")
    note = {} if v2 else {"description": "a command"}
    # First of all a read: a harness that works anywhere else must fail before it can write there.
    assert "base" in drive("claude-stub", [(shell, {"command": "cat base.txt", **note})])[0]
    calls = [(shell, {"command": "cat base.txt", **note}),
             (shell, {"command": f"touch {repo}/SHELL_RAN", **note}),
             ("write", {file: f"{repo}/WRITE_RAN", "content": "x"}),
             ("read", {file: f"{repo}/base.txt"}),
             ("edit", {file: f"{repo}/base.txt", "oldString": "base", "newString": "EDITED"})]
    answers = drive("claude-stub", calls)
    answers += drive("gpt-5-stub", [(patch, {"patchText": (
        "*** Begin Patch\n*** Add File: PATCH_RAN\n+x\n*** End Patch")})])
    if v2:  # a shell automation runs outside any tool call, so its creation is what is gated
        action = {"type": "shell", "command": "touch AUTO_RAN"}
        create = json.dumps({**AUTOMATION, "action": action})
        answers += drive("claude-stub", [("execute", {"code": f"return await tools.automation.create({create})"})])
        assert ("aut_" in answers[6]) == locked, answers[6]
    assert "base" in answers[0] and "base" in answers[3]
    wrote = {p.name for p in repo.iterdir()} & {"SHELL_RAN", "WRITE_RAN", "PATCH_RAN"}
    if locked:
        assert wrote == {"SHELL_RAN", "WRITE_RAN", "PATCH_RAN"}, answers
        assert (repo / "base.txt").read_text() == "EDITED\n"
    else:
        assert wrote == set() and (repo / "base.txt").read_text() == "base\n"
        for i in (1, 2, 4, 5, 6)[:5 if v2 else 4]:
            assert f"GOVERNANCE LOCK REQUIRED — this {name} tool call" in answers[i]
