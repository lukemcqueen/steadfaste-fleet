"""After `/clear`, Claude's shell has a new session id; its governance server does
not. The commit gates must still find that session's own lock, and nobody else's.

Run end to end: the real server files the lock (through loop-gov.py), the real
gate looks it up from a process under the same "harness" (this test process).
"""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GATE = REPO / "ops" / "scripts" / "reflexion-check.py"
CLI = REPO / "ops" / "scripts" / "loop-gov.py"
OLD, NEW = "sess_claude_session_before", "sess_claude_session_after"


def load():
    spec = importlib.util.spec_from_file_location("reflexion_check_after_clear", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HARNESS = 424242


@pytest.fixture
def gate(tmp_path, monkeypatch):
    for name in ("HERMES_SESSION_ID", "FLEET_SESSION_KEY", "PI_SESSION_ID", "CODEX_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "after")
    # A fixed fake harness pid, with the process tree faked to match: the real parent is
    # pid 1 when pytest runs backgrounded/orphaned, which harness_pid() rightly refuses.
    monkeypatch.setenv("CLAUDE_PID", str(HARNESS))
    module = load()
    monkeypatch.setattr(module, "_parent_pid",
                        lambda pid: HARNESS if pid == os.getpid() else 1)
    module.GOV_DIR = tmp_path
    root = tmp_path / "proj"
    root.mkdir()
    module.repo_root = lambda: root

    def lock(session=OLD, owner=HARNESS, task="mine"):
        (tmp_path / f".governance-{session}.json").write_text(json.dumps(
            {"session_id": session, "repo_slug": "proj", "repo_path": str(root),
             "harness_pid": owner, "task_id": task}))

    return module, lock


@pytest.mark.parametrize("require_own", [True, False])
def test_the_lock_my_harness_holds_is_mine(gate, require_own):
    module, lock = gate
    lock()
    assert module.active_session_id("proj", require_own=require_own) == OLD
    assert module.own_task_id() == "mine"


def test_skills_are_still_judged_on_the_new_context(gate):
    module, _ = gate
    assert module.evidence_session_id(OLD) == NEW
    assert module.evidence_session_id("sess_0f3a9c5d21be") == "sess_0f3a9c5d21be"


@pytest.mark.parametrize("owner", [None, 999999999])
def test_another_harnesss_lock_is_not(gate, owner):
    module, lock = gate
    lock(owner=owner)
    assert module.active_session_id("proj", require_own=True) == ""
    assert module.own_task_id() == ""


def test_the_variable_alone_is_not_believed(gate, monkeypatch):
    """A process that is not our ancestor cannot be claimed as our harness."""
    module, lock = gate
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        monkeypatch.setenv("CLAUDE_PID", str(other.pid))
        lock(owner=other.pid)
        assert module.active_session_id("proj", require_own=True) == ""
    finally:
        other.kill()
        other.wait()


@pytest.fixture
def old_server(tmp_path):
    """A governance server from before `harness_pid`: only its environment says
    which session it files under. `under` puts it below another process."""
    script = tmp_path / "loop-gov-mcp.py"
    script.write_text("import time; print('up', flush=True); time.sleep(60)\n")
    started = []

    def start(session="before", under=False, name=script):
        if name != script:
            name.write_text(script.read_text())
        command = [sys.executable, str(name)]
        if under:  # another harness: a process of its own between us and the server
            command = [sys.executable, "-c",
                       "import subprocess, sys; subprocess.run(sys.argv[1:])", *command]
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, text=True,
                                start_new_session=True,
                                env={**os.environ, "CLAUDE_CODE_SESSION_ID": session})
        started.append(proc)
        assert proc.stdout.readline().strip() == "up"

    yield start
    for proc in started:
        os.killpg(proc.pid, 9)
        proc.wait()


def own_task(tmp_path, harness):
    """`--own-task` in a fresh context: HOME holds one lock with no harness_pid."""
    state = tmp_path / "home" / ".steadfaste-fleet" / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / f".governance-{OLD}.json").write_text(json.dumps(
        {"session_id": OLD, "repo_slug": "proj", "task_id": "mine"}))
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE", "HERMES_", "FLEET_", "PI_", "CODEX_"))}
    env.update(HOME=str(tmp_path / "home"), CLAUDE_PID=str(harness),
               CLAUDE_CODE_SESSION_ID="after")
    done = subprocess.run([sys.executable, str(GATE), "--own-task"], env=env,
                          capture_output=True, text=True, timeout=60)
    return done.stdout.strip()


def test_a_server_started_before_the_fix_still_names_its_lock(tmp_path, old_server):
    old_server()
    assert own_task(tmp_path, os.getpid()) == "mine"


@pytest.mark.parametrize("how", ["another harness's server", "another session",
                                 "not a governance server"])
def test_only_my_own_servers_id_counts(tmp_path, old_server, how):
    if how == "another harness's server":
        old_server(under=True)
    elif how == "another session":
        old_server(session="somebody-else")
    else:
        old_server(name=tmp_path / "some-other-server.py")
    assert own_task(tmp_path, os.getpid()) == ""


def test_end_to_end_with_the_real_server(tmp_path):
    home, repo = tmp_path / "home", tmp_path / "proj"
    home.mkdir()
    repo.mkdir()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE", "HERMES_", "FLEET_", "PI_", "CODEX_"))}
    env.update(HOME=str(home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               CLAUDE_PID=str(os.getpid()))
    subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)

    def run(session, *command):
        return subprocess.run(
            [sys.executable, *command], cwd=repo, capture_output=True, text=True,
            timeout=90, env={**env, "CLAUDE_CODE_SESSION_ID": session})

    began = run("before", str(CLI), "begin_change",
                json.dumps({"task_id": "t-clear", "description": "after-clear check"}))
    assert began.returncode != 3, began.stdout + began.stderr
    locks = list((home / ".steadfaste-fleet" / "state").glob(".governance-*.json"))
    assert len(locks) == 1, began.stdout + began.stderr
    assert json.loads(locks[0].read_text())["harness_pid"] == os.getpid()

    mine = run("after", str(GATE), "--own-task")
    assert mine.stdout.strip() == "t-clear", mine.stderr
