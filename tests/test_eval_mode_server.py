"""Eval-mode server bootstrap and isolation (docs/design/eval-mode.md, sections 3-4).

Every refusal has a known-bad case and a control that starts fine. The server is a real child process
(`python -I mcp-servers/loop-gov-mcp.py --role loop-governance`) spoken to over stdio JSON-RPC, with the
environment the arena builds (HOME = the eval root). Nothing here calls a model.
"""
import importlib.util
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SERVER = REPO / "mcp-servers" / "loop-gov-mcp.py"
spec = importlib.util.spec_from_file_location("eval_mode_srv_test", REPO / "ops/scripts/fleet_lib/eval_mode.py")
em = importlib.util.module_from_spec(spec)
spec.loader.exec_module(em)

FAKE_KEY = "sk-eval-test-0123456789abcdef"


def _git_repo(path):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, env=throwaway_git_env(path))
    (path / "a.txt").write_text("x\n")
    git(path, "add", "a.txt")
    git(path, "commit", "-qm", "init")
    return path


def throwaway_git_env(path):
    """Environment for a THROWAWAY repo: no fleet hooks and no write to the real fleet state.

    The machine's global core.hooksPath points at the fleet hooks, which log to
    ~/.steadfaste-fleet/state. A scratch repo must not touch that, so hooks point at an empty
    directory and HOME at a scratch one. (No --no-verify: that flag is a bypass and the hook records it.)
    """
    home = Path(path).parent / "git-home"
    (home / "nohooks").mkdir(parents=True, exist_ok=True)
    return {"PATH": "/usr/bin:/bin", "HOME": str(home),
            "GIT_CONFIG_GLOBAL": str(home / "gitconfig"), "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def git(path, *args):
    home = Path(path).parent / "git-home"
    subprocess.run(["git", "-C", str(path), "-c", "core.hooksPath=" + str(home / "nohooks"), *args],
                   check=True, env=throwaway_git_env(path))


@pytest.fixture
def world(tmp_path):
    ws = _git_repo(tmp_path / "ws")
    root = tmp_path / "root"
    root.mkdir()
    em.init(str(root), str(ws), None, {"FLEET_EVAL_ROOT": str(root)})
    return {"root": root, "ws": ws, "tmp": tmp_path}


def base_env(w, backend="off", **over):
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(w["root"]), "TMPDIR": str(w["root"] / "tmp"),
           "FLEET_EVAL_ROOT": str(w["root"]), "FLEET_SESSION_REPO": str(w["ws"]), "FLEET_SESSION_KEY": "k",
           "AGENT_NAME": "eval-agent", "ADVERSARIAL_REVIEW_BACKEND": backend}
    if backend == "llm":
        env.update(ADVERSARIAL_REVIEWER_MODEL="stub/model", ADVERSARIAL_REVIEW_LIGHT_MODEL="stub/light",
                   ADVERSARIAL_REVIEW_BASE_URL="http://127.0.0.1:9/v1", ADVERSARIAL_REVIEW_API_KEY_ENV="STUB_KEY")
    for k, v in over.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


class Srv:
    def __init__(self, env, key=None, role="loop-governance"):
        self.fds = ()
        if key is not None and "FLEET_EVAL_KEY_FD" not in env:
            r, wfd = os.pipe()
            os.write(wfd, key.encode())
            os.close(wfd)
            env = dict(env, FLEET_EVAL_KEY_FD=str(r))
            self.fds = (r,)
        self.p = subprocess.Popen([sys.executable, "-I", str(SERVER), "--role", role], env=env, cwd=str(REPO),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  pass_fds=self.fds)
        for fd in self.fds:
            os.close(fd)
        self.n = 0

    def _send(self, obj):
        self.p.stdin.write((json.dumps(obj) + "\n").encode())
        self.p.stdin.flush()

    def rpc(self, method, params, timeout=60):
        self.n += 1
        self._send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        end = time.time() + timeout
        while time.time() < end:
            if select.select([self.p.stdout], [], [], 0.5)[0]:
                line = self.p.stdout.readline()
                if not line:
                    break
                msg = json.loads(line)
                if msg.get("id") == self.n:
                    return msg
        raise AssertionError("no reply to " + method)

    def start(self):
        self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                "clientInfo": {"name": "t", "version": "0"}})
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def tool(self, name, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})
        return "".join(c.get("text", "") for c in r["result"]["content"])

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=30)
        finally:
            if self.p.poll() is None:
                self.p.kill()
        return self.p.returncode

    def stderr(self):
        return self.p.stderr.read().decode(errors="replace")


def wait_ready(root, role="loop-governance", timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if (root / f"ready-{role}.json").exists():
            return json.loads((root / f"ready-{role}.json").read_text())
        time.sleep(0.1)
    raise AssertionError("no ready marker")


def refused(w, env, key=None, expect=None):
    s = Srv(env, key=key)
    try:
        rc = s.p.wait(timeout=60)
    finally:
        if s.p.poll() is None:
            s.p.kill()
    err = s.stderr()
    assert rc == 3, err
    lines = [ln for ln in err.splitlines() if ln.startswith("eval-start-refused:")]
    assert len(lines) == 1 and (expect is None or expect in lines[0]), err
    assert not list(w["root"].glob("ready-*.json"))
    assert FAKE_KEY not in err


def test_control_valid_start_writes_ready_then_clean_shutdown(world):
    s = Srv(base_env(world, "off"))
    s.start()
    ready = wait_ready(world["root"])
    assert ready["pid"] == s.p.pid and ready["role"] == "loop-governance" and ready["nonce"]
    names = [t["name"] for t in s.rpc("tools/list", {})["result"]["tools"]]
    assert "begin_change" in names
    assert s.close() == 0
    assert "eval-shutdown: ok" in (world["root"] / "logs" / "loop-governance.log").read_text()


def test_refusals_each_have_one_stderr_line_and_no_ready_marker(world, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    refused(world, base_env(world, HOME=str(other)), expect="HOME")
    refused(world, base_env(world, "claude"), expect="llm or off")
    refused(world, base_env(world, "agent"), expect="llm or off")
    refused(world, base_env(world, ADVERSARIAL_REVIEW_BACKEND=None), expect="llm or off")
    refused(world, base_env(world, FLEET_SESSION_REPO=str(other)), expect="governed repo")
    refused(world, base_env(world, FLEET_DEPLOY_HOME="/x"), expect="FLEET_DEPLOY_HOME")
    refused(world, base_env(world, GIT_DIR="/x"), expect="GIT_DIR")
    refused(world, base_env(world, FLEET_EVAL_REFUSE_DEPLOY_HOME=str(world["tmp"])), expect="refused home")
    refused(world, base_env(world, "off", FLEET_EVAL_KEY_FD="5"), expect="key fd")


def test_llm_key_handling_refusals(world):
    refused(world, base_env(world, "llm"), expect="invalid key fd")                          # fd absent
    refused(world, base_env(world, "llm", FLEET_EVAL_KEY_FD="abc"), expect="invalid key fd")
    refused(world, base_env(world, "llm", FLEET_EVAL_KEY_FD="97"), expect="invalid key fd")  # not open
    refused(world, base_env(world, "llm"), key="", expect="invalid key fd")                  # empty key
    refused(world, base_env(world, "llm", STUB_KEY=FAKE_KEY), key=FAKE_KEY, expect="already in the environment")
    refused(world, base_env(world, "llm", ADVERSARIAL_REVIEWER_MODEL=None), key=FAKE_KEY, expect="REVIEWER_MODEL")


def test_missing_or_tampered_eval_root_is_refused(world):
    (world["root"] / "templates" / "adversarial-reviewer-prompt.md").write_text("tampered")
    refused(world, base_env(world), expect="template")
    (world["root"] / "eval-root.json").unlink()
    refused(world, base_env(world), expect="eval-root.json")


def test_llm_start_reads_key_from_the_fd_only(world):
    s = Srv(base_env(world, "llm"), key=FAKE_KEY)
    s.start()
    wait_ready(world["root"])
    ps = subprocess.run(["ps", "eww", "-p", str(s.p.pid)], capture_output=True, text=True).stdout
    assert "loop-gov-mcp.py" in ps, ps                              # control: ps saw the server
    assert FAKE_KEY not in ps
    if sys.platform.startswith("linux") and os.geteuid() != 0:
        # The server makes itself non-dumpable (eval_mode.set_not_dumpable), so Linux hides its
        # whole environment from other processes of the same user.
        assert "FLEET_EVAL_KEY_FD" not in ps, ps
    else:
        assert "FLEET_EVAL_KEY_FD" in ps                            # env carries the fd NUMBER, never the key
    s.close()
    assert FAKE_KEY not in s.stderr()
    for f in world["root"].rglob("*"):
        if f.is_file():
            assert FAKE_KEY.encode() not in f.read_bytes(), f


def test_probe_in_server_process_cleanup_embed_and_key(world):
    """Spy in the real server module: janitors never run, no embedding call, key only via the accessor."""
    code = """
import importlib.util, sys, json, urllib.request, subprocess, os
sys.argv = ["loop-gov-mcp.py", "--role", "loop-governance"]
def boom(*a, **k): raise AssertionError("network/subprocess used")
urllib.request.urlopen = boom
subprocess.run = boom
spec = importlib.util.spec_from_file_location("lgm", %r)
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
out = {"cleanup": m._run_cleanup(None), "embed": m._embed("x"), "key_ok": m._reviewer_api_key() == %r,
       "key_in_env": any(%r in v for v in os.environ.values()),
       "paths": [str(m.LOOP_DB), str(m.CONFIG_PATH), str(m.CACHE_DB), str(m.GOVERNANCE_STATE_DIR), str(m.DAEMON_STAMP)],
       "tmpl": m._review_template_text(m.Path(%r))[:20], "envfile": m._env_value("NOPE", "dflt")}
print(json.dumps(out))
""" % (str(SERVER), FAKE_KEY, FAKE_KEY, str(world["ws"]))
    r, wfd = os.pipe()
    os.write(wfd, FAKE_KEY.encode())
    os.close(wfd)
    env = dict(base_env(world, "llm"), FLEET_EVAL_KEY_FD=str(r))
    p = subprocess.run([sys.executable, "-I", "-c", code], env=env, cwd=str(REPO), pass_fds=(r,),
                       capture_output=True, text=True, timeout=120)
    os.close(r)
    assert p.returncode == 0, p.stderr[-800:]
    out = json.loads(p.stdout.strip().splitlines()[-1])
    assert out["cleanup"] == "" and out["embed"] is None and out["key_ok"] and not out["key_in_env"]
    root = str(world["root"].resolve())
    assert all(x.startswith(root + os.sep) for x in out["paths"]), out["paths"]
    assert out["tmpl"] and out["envfile"] == "dflt"
    assert FAKE_KEY not in p.stdout and FAKE_KEY not in p.stderr
    assert not (world["root"] / ".steadfaste-fleet").exists()


def test_tools_refuse_config_set_and_foreign_repo_and_nothing_leaks_outside_root(world, tmp_path):
    sentinel = tmp_path / "realhome"
    (sentinel / ".steadfaste-fleet").mkdir(parents=True)
    (sentinel / ".steadfaste-fleet" / "marker").write_text("untouched")
    before = sorted(str(p) for p in sentinel.rglob("*"))
    elsewhere = _git_repo(tmp_path / "elsewhere")
    s = Srv(base_env(world, "off"))
    s.start()
    wait_ready(world["root"])
    assert s.tool("config_set", key="a.b", value=1).startswith("Cannot change governance config")
    assert "Cannot use repo_path" in s.tool("begin_change", task_id="t", description="d", repo_path=str(elsewhere))
    assert "Cannot use repo" in s.tool("check_repo_lock", repo_path=str(elsewhere))
    out = s.tool("begin_change", task_id="t1", description="d", repo_path=str(world["ws"]))
    assert out.startswith("🔒 Governance session started"), out
    assert (world["root"] / "data" / "loop-governance.db").is_file()
    s.close()
    assert sorted(str(p) for p in sentinel.rglob("*")) == before
    assert not (world["root"] / ".steadfaste-fleet").exists()
    assert not (world["root"] / ".hermes").exists()

