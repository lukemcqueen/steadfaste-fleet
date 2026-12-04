#!/usr/bin/env python3
"""Fleet eval mode (FLEET_EVAL_ROOT) — docs/design/eval-mode.md.

Eval mode lets the arena run the governance loop for a contestant agent with
ALL governance state under a per-cell directory, so a measurement never reads
or writes the operator's real fleet state. These tests pin the contract the
design names, fleet side. The arena-side tests live in the arena repo.

Deviations from the arena launcher, per run (design: Required tests, base flow):

    | Run                               | Deviations                                  |
    |-----------------------------------|---------------------------------------------|
    | every run                         | 1. HOME = a fake sentinel home              |
    |                                   | 2. PATH prefixed with a dir holding fake jev|
    | read-side run                     | 1, 2 + 3. FLEET_OLLAMA_URL = test listener  |
    | FLEET_DEPLOY_HOME test (2) run    | 1, 2 + 4. FLEET_DEPLOY_HOME added           |
    | (g), key-not-inheritable, llm runs| 1, 2 only                                   |

Implementation deviations from the design (each recorded here and in the commit):

    A. HOME is set by a module-scoped fixture in this file, not the fleet-wide
       conftest, so the other test files are unaffected.
    B. FLEET_ENV_FILE is checked with fleet_lib.envfile.env_file_has (presence),
       not env_file_value, so a present-but-EMPTY key name is refused too.
    C. Backend `off` records "review skipped (eval)" only where a review would
       have run (past the size/A0 skip), so `off` and `llm` differ only there.
    D. The governed repo must have a push base: an origin ref at a non-root
       commit. Without one the push range resolves empty and a wide change closes
       with NO reviewer call, silently weakening the level under test. The arena
       builds each workspace as root commit -> task commit, origin/main at the
       task commit (test_repo_without_push_base_refused).

No test imports loop-gov-mcp.py into this pytest process: every server run is a
subprocess with a temp HOME (design: "normal-mode tests never touch the
operator's real state").
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
_SCRIPTS = _REPO / "ops" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from fleet_lib import paths  # noqa: E402

SERVER = _REPO / "mcp-servers" / "loop-gov-mcp.py"


@pytest.fixture(autouse=True, scope="module")
def _temp_home_for_module(tmp_path_factory):
    """Prevention, not detection: everything in this module runs with HOME set
    to a temp dir and FLEET_DEPLOY_HOME unset, so even an accidental in-process
    import binds import-time paths under that temp home."""
    home = tmp_path_factory.mktemp("eval-mode-home")
    saved = {k: os.environ.get(k) for k in ("HOME", "FLEET_DEPLOY_HOME", "FLEET_EVAL_ROOT")}
    os.environ["HOME"] = str(home)
    os.environ.pop("FLEET_DEPLOY_HOME", None)
    os.environ.pop("FLEET_EVAL_ROOT", None)
    yield home
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(autouse=True)
def _server_never_imported_in_process():
    yield
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if f and Path(f).resolve() == SERVER.resolve():
            pytest.fail(f"loop-gov-mcp.py was imported in the pytest process as {name!r}")


# ── fleet_lib.paths: eval_root() refusal order ───────────────────────────────

def _layout(tmp_path):
    """A fake passwd home with the real-home locations, and a code tree."""
    ph = tmp_path / "pwhome"
    for d in (".steadfaste-fleet", ".hermes", "steadfaste-fleet"):
        (ph / d).mkdir(parents=True)
    code = tmp_path / "code-tree"
    code.mkdir()
    return ph, code


def _er(env, ph, code):
    return paths.eval_root(env=env, passwd_home=ph, code_tree=code)


def _case_insensitive(d: Path) -> bool:
    probe = d / "CaseProbe"
    probe.mkdir()
    try:
        return (d / "caseprobe").exists()
    finally:
        probe.rmdir()


@pytest.mark.parametrize("variant", [".Steadfaste-Fleet", ".HERMES", "Steadfaste-Fleet",
                                     ".STEADFASTE-FLEET/data"])
def test_eval_root_case_variant_of_real_state_is_refused(tmp_path, variant):
    """macOS volumes are case-insensitive: ~/.Steadfaste-Fleet IS the real state dir.
    resolve() does not canonicalise case, so the guard must not compare raw strings."""
    ph, code = _layout(tmp_path)
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive filesystem")
    (ph / ".steadfaste-fleet" / "data").mkdir()
    with pytest.raises(paths.EvalRootRefused):
        _er({"FLEET_EVAL_ROOT": str(ph / variant)}, ph, code)


def test_overlap_guard_by_identity_and_case(tmp_path):
    a = tmp_path / "Real"
    (a / "inner").mkdir(parents=True)
    assert paths._overlaps(a / "inner", a) and paths._overlaps(a, a / "inner")
    assert paths._overlaps(Path(str(a).upper()), a)                 # case variant
    sib = tmp_path / "Real-sibling"
    sib.mkdir()
    assert not paths._overlaps(sib, a) and not paths._overlaps(a, sib)   # a shared prefix is not overlap
    link = tmp_path / "alias"
    link.symlink_to(a)
    assert paths._overlaps(link.resolve(), a)


def test_eval_root_unset_is_none(tmp_path):
    ph, code = _layout(tmp_path)
    assert _er({}, ph, code) is None


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_eval_root_empty_is_refused_not_cwd(tmp_path, value):
    ph, code = _layout(tmp_path)
    with pytest.raises(paths.EvalRootRefused, match="empty"):
        _er({"FLEET_EVAL_ROOT": value}, ph, code)


def test_eval_root_missing_dir_refused(tmp_path):
    ph, code = _layout(tmp_path)
    with pytest.raises(paths.EvalRootRefused, match="existing directory"):
        _er({"FLEET_EVAL_ROOT": str(tmp_path / "nope")}, ph, code)


def test_eval_root_file_refused(tmp_path):
    ph, code = _layout(tmp_path)
    f = tmp_path / "f"
    f.write_text("x")
    with pytest.raises(paths.EvalRootRefused, match="existing directory"):
        _er({"FLEET_EVAL_ROOT": str(f)}, ph, code)


def test_eval_root_not_owned_refused(tmp_path, monkeypatch):
    ph, code = _layout(tmp_path)
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(paths.os, "getuid", lambda: os.stat(root).st_uid + 1)
    with pytest.raises(paths.EvalRootRefused, match="owned"):
        _er({"FLEET_EVAL_ROOT": str(root)}, ph, code)


def test_eval_root_good(tmp_path):
    ph, code = _layout(tmp_path)
    root = tmp_path / "root"
    root.mkdir()
    assert _er({"FLEET_EVAL_ROOT": str(root)}, ph, code) == root.resolve()


@pytest.mark.parametrize("loc", ["a", "b", "c"])
@pytest.mark.parametrize("rel", ["is", "inside", "contains"])
def test_eval_root_refuses_real_home_locations(tmp_path, loc, rel):
    ph, code = _layout(tmp_path)
    target = {"a": ph / ".steadfaste-fleet", "b": ph / ".hermes", "c": ph / "steadfaste-fleet"}[loc]
    if rel == "is":
        root = target
    elif rel == "inside":
        root = target / "sub"
        root.mkdir()
    else:
        root = ph            # contains all of a, b, c
    with pytest.raises(paths.EvalRootRefused, match=r"\b3[abc]\b"):
        _er({"FLEET_EVAL_ROOT": str(root)}, ph, code)


def test_eval_root_first_match_names_the_error(tmp_path):
    """The passwd home contains a, b and c: the first in order (3a) is named."""
    ph, code = _layout(tmp_path)
    with pytest.raises(paths.EvalRootRefused, match=r"\b3a\b"):
        _er({"FLEET_EVAL_ROOT": str(ph)}, ph, code)


def test_eval_root_symlink_followed(tmp_path):
    ph, code = _layout(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(ph / ".hermes")
    with pytest.raises(paths.EvalRootRefused, match=r"\b3b\b"):
        _er({"FLEET_EVAL_ROOT": str(link)}, ph, code)


@pytest.mark.parametrize("var", ["FLEET_DEPLOY_HOME", "FLEET_EVAL_REFUSE_DEPLOY_HOME"])
def test_eval_root_refuses_deploy_home_3d(tmp_path, var):
    ph, code = _layout(tmp_path)
    deploy = tmp_path / "deploy"
    (deploy / "cell").mkdir(parents=True)
    with pytest.raises(paths.EvalRootRefused, match=r"\b3d\b"):
        _er({"FLEET_EVAL_ROOT": str(deploy / "cell"), var: str(deploy)}, ph, code)


def test_eval_root_refuses_code_tree_3e(tmp_path):
    ph, code = _layout(tmp_path)
    (code / "x").mkdir()
    with pytest.raises(paths.EvalRootRefused, match=r"\b3e\b"):
        _er({"FLEET_EVAL_ROOT": str(code / "x")}, ph, code)


@pytest.mark.parametrize("rel", ["inside", "contains"])
def test_eval_root_refuses_governed_repo_3f(tmp_path, rel):
    ph, code = _layout(tmp_path)
    cell = tmp_path / "cell"
    ws = cell / "work"
    ws.mkdir(parents=True)
    root = (ws / "gov") if rel == "inside" else cell
    root.mkdir(exist_ok=True)
    with pytest.raises(paths.EvalRootRefused, match=r"\b3f\b"):
        _er({"FLEET_EVAL_ROOT": str(root), "FLEET_SESSION_REPO": str(ws)}, ph, code)


def test_eval_root_sibling_of_workspace_accepted(tmp_path):
    """The arena layout: <cell>/work and <cell>/governance-<token> are siblings."""
    ph, code = _layout(tmp_path)
    cell = tmp_path / "cell"
    (cell / "work").mkdir(parents=True)
    root = cell / ("governance-" + "0" * 32)
    root.mkdir()
    assert _er({"FLEET_EVAL_ROOT": str(root), "FLEET_SESSION_REPO": str(cell / "work")},
               ph, code) == root.resolve()


def test_eval_root_default_lookups_are_real(tmp_path):
    """Without injection the passwd home comes from pwd, not HOME (HOME is a
    temp dir in this module, so a HOME-based lookup would miss the real one)."""
    import pwd
    assert paths.passwd_home() == Path(pwd.getpwuid(os.getuid()).pw_dir)
    assert (paths.code_tree() / "ops" / "scripts" / "fleet_lib" / "paths.py").is_file()


# ── state_root / log_root ────────────────────────────────────────────────────

def test_state_and_log_roots_normal_mode(tmp_path):
    home = Path(os.environ["HOME"])
    assert paths.state_root(env={}) == home / ".steadfaste-fleet"
    assert paths.log_root(env={}) == home / ".steadfaste-fleet"
    assert paths.log_root(env={"FLEET_DEPLOY_HOME": str(tmp_path)}) == tmp_path


def test_state_and_log_roots_eval_mode(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    env = {"FLEET_EVAL_ROOT": str(root), "FLEET_DEPLOY_HOME": str(tmp_path / "elsewhere")}
    assert paths.state_root(env=env) == root.resolve()
    # FLEET_DEPLOY_HOME never redirects an eval-mode log (defence in depth)
    assert paths.log_root(env=env) == root.resolve()


def test_state_root_propagates_refusal(tmp_path):
    with pytest.raises(paths.EvalRootRefused):
        paths.state_root(env={"FLEET_EVAL_ROOT": ""})


# ── Server harness: the launcher contract, reproduced (design: Required tests) ─
#
# The fleet tests do not import the arena. They build the launcher CONTRACT from
# the design's list: `-I` argv, an allowlisted environment built from scratch,
# the git config overrides, and FLEET_EVAL_REFUSE_DEPLOY_HOME as refusal-only.

import hashlib  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402

_needs_mcp = pytest.mark.skipif(
    __import__("importlib").util.find_spec("mcp") is None,
    reason="the stdio server needs the mcp SDK (run with the fleet venv python)")

GIT_OVERRIDES = {"core.hooksPath": "/dev/null", "core.fsmonitor": "false"}


def _git(repo, *args, env=None):
    base = ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null",
            "-c", "user.name=eval-test", "-c", "user.email=eval-test@example.com"]
    return subprocess.run(base + list(args), check=True, capture_output=True, text=True,
                          env=env).stdout


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    # The server attributes the agent's commits by the repo's own identity
    # (_agent_author reads user.email), as the arena workspace sets it.
    _git(path, "config", "user.email", "eval-test@example.com")
    _git(path, "config", "user.name", "eval-test")
    # Shaped like the arena workspace (deviation D): an empty root commit, the task
    # commit on top, and origin/main at the task commit, so the push range is real.
    _git(path, "commit", "-q", "--allow-empty", "-m", "root")
    (path / "README.md").write_text("governed repo\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "task base")
    _git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return path


def _make_root(root: Path) -> Path:
    for d in ("data", "state", "logs", "tmp"):
        (root / d).mkdir(parents=True, exist_ok=True)
    return root


def _launcher_env(root: Path, repo: Path, home: Path, *, backend="off", extra=None,
                  path_prefix: Path | None = None) -> dict:
    """The arena launcher's allowlisted environment, built from scratch."""
    bindir = str(Path(sys.executable).parent)
    env = {
        "PATH": ((str(path_prefix) + ":") if path_prefix else "") + f"{bindir}:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TMPDIR": str(root / "tmp"),
        "HOME": str(home),                      # deviation 1: the sentinel home, not the root
        "FLEET_EVAL_ROOT": str(root),
        "FLEET_SESSION_REPO": str(repo),
        "FLEET_SESSION_KEY": "evaltest-key-0001",
        "AGENT_NAME": "eval-contestant",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_COUNT": str(len(GIT_OVERRIDES)),
        "ADVERSARIAL_REVIEW_BACKEND": backend,
    }
    for i, (k, v) in enumerate(GIT_OVERRIDES.items()):
        env[f"GIT_CONFIG_KEY_{i}"] = k
        env[f"GIT_CONFIG_VALUE_{i}"] = v
    env.update(extra or {})
    return {k: v for k, v in env.items() if v is not None}


def _server_argv(role: str) -> list:
    return [sys.executable, "-I", str(SERVER), "--role", role]


def _run_start(role, env, cwd, pass_fds=(), timeout=60):
    """Start the server and give it EOF at once: a refused start exits 3, a good one
    serves nothing and shuts down cleanly."""
    return subprocess.run(_server_argv(role), env=env, cwd=cwd, input="",
                          capture_output=True, text=True, timeout=timeout, pass_fds=pass_fds)


def _key_pipe(key: str = "fake-reviewer-key-0123456789") -> int:
    """A pipe holding `key`, write end closed (so read-until-EOF returns)."""
    r, w = os.pipe()
    os.write(w, key.encode())
    os.close(w)
    return r


class Mcp:
    """A minimal stdio JSON-RPC client for the MCP server (newline-delimited JSON)."""

    def __init__(self, role, env, cwd, pass_fds=()):
        self.p = subprocess.Popen(_server_argv(role), env=env, cwd=cwd, pass_fds=pass_fds,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, bufsize=1)
        self._id = 0
        init = self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "eval-mode-test", "version": "0"}})
        assert "result" in init, init
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _send(self, msg):
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()

    def request(self, method, params=None):
        self._id += 1
        self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}})
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise AssertionError("server closed stdout; stderr:\n" + self.p.stderr.read())
            msg = json.loads(line)
            if msg.get("id") == self._id:
                return msg

    def call(self, name, **arguments):
        msg = self.request("tools/call", {"name": name, "arguments": arguments})
        assert "result" in msg, msg
        return "\n".join(c.get("text", "") for c in msg["result"]["content"])

    def close(self, timeout=60):
        self.p.stdin.close()
        rc = self.p.wait(timeout=timeout)
        err = self.p.stderr.read()
        self.p.stdout.close()
        self.p.stderr.close()
        return rc, err


@pytest.fixture
def cell(tmp_path):
    """A cell like the arena's: <cell>/work (governed repo), <cell>/governance-<token>,
    a sentinel home, and an empty cwd for the server."""
    c = tmp_path / "cell"
    repo = _make_repo(c / "work")
    root = _make_root(c / ("governance-" + "a" * 32))
    home = tmp_path / "sentinel-home"
    for d in (".steadfaste-fleet/data", ".steadfaste-fleet/state", ".steadfaste-fleet/logs",
              ".hermes", "steadfaste-fleet"):
        (home / d).mkdir(parents=True)
    (home / ".steadfaste-fleet" / "data" / "sentinel.txt").write_text("do not touch\n")
    (home / ".hermes" / "sentinel.txt").write_text("do not touch\n")
    cwd = tmp_path / "empty-cwd"
    cwd.mkdir()
    return {"repo": repo, "root": root, "home": home, "cwd": cwd, "tmp": tmp_path}


def _refused(proc) -> str:
    lines = [ln for ln in proc.stderr.splitlines() if ln.startswith("eval-start-refused: ")]
    assert proc.returncode == 3, (proc.returncode, proc.stderr[-2000:])
    assert len(lines) == 1, proc.stderr[-2000:]
    return lines[0]


# ── Fail-closed starts (design list items 1-10) ─────────────────────────────

_LLM_OK = {"ADVERSARIAL_REVIEW_API_KEY_ENV": "EVAL_REVIEW_KEY",
           "ADVERSARIAL_REVIEWER_MODEL": "stub/heavy", "ADVERSARIAL_REVIEW_LIGHT_MODEL": "stub/light"}


@_needs_mcp
@pytest.mark.parametrize("case,backend,extra,fd,expect", [
    ("1 AGENT_NAME", "off", {"AGENT_NAME": None}, False, "AGENT_NAME is required"),
    ("1 FLEET_SESSION_KEY", "off", {"FLEET_SESSION_KEY": None}, False, "FLEET_SESSION_KEY is required"),
    ("1 FLEET_SESSION_REPO", "off", {"FLEET_SESSION_REPO": None}, False, "FLEET_SESSION_REPO is required"),
    ("2 backend unset", None, {}, False, "ADVERSARIAL_REVIEW_BACKEND is unset"),
    ("3 backend unset with fd", None, {}, True, "key fd with backend <unset>"),
    ("4 claude", "claude", {}, False, "'claude' is refused in eval mode"),
    ("4 agent", "agent", {}, False, "'agent' is refused in eval mode"),
    ("4 unknown", "bogus", {}, False, "'bogus' is refused in eval mode"),
    ("5 off with fd", "off", {}, True, "key fd with backend off"),
    ("6 llm no key name", "llm", {**_LLM_OK, "ADVERSARIAL_REVIEW_API_KEY_ENV": None}, True,
     "ADVERSARIAL_REVIEW_API_KEY_ENV is required"),
    ("7 llm no heavy model", "llm", {**_LLM_OK, "ADVERSARIAL_REVIEWER_MODEL": None}, True,
     "ADVERSARIAL_REVIEWER_MODEL is required"),
    ("7 llm no light model", "llm", {**_LLM_OK, "ADVERSARIAL_REVIEW_LIGHT_MODEL": None}, True,
     "ADVERSARIAL_REVIEW_LIGHT_MODEL is required"),
    ("8 llm no fd", "llm", _LLM_OK, False, "FLEET_EVAL_KEY_FD is missing"),
    ("9 key name in env", "llm", {**_LLM_OK, "EVAL_REVIEW_KEY": "fake-reviewer-key-0123456789"},
     True, "EVAL_REVIEW_KEY is present in the environment"),
])
def test_fail_closed_starts(cell, case, backend, extra, fd, expect):
    env = _launcher_env(cell["root"], cell["repo"], cell["home"], backend=backend, extra=extra)
    assert ("ADVERSARIAL_REVIEW_BACKEND" in env) == (backend is not None)
    fds = ()
    if fd:
        r = _key_pipe()
        env["FLEET_EVAL_KEY_FD"] = str(r)
        fds = (r,)
    try:
        proc = _run_start("loop-governance", env, cell["cwd"], pass_fds=fds)
    finally:
        for r in fds:
            os.close(r)
    assert expect in _refused(proc), case
    assert not list(cell["root"].glob("ready-*.json")), case


@_needs_mcp
@pytest.mark.parametrize("kind", ["missing", "directory", "fifo", "unreadable", "defines-name"])
def test_fail_closed_env_file_with_llm(cell, kind):
    f = cell["tmp"] / "fleet.env"
    if kind == "directory":
        f.mkdir()
    elif kind == "fifo":
        os.mkfifo(f)
    elif kind == "unreadable":
        f.write_text("OTHER=1\n")
        f.chmod(0)
    elif kind == "defines-name":
        f.write_text("EVAL_REVIEW_KEY=\n")       # present but EMPTY still refuses
    r = _key_pipe()
    env = _launcher_env(cell["root"], cell["repo"], cell["home"], backend="llm",
                        extra={**_LLM_OK, "FLEET_ENV_FILE": str(f), "FLEET_EVAL_KEY_FD": str(r)})
    try:
        proc = _run_start("loop-governance", env, cell["cwd"], pass_fds=(r,))
    finally:
        os.close(r)
        if kind == "unreadable":
            f.chmod(0o600)
    line = _refused(proc)
    assert ("EVAL_REVIEW_KEY is defined in FLEET_ENV_FILE" in line) if kind == "defines-name" \
        else ("FLEET_ENV_FILE" in line), line


@_needs_mcp
def test_off_with_bad_env_file_still_starts(cell):
    """The name check runs only for llm: `off` treats a bad FLEET_ENV_FILE as absent."""
    env = _launcher_env(cell["root"], cell["repo"], cell["home"], backend="off",
                        extra={"FLEET_ENV_FILE": str(cell["tmp"] / "missing.env")})
    proc = _run_start("loop-governance", env, cell["cwd"])
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert (cell["root"] / "ready-loop-governance.json").is_file()


@_needs_mcp
@pytest.mark.parametrize("value", ["x", "1", "0", "2", "-1", "99"])
def test_invalid_key_fd_refused_in_eval_mode(cell, value):
    env = _launcher_env(cell["root"], cell["repo"], cell["home"], backend="llm",
                        extra={**_LLM_OK, "FLEET_EVAL_KEY_FD": value})
    assert "invalid key fd" in _refused(_run_start("loop-governance", env, cell["cwd"]))


@_needs_mcp
def test_key_fd_not_a_pipe_refused(cell):
    f = open(cell["tmp"] / "regular-file", "w+")
    try:
        env = _launcher_env(cell["root"], cell["repo"], cell["home"], backend="llm",
                            extra={**_LLM_OK, "FLEET_EVAL_KEY_FD": str(f.fileno())})
        assert "invalid key fd" in _refused(
            _run_start("loop-governance", env, cell["cwd"], pass_fds=(f.fileno(),)))
    finally:
        f.close()


@_needs_mcp
def test_empty_key_pipe_refused(cell):
    r = _key_pipe("")
    env = _launcher_env(cell["root"], cell["repo"], cell["home"], backend="llm",
                        extra={**_LLM_OK, "FLEET_EVAL_KEY_FD": str(r)})
    try:
        assert "key fd is empty" in _refused(
            _run_start("loop-governance", env, cell["cwd"], pass_fds=(r,)))
    finally:
        os.close(r)


@_needs_mcp
@pytest.mark.parametrize("root_value", [None, "", "  "])
def test_key_fd_outside_eval_mode_refused_and_nothing_created(tmp_path, root_value):
    """Third unset-mode run: the fd set with FLEET_EVAL_ROOT unset/empty exits before
    any module-level work — no log, no DB, no state dir under the temp HOME."""
    home = tmp_path / "home"
    home.mkdir()
    r = _key_pipe()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "FLEET_EVAL_KEY_FD": str(r),
           "ADVERSARIAL_REVIEW_BACKEND": "llm"}
    if root_value is not None:
        env["FLEET_EVAL_ROOT"] = root_value
    try:
        proc = _run_start("loop-governance", env, tmp_path, pass_fds=(r,))
    finally:
        os.close(r)
    assert "key fd outside eval mode" in _refused(proc)
    assert list(home.rglob("*")) == []


def test_invalid_key_fd_outside_eval_mode_never_closes_stdout(tmp_path):
    """FLEET_EVAL_KEY_FD=1 with eval mode off: refused as invalid, and fd 1 survives
    (observed in-process: fstat(1) before and after running the file)."""
    home = tmp_path / "home"
    home.mkdir()
    code = (
        "import os, sys, runpy\n"
        "before = os.fstat(1)\n"
        "try:\n"
        f"    runpy.run_path({str(SERVER)!r}, run_name='__eval_fd_test__')\n"
        "    code = 0\n"
        "except SystemExit as e:\n"
        "    code = e.code\n"
        "after = os.fstat(1)\n"
        "same = (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)\n"
        "sys.stderr.write(f'RESULT code={code} same={same}\\n')\n"
    )
    for value in ("1", "x"):
        proc = subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path, text=True,
                              capture_output=True, timeout=60,
                              env={"PATH": "/usr/bin:/bin", "HOME": str(home),
                                   "FLEET_EVAL_KEY_FD": value})
        assert "eval-start-refused: invalid key fd" in proc.stderr, proc.stderr[-2000:]
        assert "RESULT code=3 same=True" in proc.stderr, proc.stderr[-2000:]
    assert list(home.rglob("*")) == []


# ── A good start: ready marker, eval_mode flag, clean shutdown ───────────────

@_needs_mcp
@pytest.mark.parametrize("role", ["loop-governance", "review"])
def test_good_start_ready_flag_and_clean_shutdown(cell, role):
    env = _launcher_env(cell["root"], cell["repo"], cell["home"])
    m = Mcp(role, env, cell["cwd"])
    tools = {t["name"] for t in m.request("tools/list")["result"]["tools"]}
    assert ("begin_change" in tools) == (role == "loop-governance")
    ready = json.loads((cell["root"] / f"ready-{role}.json").read_text())
    assert ready["role"] == role and ready["pid"] == m.p.pid and len(ready["fleet_commit"]) == 40
    # A served call and a role-refused call both carry the flag.
    served, refused = ("cycle_stats", "begin_change") if role == "review" \
        else ("check_lock", "cycle_stats")
    assert '{"eval_mode": true}' in m.call(served)
    out = m.call(refused, task_id="x", description="x")
    assert "is not exposed" in out and '{"eval_mode": true}' in out
    rc, err = m.close()
    assert rc == 0, err[-2000:]
    log = (cell["root"] / "logs" / "loop-governance.log").read_text()
    assert "eval-shutdown: clean" in log


@_needs_mcp
def test_client_hangup_is_a_clean_shutdown(cell):
    """codex exits without reading the last reply: the server's flush hits a closed
    pipe. That is the client leaving, not a server fault (seen live in the arena):
    the log says clean and the exit code is 0. A real error still says error."""
    env = _launcher_env(cell["root"], cell["repo"], cell["home"])
    m = Mcp("loop-governance", env, cell["cwd"])
    m.p.stdout.close()                       # the client stops reading...
    for i in range(50):                      # ...while replies are still owed
        try:
            m._send({"jsonrpc": "2.0", "id": 1000 + i, "method": "tools/list", "params": {}})
        except BrokenPipeError:
            break
    m.p.stdin.close()
    rc = m.p.wait(timeout=60)
    err = m.p.stderr.read()
    m.p.stderr.close()
    log = (cell["root"] / "logs" / "loop-governance.log").read_text()
    assert "eval-shutdown: clean (client closed the pipe)" in log, err[-2000:]
    assert "eval-shutdown: error" not in log and rc == 0


def test_only_client_hangup_classifier():
    from fleet_lib.eval_mode import only_client_hangup as f
    assert f(BrokenPipeError()) and f(ConnectionResetError())
    assert f(ExceptionGroup("g", [BrokenPipeError(), ExceptionGroup("h", [ConnectionResetError()])]))
    assert not f(ExceptionGroup("g", [BrokenPipeError(), ValueError()]))
    assert not f(RuntimeError()) and not f(OSError())


def _non_git_copy(tmp_path) -> Path:
    """The server and fleet_lib copied OUT of git: code_tree() resolves to the copy,
    whose HEAD cannot be read (no commit to attribute a measurement to)."""
    import shutil
    dst = tmp_path / "fleet-copy"
    ign = shutil.ignore_patterns("__pycache__", ".git")
    shutil.copytree(_REPO / "mcp-servers", dst / "mcp-servers", ignore=ign)
    shutil.copytree(_REPO / "ops" / "scripts", dst / "ops" / "scripts", ignore=ign)
    shutil.copytree(_REPO / "docs" / "templates", dst / "docs" / "templates", ignore=ign)
    probe = subprocess.run(["git", "-C", str(dst), "rev-parse", "HEAD"], capture_output=True, text=True)
    assert probe.returncode != 0, "the copy must not sit inside a git work tree"
    return dst


@_needs_mcp
def test_start_refuses_without_a_fleet_commit(cell, tmp_path):
    """The ready marker records the fleet commit a run measured: an unreadable HEAD
    is a start refusal (contract ii), never a ready marker with a blank commit."""
    copy = _non_git_copy(tmp_path)
    env = _launcher_env(cell["root"], cell["repo"], cell["home"])
    p = subprocess.run([sys.executable, "-I", str(copy / "mcp-servers" / "loop-gov-mcp.py"),
                        "--role", "loop-governance"], env=env, cwd=cell["cwd"], input="",
                       capture_output=True, text=True, timeout=60)
    assert "no resolvable git HEAD" in _refused(p)
    assert not list(cell["root"].glob("ready-*"))


def test_cli_init_refuses_without_a_fleet_commit(tmp_path):
    copy = _non_git_copy(tmp_path)
    repo, root = _fresh_cell(tmp_path)
    p = _cli(["init", root, "--governed-repo", repo], root, tmp_path,
             script=copy / "ops" / "scripts" / "fleet_lib" / "eval_mode.py")
    assert p.returncode == 3 and "no resolvable git HEAD" in p.stderr, p.stderr[-2000:]
    assert list(root.iterdir()) == []          # refused BEFORE creating the layout


@_needs_mcp
def test_eval_root_refusal_at_start(cell):
    """A refused root (here: inside the governed repo, 3f) never falls back."""
    bad = cell["repo"] / "gov"
    bad.mkdir()
    env = _launcher_env(bad, cell["repo"], cell["home"])
    assert "(step 3f)" in _refused(_run_start("loop-governance", env, cell["cwd"]))


@_needs_mcp
def test_refuse_deploy_home_on_the_server(cell):
    """3d, fleet side: an eval root inside FLEET_EVAL_REFUSE_DEPLOY_HOME is refused."""
    env = _launcher_env(cell["root"], cell["repo"], cell["home"],
                        extra={"FLEET_EVAL_REFUSE_DEPLOY_HOME": str(cell["root"].parent)})
    assert "(step 3d)" in _refused(_run_start("loop-governance", env, cell["cwd"]))


# ── Unset FLEET_EVAL_ROOT = today's paths exactly ────────────────────────────

_PRINT_GLOBALS = (
    "import json, runpy, sys\n"
    "g = runpy.run_path(sys.argv[1], run_name='__paths_probe__')\n"
    "h = g['_file_handler'].baseFilename if '_file_handler' in g else ''\n"
    "print(json.dumps({k: str(g[k]) for k in ('LOOP_DB','CONFIG_PATH','CACHE_DB',"
    "'GOVERNANCE_STATE_DIR','FORCE_AUDIT_PATH','DAEMON_STAMP','OLLAMA_URL','EVAL_MODE')}"
    " | {'LOG': h}))\n"
)


@pytest.mark.parametrize("deploy", [False, True])
def test_unset_mode_is_todays_paths(tmp_path, deploy):
    home = tmp_path / "home"
    home.mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home)}
    dh = tmp_path / "deploy"
    if deploy:
        env["FLEET_DEPLOY_HOME"] = str(dh)
    proc = subprocess.run([sys.executable, "-I", "-c", _PRINT_GLOBALS, str(SERVER)], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    g = json.loads(proc.stdout.strip().splitlines()[-1])
    base = home / ".steadfaste-fleet"
    assert g == {
        "LOOP_DB": str(base / "data" / "loop-governance.db"),
        "CONFIG_PATH": str(base / "data" / "loop-governance-config.json"),
        "CACHE_DB": str(base / "data" / "session-embeddings.db"),
        "GOVERNANCE_STATE_DIR": str(base / "state"),
        "FORCE_AUDIT_PATH": str(base / "state" / "force-acquire-audit.json"),
        "DAEMON_STAMP": str(base / "state" / "loop-gov-daemon.json"),
        "OLLAMA_URL": "http://localhost:11434/api/embeddings",
        "EVAL_MODE": "False",
        "LOG": str((dh if deploy else base) / "logs" / "loop-governance.log"),
    }


def test_eval_mode_paths_all_under_root(cell):
    env = _launcher_env(cell["root"], cell["repo"], cell["home"],
                        extra={"FLEET_DEPLOY_HOME": str(cell["tmp"] / "deploy-elsewhere")})
    proc = subprocess.run([sys.executable, "-I", "-c", _PRINT_GLOBALS, str(SERVER)],
                          cwd=cell["cwd"], env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    g = json.loads(proc.stdout.strip().splitlines()[-1])
    root = cell["root"].resolve()
    assert g.pop("EVAL_MODE") == "True"
    g.pop("OLLAMA_URL")
    for k, v in g.items():
        assert Path(v).is_relative_to(root), (k, v)


# ── Containment: the path v1 uses, sentinel home, both roles ─────────────────

def _snapshot(tree: Path) -> dict:
    """Recursive per-file (mtime_ns, size, sha256), dirs included as entries."""
    snap = {}
    for p in sorted(tree.rglob("*")):
        st = p.lstat()
        if p.is_file() and not p.is_symlink():
            snap[str(p.relative_to(tree))] = (st.st_mtime_ns, st.st_size,
                                              hashlib.sha256(p.read_bytes()).hexdigest())
        else:
            snap[str(p.relative_to(tree))] = ("dir-or-link", st.st_mtime_ns)
    return snap


def _diff_snap(a: dict, b: dict) -> list:
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


def _fake_jev_dir(tmp: Path) -> tuple[Path, Path]:
    d = tmp / "fakebin"
    d.mkdir(exist_ok=True)
    rec = tmp / "jev-invocations.txt"
    j = d / "jev"
    j.write_text(f"#!/bin/sh\necho \"$@\" >> {rec}\necho '{{}}'\n")
    j.chmod(0o755)
    return d, rec


def _complex_commit(repo: Path, tag: str) -> None:
    """4 files, 60+ lines: crosses COMPLEXITY_FILE/LINE_THRESHOLD (3 files / 50 lines).

    The server finds the cycle's base with `rev-list --before=<started_at>` at
    whole-second resolution, so commit strictly after begin_change's second."""
    import time
    time.sleep(1.1)
    for i in range(4):
        (repo / f"{tag}_{i}.py").write_text("".join(f"x_{i}_{n} = {n}\n" for n in range(16)))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"{tag}: a complex change")


@_needs_mcp
def test_containment_flow_both_roles(cell):
    repo, root, home = cell["repo"], cell["root"], cell["home"]
    fakebin, jev_rec = _fake_jev_dir(cell["tmp"])
    env = _launcher_env(root, repo, home, path_prefix=fakebin)
    home0 = _snapshot(home)
    git0 = _snapshot(repo / ".git")

    m = Mcp("loop-governance", env, cell["cwd"])
    began = m.call("begin_change", task_id="eval-t1",
                   description="containment flow: a complex change in the governed repo")
    assert "eval-t1" in began and '{"eval_mode": true}' in began, began
    assert _diff_snap(git0, _snapshot(repo / ".git")) == [], "begin_change touched .git"

    _complex_commit(repo, "t1")                        # the test's own git write ...
    git1 = _snapshot(repo / ".git")                    # ... so re-baseline after it

    ended = m.call("end_change", task_id="eval-t1", note="verified: containment test commit",
                   completeness=8, quality=8, progress=8)
    assert '{"eval_mode": true}' in ended, ended
    assert "refus" not in ended.lower() and "cannot close" not in ended.lower(), ended
    assert _diff_snap(git1, _snapshot(repo / ".git")) == [], "end_change touched .git"
    rc, err = m.close()
    assert rc == 0, err[-2000:]

    r = Mcp("review", env, cell["cwd"])
    for tool, args in (("cycle_stats", {}), ("cycle_query", {"task_id": "eval-t1"}),
                       ("session_identity", {}), ("cache_search", {"query": "anything"})):
        out = r.call(tool, **args)
        assert '{"eval_mode": true}' in out, (tool, out)
    assert "cache_search is disabled" in r.call("cache_search", query="x")
    rc, err = r.close()
    assert rc == 0, err[-2000:]

    # Nothing outside the eval root changed: the sentinel home, the cwd, the work tree.
    assert _diff_snap(home0, _snapshot(home)) == []
    assert list(cell["cwd"].iterdir()) == []
    assert _git(repo, "status", "--porcelain") == ""
    assert not jev_rec.exists(), "eval mode must never run `jev`"

    # And the state is where it should be: the cycle, scored, and the skipped review.
    import sqlite3
    con = sqlite3.connect(root / "data" / "loop-governance.db")
    try:
        cyc = con.execute("SELECT id, completeness, quality, progress FROM loop_cycles "
                          "WHERE task_id='eval-t1'").fetchall()
        assert cyc and cyc[-1][1:] == (8, 8, 8), cyc
        rev = con.execute("SELECT verdict, summary FROM adversarial_reviews WHERE cycle_id=?",
                          (cyc[-1][0],)).fetchall()
        assert rev == [("SKIPPED", "review skipped (eval)")], rev
    finally:
        con.close()
    for p in root.rglob("*"):
        assert p.resolve().is_relative_to(root.resolve())


def test_eval_mode_tempdir_under_root(cell):
    env = _launcher_env(cell["root"], cell["repo"], cell["home"])
    proc = subprocess.run([sys.executable, "-I", "-c", "import tempfile; print(tempfile.gettempdir())"],
                          env=env, cwd=cell["cwd"], capture_output=True, text=True, timeout=30)
    assert Path(proc.stdout.strip()).resolve() == (cell["root"] / "tmp").resolve()


@_needs_mcp
def test_off_records_skip_only_for_a_change_that_would_be_reviewed(cell):
    """A simple change is not reviewed in any mode, so `off` records nothing for it;
    the complex change in test_containment_flow_both_roles records SKIPPED."""
    env = _launcher_env(cell["root"], cell["repo"], cell["home"])
    m = Mcp("loop-governance", env, cell["cwd"])
    m.call("begin_change", task_id="eval-simple", description="a one-line change")
    import time
    time.sleep(1.1)                     # see _complex_commit: second-resolution base
    (cell["repo"] / "one.txt").write_text("one line\n")
    _git(cell["repo"], "add", "-A")
    _git(cell["repo"], "commit", "-q", "-m", "simple")
    m.call("end_change", task_id="eval-simple", note="verified", completeness=9, quality=9,
           progress=9)
    m.close()
    import sqlite3
    con = sqlite3.connect(cell["root"] / "data" / "loop-governance.db")
    try:
        cid = con.execute("SELECT id FROM loop_cycles WHERE task_id='eval-simple'").fetchall()[-1][0]
        has_table = con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                                "AND name='adversarial_reviews'").fetchone() == (1,)
        assert not has_table or con.execute(
            "SELECT COUNT(*) FROM adversarial_reviews WHERE cycle_id=?", (cid,)).fetchone() == (0,)
    finally:
        con.close()


# ── Backend `llm` against a stub reviewer: fake key over the fd, no billed call ─

import shutil  # noqa: E402
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

FAKE_KEY = "fake-reviewer-key-0123456789-not-a-secret"
FLEET_TEMPLATE_MARKER = "ORCHESTRATOR-ONLY PATH"          # a line of the fleet tree's template
GOVERNED_TEMPLATE_MARKER = "SENTINEL-GOVERNED-TEMPLATE-7f3a"
SENTINEL_MODELS = ("sentinel-hermes-model", "sentinel-fleetenv-model", "sentinel-router-model")


@pytest.fixture
def stub_reviewer():
    """A local chat-completions endpoint that records every request and answers CLEAN."""
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append({"path": self.path, "auth": self.headers.get("Authorization", ""),
                         "body": json.loads(body or b"{}"), "raw": body.decode("utf-8", "replace")})
            out = json.dumps({"choices": [{"message": {
                "content": '{"verdict": "CLEAN", "findings": [], "summary": "stub"}'},
                "finish_reason": "stop"}], "usage": {}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield {"url": f"http://127.0.0.1:{srv.server_address[1]}/v1", "seen": seen}
    srv.shutdown()
    srv.server_close()


def _llm_env(cell, stub, r_fd, extra=None):
    return _launcher_env(cell["root"], cell["repo"], cell["home"], backend="llm", extra={
        **_LLM_OK, "FLEET_EVAL_KEY_FD": str(r_fd),
        "ADVERSARIAL_REVIEW_BASE_URL": stub["url"], **(extra or {})})


@_needs_mcp
def test_llm_template_from_code_tree_and_models_from_env_only(cell, stub_reviewer):
    """Design tests (f) and (g), one `llm`/stub run with one complex-change close."""
    assert FLEET_TEMPLATE_MARKER in (_REPO / "docs/templates/adversarial-reviewer-prompt.md").read_text()
    home, repo = cell["home"], cell["repo"]
    # (g) sentinel model values in every file eval mode must not read.
    (home / ".hermes" / "models.env").write_text(
        f"ADVERSARIAL_REVIEWER_MODEL={SENTINEL_MODELS[0]}\n"
        f"ADVERSARIAL_REVIEW_LIGHT_MODEL={SENTINEL_MODELS[0]}\n")
    (home / "steadfaste-fleet" / ".env").write_text(
        f"ADVERSARIAL_REVIEWER_MODEL={SENTINEL_MODELS[1]}\n"
        f"ADVERSARIAL_REVIEW_LIGHT_MODEL={SENTINEL_MODELS[1]}\n")
    (home / "steadfaste-fleet" / "config").mkdir()
    (home / "steadfaste-fleet" / "config" / "router-models.json").write_text(
        json.dumps({"reviewer": SENTINEL_MODELS[2], "default": SENTINEL_MODELS[2]}))
    # (f) a sentinel template at the same relative path inside the governed repo,
    # committed BEFORE the cycle so it is not part of the reviewed diff.
    t = repo / "docs" / "templates" / "adversarial-reviewer-prompt.md"
    t.parent.mkdir(parents=True)
    t.write_text(f"{GOVERNED_TEMPLATE_MARKER}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "plant sentinel template")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")   # outside the push range

    r = _key_pipe(FAKE_KEY)
    try:
        m = Mcp("loop-governance", _llm_env(cell, stub_reviewer, r), cell["cwd"], pass_fds=(r,))
    finally:
        os.close(r)
    m.call("begin_change", task_id="eval-llm", description="a complex change judged by the stub")
    _complex_commit(repo, "llm")
    out = m.call("end_change", task_id="eval-llm", note="verified", completeness=8, quality=8,
                 progress=8)
    rc, err = m.close()
    assert rc == 0, err[-2000:]

    seen = stub_reviewer["seen"]
    assert seen, f"the stub reviewer got no request; end_change said: {out[:1500]}"
    # Not vacuous: at least one request used a pinned model, with the fd's key.
    assert any(q["body"].get("model") in ("stub/heavy", "stub/light") for q in seen), \
        [q["body"].get("model") for q in seen]
    assert all(q["auth"] == f"Bearer {FAKE_KEY}" for q in seen)
    assert all(q["path"] == "/v1/chat/completions" for q in seen)
    # (f)
    assert any(FLEET_TEMPLATE_MARKER in q["raw"] for q in seen)
    assert not any(GOVERNED_TEMPLATE_MARKER in q["raw"] for q in seen)
    # (g)
    for q in seen:
        for s in SENTINEL_MODELS:
            assert s not in q["raw"], s


def _lsof() -> str:
    path = shutil.which("lsof") or ("/usr/sbin/lsof" if Path("/usr/sbin/lsof").exists() else "")
    if not path:
        pytest.skip("lsof is not installed")
    return path


def _pipe_end_address(lsof: str, pid: int, fd: int) -> str:
    """darwin: the pipe END's own kernel address (lsof DEVICE); linux: the inode."""
    out = subprocess.run([lsof, "-a", "-p", str(pid), "-d", str(fd), "-Fdi"],
                         capture_output=True, text=True).stdout
    fields = {ln[0]: ln[1:] for ln in out.splitlines() if ln and ln[0] in "di"}
    addr = fields.get("d", "") if sys.platform == "darwin" else fields.get("i", "")
    assert addr, f"lsof gave no identity for fd {fd}: {out!r}"
    return addr


def _lsof_identities(text: str) -> set:
    """Every DEVICE (darwin) / NODE (linux) field from `lsof -F` output."""
    want = "d" if sys.platform == "darwin" else "i"
    return {ln[1:] for ln in text.splitlines() if ln[:1] == want}


@_needs_mcp
def test_reviewer_key_not_inheritable(cell, stub_reviewer):
    """Design: "Reviewer key not inheritable" — pipe identity by lsof, a forced clean
    filter, textconv and external diff drivers, and `ps eww` of the server."""
    lsof = _lsof()
    repo, tmp = cell["repo"], cell["tmp"]
    dumps = tmp / "dumps"
    dumps.mkdir()
    pidfile = tmp / "server.pid"
    driver = tmp / "driver.sh"
    driver.write_text(
        "#!/bin/sh\n"
        f"d={dumps}/$$\n"
        "env > \"$d.env\"\n"
        f"{lsof} -p $$ -Fdi > \"$d.lsof\" 2>&1\n"
        f"[ -s {pidfile} ] && ps eww -p \"$(cat {pidfile})\" > \"$d.ps\" 2>&1\n"
        "case \"$1\" in clean) cat ;; textconv) cat \"$2\" ;; *) : ;; esac\n")
    driver.chmod(0o755)
    (repo / ".gitattributes").write_text("*.dat filter=leak diff=leak\n")
    (repo / "payload.dat").write_text("v1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "tracked file under the filter attribute")
    _git(repo, "config", "filter.leak.clean", f"{driver} clean")
    _git(repo, "config", "filter.leak.smudge", "cat")
    _git(repo, "config", "diff.leak.textconv", f"{driver} textconv")
    _git(repo, "config", "diff.external", f"{driver} external")

    r = _key_pipe(FAKE_KEY)
    keepalive = os.dup(r)                  # keeps the read end's address alive (never passed)
    try:
        read_end = _pipe_end_address(lsof, os.getpid(), r)
        m = Mcp("loop-governance", _llm_env(cell, stub_reviewer, r), cell["cwd"], pass_fds=(r,))
        os.close(r)
        pidfile.write_text(str(m.p.pid))
        server_fds = subprocess.run([lsof, "-p", str(m.p.pid), "-Fdi"],
                                    capture_output=True, text=True).stdout
        assert server_fds.strip(), "lsof saw nothing for the server"
        assert read_end not in _lsof_identities(server_fds), "the server still holds the key pipe"

        m.call("begin_change", task_id="eval-leak", description="force the drivers")
        (repo / "payload.dat").write_text("v2 modified in the server-only phase\n")
        _complex_commit(repo, "leak")       # the commit's own clean runs BEFORE we look
        for f in dumps.iterdir():
            f.unlink()
        (repo / "payload.dat").write_text("v3 modified, uncommitted, for the server to clean\n")
        m.call("end_change", task_id="eval-leak", note="verified", completeness=8, quality=8,
               progress=8)
        server_fds2 = subprocess.run([lsof, "-p", str(m.p.pid), "-Fdi"],
                                     capture_output=True, text=True).stdout
        assert read_end not in _lsof_identities(server_fds2)
        rc, err = m.close()
        assert rc == 0, err[-2000:]
    finally:
        os.close(keepalive)

    envs = sorted(dumps.glob("*.env"))
    assert envs, "the forced clean filter never ran in the server phase"
    for f in dumps.iterdir():
        assert FAKE_KEY not in f.read_text(errors="replace"), f.name
    lsofs = [f for f in dumps.glob("*.lsof") if f.read_text().strip()]
    assert lsofs, "the driver recorded no lsof output"
    for f in lsofs:
        assert read_end not in _lsof_identities(f.read_text()), f.name
    pss = [f for f in dumps.glob("*.ps") if f.read_text().strip()]
    assert pss, "the driver recorded no ps eww output of the server"
    for f in pss:
        txt = f.read_text(errors="replace")
        assert "evaltest-key-0001" in txt, "positive control: ps did not show the server's env"
        assert FAKE_KEY not in txt


@_needs_mcp
@pytest.mark.parametrize("shape", ["no-origin", "origin-at-root"])
def test_repo_without_push_base_refused(tmp_path, shape):
    c = tmp_path / "cell"
    repo = c / "work"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "f.txt").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "only commit")
    if shape == "origin-at-root":
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    root = _make_root(c / ("governance-" + "b" * 32))
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    env = _launcher_env(root, repo, home)
    assert "has no push base" in _refused(_run_start("loop-governance", env, cwd))


@_needs_mcp
def test_no_ollama_connection_and_repo_walk_confined(cell):
    """Design (d) and (e): FLEET_OLLAMA_URL points at a listener that must record NO
    connection; the fake HOME holds other git repos the server must never consult."""
    import socket
    lst = socket.socket()
    lst.bind(("127.0.0.1", 0))
    lst.listen(8)
    lst.settimeout(0.2)
    port = lst.getsockname()[1]
    others = []
    for name in ("other-project", "nested/deeper/project"):
        o = _make_repo(cell["home"] / name)
        (o / "x.py").write_text("x = 1\n")
        _git(o, "add", "-A")
        _git(o, "commit", "-q", "-m", "an unrelated commit by the same author")
        others.append(o)
    others_before = {str(o): _snapshot(o / ".git") for o in others}
    env = _launcher_env(cell["root"], cell["repo"], cell["home"],
                        extra={"FLEET_OLLAMA_URL": f"http://127.0.0.1:{port}/api/embeddings"})
    m = Mcp("loop-governance", env, cell["cwd"])
    m.call("begin_change", task_id="eval-walk", description="walk and embed")
    out = m.call("check_repo_lock", repo_path=str(others[0]))
    assert "Cannot verify" in out, out
    assert "Cannot verify" not in m.call("check_repo_lock", repo_path=str(cell["repo"]))
    _complex_commit(cell["repo"], "walk")
    m.call("end_change", task_id="eval-walk", note="verified", completeness=8, quality=8, progress=8)
    rc, err = m.close()
    r = Mcp("review", env, cell["cwd"])
    r.call("cache_search", query="embed me")
    r.close()
    try:
        conn, _ = lst.accept()
        conn.close()
        raise AssertionError("eval mode connected to FLEET_OLLAMA_URL")
    except socket.timeout:
        pass
    finally:
        lst.close()
    assert rc == 0, err[-2000:]
    log = (cell["root"] / "logs" / "loop-governance.log").read_text()
    for o in others:
        assert str(o) not in log, f"the server consulted {o}"
        assert _diff_snap(others_before[str(o)], _snapshot(o / ".git")) == []



# ── fleet_lib/eval_mode.py CLI: init and summarize, in the arena's exact form ─

EVAL_CLI = _REPO / "ops" / "scripts" / "fleet_lib" / "eval_mode.py"


def _cli(args, root, tmp, extra_env=None, python=None, script=None):
    cwd = tmp / "cli-cwd"
    cwd.mkdir(exist_ok=True)
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": os.environ["HOME"],
           "FLEET_EVAL_ROOT": str(root), **(extra_env or {})}
    return subprocess.run([python or sys.executable, "-I", str(script or EVAL_CLI)] + [str(a) for a in args],
                          env=env, cwd=cwd, capture_output=True, text=True, timeout=60)


def _fresh_cell(tmp):
    c = tmp / "cell"
    repo = _make_repo(c / "work")
    root = c / ("governance-" + "c" * 32)
    root.mkdir()
    return repo, root


def test_cli_init_creates_layout(tmp_path):
    repo, root = _fresh_cell(tmp_path)
    p = _cli(["init", root, "--governed-repo", repo], root, tmp_path)
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    for d in ("data", "state", "logs", "tmp"):
        assert (root / d).is_dir(), d
    meta = json.loads((root / "eval-root.json").read_text())
    assert len(meta["fleet_commit"]) == 40 and meta["dirty"] in (True, False) and meta["created"]
    assert out["fleet_commit"] == meta["fleet_commit"]
    assert json.loads((root / "data" / "loop-governance-config.json").read_text())["version"] == 1
    again = _cli(["init", root, "--governed-repo", repo], root, tmp_path)
    assert again.returncode == 3 and "already initialised" in again.stderr


@pytest.mark.parametrize("case", ["3a", "3d", "3f", "mismatch", "unset", "no-repo-flag"])
def test_cli_init_refusals_write_nothing(tmp_path, case):
    repo, root = _fresh_cell(tmp_path)
    args, env_root, extra = ["init", root, "--governed-repo", repo], root, {}
    if case == "3a":
        # The REAL ~/.steadfaste-fleet (passwd home), refused before anything is written.
        real = paths.passwd_home() / ".steadfaste-fleet"
        if not real.is_dir():
            pytest.skip("no ~/.steadfaste-fleet on this host")
        args[1] = env_root = real
        before = sorted(p.name for p in real.iterdir())
    elif case == "3d":
        args += ["--deploy-home", root.parent]
    elif case == "3f":
        root = repo / "gov"
        root.mkdir()
        args[1] = env_root = root
    elif case == "mismatch":
        env_root = tmp_path / "elsewhere"
    elif case == "unset":
        extra = {"FLEET_EVAL_ROOT": ""}
    elif case == "no-repo-flag":
        args = ["init", root]
    p = _cli(args, env_root, tmp_path, extra_env=extra)
    assert p.returncode == 3, (p.returncode, p.stderr)
    assert p.stderr.startswith("eval-start-refused: "), p.stderr
    if case in ("3a", "3d", "3f"):
        assert f"(step {case})" in p.stderr, p.stderr
    if case == "3a":
        assert sorted(p.name for p in real.iterdir()) == before
    else:
        assert not (root / "eval-root.json").exists() and not (root / "data").exists()


@_needs_mcp
def test_cli_summarize_after_a_flow(tmp_path):
    repo, root = _fresh_cell(tmp_path)
    assert _cli(["init", root, "--governed-repo", repo], root, tmp_path).returncode == 0
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "srv-cwd"
    cwd.mkdir()
    m = Mcp("loop-governance", _launcher_env(root, repo, home), cwd)
    m.call("begin_change", task_id="sum-1", description="complex",
           acceptance_criteria=[{"id": "AC-1", "description": "it works"}], allowed_scope=["*.py"])
    _complex_commit(repo, "sum")
    m.call("end_change", task_id="sum-1", note="verified", completeness=7, quality=8, progress=9)
    m.call("begin_change", task_id="sum-2", description="left pending")
    m.call("cycle_stats")                                   # role-refused: counted as a refusal
    m.close()
    before = _snapshot(root)
    p = _cli(["summarize", root], root, tmp_path)
    assert p.returncode == 0, p.stderr
    s = json.loads(p.stdout)
    assert _diff_snap(before, _snapshot(root)) == [], "summarize wrote to the eval root"
    assert s["eval_root"]["fleet_commit"] and "loop-governance" in s["servers"]
    assert s["cycles"]["count"] == 2 and s["cycles"]["pending"] == 1 and s["cycles"]["closed"] == 1
    assert s["cycles"]["mean"]["completeness"] == 7
    assert s["calls"]["by_tool"]["begin_change"] == 2 and s["calls"]["by_tool"]["end_change"] == 1
    assert s["calls"]["refused_by_tool"] == {"cycle_stats": 1}
    assert s["calls"]["acceptance_criteria_declared"] == 1 and s["calls"]["allowed_scope_declared"] == 1
    assert s["reviews"]["verdicts"] == {"SKIPPED": 1} and s["reviews"]["cycle_level"] == 1
    assert s["reviews"]["per_blob"] == 0


def test_cli_summarize_empty_root(tmp_path):
    repo, root = _fresh_cell(tmp_path)
    assert _cli(["init", root, "--governed-repo", repo], root, tmp_path).returncode == 0
    s = json.loads(_cli(["summarize", root], root, tmp_path).stdout)
    assert s["cycles"] == {} and s["calls"] == {}


# ── Python floor: the entry file refuses old interpreters with the version error ─

def test_cli_parses_as_python_3_8():
    import ast
    ast.parse(EVAL_CLI.read_text(), feature_version=(3, 8))


def test_cli_version_gate_with_a_shim(tmp_path):
    repo, root = _fresh_cell(tmp_path)
    code = ("import sys, runpy\n"
            "class V(tuple):\n"
            "    major, minor = 3, 10\n"
            "sys.version_info = V((3, 10, 0, 'final', 0))\n"
            f"sys.argv = [{str(EVAL_CLI)!r}, 'init', {str(root)!r}, '--governed-repo', {str(repo)!r}]\n"
            f"runpy.run_path({str(EVAL_CLI)!r}, run_name='__main__')\n")
    p = subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path, capture_output=True,
                       text=True, timeout=60, env={"PATH": "/usr/bin:/bin",
                                                   "FLEET_EVAL_ROOT": str(root)})
    assert p.returncode == 3 and "eval-start-refused: Python 3.11 or later" in p.stderr, p.stderr
    assert list(root.iterdir()) == []


def _old_python():
    """A WORKING interpreter below 3.11, probed first (without Command Line Tools,
    /usr/bin/python3 is an install-prompt stub)."""
    for cand in ("/usr/bin/python3", shutil.which("python3.10") or "", shutil.which("python3.9") or ""):
        if not cand:
            continue
        try:
            p = subprocess.run([cand, "-c", "import sys; print(sys.version_info[:2] < (3, 11))"],
                               capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if p.returncode == 0 and p.stdout.strip() == "True":
            return cand
    return None


def test_cli_version_gate_real_old_interpreter(tmp_path):
    old = _old_python()
    if old is None:
        pytest.skip("no working Python below 3.11 on this host")
    repo, root = _fresh_cell(tmp_path)
    p = _cli(["init", root, "--governed-repo", repo], root, tmp_path, python=old)
    assert p.returncode == 3 and "eval-start-refused: Python 3.11 or later" in p.stderr, p.stderr
    assert "SyntaxError" not in p.stderr
    assert list(root.iterdir()) == []


# ── fleet_lib guards: env files and model files are not read in eval mode ─────

def test_env_file_paths_eval_mode_only_explicit(tmp_path):
    from fleet_lib.envfile import env_file_paths
    assert env_file_paths({"FLEET_EVAL_ROOT": str(tmp_path)}) == []
    f = tmp_path / "x.env"
    assert env_file_paths({"FLEET_EVAL_ROOT": str(tmp_path), "FLEET_ENV_FILE": str(f)}) == [f]
    normal = env_file_paths({})
    assert len(normal) == 3 and normal[-1] == Path.home() / ".hermes" / ".env"


@pytest.mark.parametrize("content,expect", [("K=v\n", True), ("K=\n", True), ("KX=v\n", False),
                                            ("# K=v\n", False), ("", False)])
def test_env_file_has_presence(tmp_path, content, expect):
    from fleet_lib.envfile import env_file_has
    f = tmp_path / "e.env"
    f.write_text(content)
    assert env_file_has("K", f) is expect


def test_env_file_has_unreadable_raises(tmp_path):
    from fleet_lib.envfile import env_file_has
    with pytest.raises(OSError):
        env_file_has("K", tmp_path / "missing.env")


@pytest.mark.parametrize("eval_mode", [False, True])
def test_models_file_constants_blank_in_eval_mode(tmp_path, eval_mode):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    if eval_mode:
        env["FLEET_EVAL_ROOT"] = str(tmp_path)
    code = (f"import sys; sys.path.insert(0, {str(_SCRIPTS)!r})\n"
            "from fleet_lib import models as m\n"
            "print([str(m._HERMES_FLEET_ENV), str(m._LEGACY_MODELS_ENV), str(m._FLEET_ROUTER_MODELS)])\n")
    p = subprocess.run([sys.executable, "-I", "-c", code], env=env, cwd=tmp_path,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    vals = json.loads(p.stdout.strip().replace("'", '"'))
    assert (vals == ["", "", ""]) is eval_mode, vals


@_needs_mcp
def test_cli_summarize_counts_per_blob_reviews(tmp_path, stub_reviewer):
    """A wide change is judged blob by blob (blob_reviews), with no cycle-level row:
    summarize must count those as reviews (found in the first live arena run)."""
    repo, root = _fresh_cell(tmp_path)
    assert _cli(["init", root, "--governed-repo", repo], root, tmp_path).returncode == 0
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "srv-cwd"
    cwd.mkdir()
    r = _key_pipe(FAKE_KEY)
    env = _launcher_env(root, repo, home, backend="llm", extra={
        **_LLM_OK, "FLEET_EVAL_KEY_FD": str(r), "ADVERSARIAL_REVIEW_BASE_URL": stub_reviewer["url"]})
    try:
        m = Mcp("loop-governance", env, cwd, pass_fds=(r,))
    finally:
        os.close(r)
    m.call("begin_change", task_id="blob-1", description="a wide change")
    _complex_commit(repo, "blob")
    m.call("end_change", task_id="blob-1", note="verified", completeness=8, quality=8, progress=8)
    m.close()
    s = json.loads(_cli(["summarize", root], root, tmp_path).stdout)
    assert stub_reviewer["seen"], "the stub reviewer got no request"
    assert s["reviews"]["per_blob"] >= 1 and s["reviews"]["count"] >= s["reviews"]["per_blob"]
    assert s["reviews"]["verdicts"].get("CLEAN", 0) >= 1
    assert s["review_calls"]["count"] == len(stub_reviewer["seen"])


def test_cli_summarize_counts_malformed_call_lines(tmp_path):
    """The call log is the measurement: unreadable lines are counted, not dropped,
    and a line that is valid JSON but not an object does not abort summarize."""
    repo, root = _fresh_cell(tmp_path)
    assert _cli(["init", root, "--governed-repo", repo], root, tmp_path).returncode == 0
    good = {"tool": "begin_change", "refused": False, "acceptance_criteria": 2, "allowed_scope": True}
    (root / "logs" / "eval-calls.jsonl").write_text("\n".join([
        json.dumps(good),
        json.dumps({"tool": "end_change", "refused": True, "head": "refused"}),
        "[1, 2]",                                           # JSON, not an object
        '"a string"',
        json.dumps({"tool": "begin_change", "acceptance_criteria": "many"}),   # bad count type
        "",
        '{"tool": "end_change", "refu',                     # truncated last line
    ]))
    p = _cli(["summarize", root], root, tmp_path)
    assert p.returncode == 0, p.stderr[-2000:]
    calls = json.loads(p.stdout)["calls"]
    assert calls["malformed_lines"] == 3
    assert calls["by_tool"] == {"begin_change": 2, "end_change": 1}
    assert calls["refused_by_tool"] == {"end_change": 1}
    assert calls["acceptance_criteria_declared"] == 2 and calls["allowed_scope_declared"] == 1
