"""Fleet runs each milestone in a fresh command and hands off only its checkpoint."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "ops" / "scripts"


def load_rotation():
    path = SCRIPTS / "fleet-session-rotation.py"
    spec = importlib.util.spec_from_file_location("session_rotation", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def rotation(tmp_path, monkeypatch):
    module = load_rotation()
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", repo], check=True)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Fixture")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "fixture@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Fixture")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "fixture@example.com")
    monkeypatch.chdir(repo)
    subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "base"], check=True)
    state = tmp_path / "state"
    monkeypatch.setenv("STEADFASTE_STATE_DIR", str(state))
    module.real_require_unlocked = module.require_unlocked
    monkeypatch.setattr(module, "require_unlocked", lambda repo: None)
    return module, state


def checkpoint(status, pending="", done="verified milestone"):
    return "FLEET_CHECKPOINT " + json.dumps(
        {"status": status, "done": done, "pending": pending, "evidence": "focused test passed"}
    )


FAKE_AGENT = """
import json
import os
from pathlib import Path
import subprocess
import sys

def answer(prompt):
    path = Path(os.environ["ROTATION_FIXTURE_LOG"])
    first = not path.exists()
    with path.open("a") as log:
        print(json.dumps([sys.argv[1:], prompt, os.environ["FLEET_SESSION_KEY"]]), file=log)
    if first:
        subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "milestone"], check=True)
    return "FLEET_CHECKPOINT " + json.dumps({
        "status": "continue" if first else "done",
        "done": "verified milestone",
        "pending": "run acceptance check" if first else "",
        "evidence": "focused test passed",
    })

def event(payload):
    print(json.dumps(payload), flush=True)

name = Path(sys.argv[0]).name
if name == "hermes":
    assert sys.argv[1:] == ["acp"]
    for line in sys.stdin:
        request = json.loads(line)
        action = request["method"]
        if action == "initialize":
            result = {"protocolVersion": 1}
        elif action == "session/new":
            assert request["params"]["cwd"] == os.getcwd()
            result = {"sessionId": os.environ["FLEET_SESSION_KEY"]}
        elif action == "session/prompt":
            key = request["params"]["sessionId"]
            event({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": key, "update": {"sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": answer(request["params"]["prompt"][0]["text"])}}}})
            result = {"stopReason": "end_turn"}
        else:
            raise AssertionError(f"unexpected ACP request: {action}")
        event({"jsonrpc": "2.0", "id": request["id"], "result": result})
else:
    text = answer(sys.argv[-1])
    if name == "opencode":
        event({"type": "text", "part": {"text": text}})
        event({"type": "step_finish", "part": {"reason": "stop"}})
    else:
        print(text)
"""


@pytest.mark.parametrize(("harness", "expected"), [
    ("claude", ["--print", "--output-format", "text"]),
    ("codex", ["exec", "--sandbox", "workspace-write"]),
    ("pi", ["--print"]),
    ("hermes", ["acp"]),
    ("opencode", ["run", "--format", "json"]),
])
def test_rotates_and_resumes_through_the_fleet_cli(rotation, monkeypatch, tmp_path, harness, expected):
    _, state = rotation
    executable = tmp_path / harness
    executable.write_text(f"#!{sys.executable}\n{FAKE_AGENT}")
    executable.chmod(0o700)
    log = tmp_path / "calls"
    deploy = tmp_path / "fleet"
    (deploy / "scripts").mkdir(parents=True)
    (deploy / "scripts" / "loop-gov.py").write_text(
        'import json, sys\nprint(json.dumps({"covered": False, "repo_path": json.loads(sys.argv[2])["repo_path"]}))\nsys.exit(1)\n'
    )
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(deploy))
    monkeypatch.setenv("FLEET_AGENT", "test")
    monkeypatch.setenv("ROTATION_FIXTURE_LOG", str(log))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("HERMES_BIN", str(executable))
    monkeypatch.setenv("HERMES_GATEWAY_STATE", str(tmp_path / "hermes-state"))
    result = subprocess.run([sys.executable, SCRIPTS / "fleet" / "fleet.py",
                             "run", harness, "finish the original goal"],
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    first, second = [json.loads(line) for line in log.read_text().splitlines()]
    assert first[2] != second[2]
    assert first[0][:len(expected)] == second[0][:len(expected)] == expected
    assert "finish the original goal" in second[1]
    assert "run acceptance check" in second[1]
    stored = [json.loads(path.read_text()) for path in state.glob("rotation/*/*.json")]
    assert len(stored) == 1 and stored[0]["phase"] == "done"


@pytest.mark.parametrize("bad", [
    "FLEET_CHECKPOINT {\"status\":\"done\",\"status\":\"continue\"}",
    "an ordinary answer",
    checkpoint("continue", "repeat the same action"),
])
def test_refuses_unreliable_boundary(rotation, monkeypatch, bad):
    module, _ = rotation
    monkeypatch.setattr(module, "launch", lambda *args: bad)
    assert module.main(["pi", "task"]) != 0


def test_dirty_completion_cannot_report_success(rotation, monkeypatch):
    module, _ = rotation

    def launch(*args):
        Path("unfinished").write_text("uncommitted")
        return checkpoint("done")

    monkeypatch.setattr(module, "launch", launch)
    assert module.main(["codex", "task"]) != 0


def test_a_bounded_run_can_resume_only_at_the_saved_commit(rotation, monkeypatch):
    module, state = rotation

    def launch(*args):
        subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "progress"], check=True)
        return checkpoint("continue", "second milestone")

    monkeypatch.setattr(module, "launch", launch)
    assert module.main(["claude", "--max-sessions", "1", "task"]) != 0
    run_id = next(state.glob("rotation/*/*.json")).stem
    monkeypatch.setattr(module, "launch", lambda *args: checkpoint("done"))
    assert module.main(["--resume", run_id]) == 0


def test_ambiguous_interruption_is_never_replayed(rotation, monkeypatch, tmp_path):
    module, state = rotation

    def launch(*args):
        subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "partial"], check=True)
        raise module.RotationError("child timed out after changing HEAD")

    monkeypatch.setattr(module, "launch", launch)
    assert module.main(["hermes", "task"]) != 0
    run_id = next(state.glob("rotation/*/*.json")).stem

    def cannot_launch(*args):
        pytest.fail("interrupted child was replayed")

    monkeypatch.setattr(module, "launch", cannot_launch)
    path = next(state.glob("rotation/*/*.json"))
    before = json.loads(path.read_text())
    assert module.main(["--resume", run_id]) != 0
    assert module.main(["hermes", "new task before inspection"]) != 0
    with monkeypatch.context() as context:
        context.setenv("STEADFASTE_STATE_DIR", str(tmp_path / "other-state"))
        assert module.main(["hermes", "different state cannot clear the hold"]) != 0
    assert module.main(["--abandon", run_id]) == 0
    assert json.loads(path.read_text()) == {**before, "phase": "abandoned"}
    monkeypatch.setattr(module, "launch", lambda *args: checkpoint("done"))
    assert module.main(["hermes", "new verified task"]) == 0


def test_checkout_lock_excludes_a_different_state_root(rotation, monkeypatch, tmp_path, capsys):
    module, _ = rotation
    with Path(".git/fleet-rotation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        monkeypatch.setenv("STEADFASTE_STATE_DIR", str(tmp_path / "other-state"))
        assert module.main(["pi", "overlapping task"]) == 3
    assert "another Fleet run owns this checkout" in capsys.readouterr().err
    assert not Path(".git/fleet-rotation.interrupted").exists()

@pytest.mark.parametrize("marker", [
    {"version": 1},
    {"version": 1, "checkpoint": None},
    {"version": 1, "checkpoint": ""},
    {"version": 1, "checkpoint": "relative"},
    {"version": True, "checkpoint": "/tmp/original-checkpoint"},
    {"version": 1.0, "checkpoint": "/tmp/original-checkpoint"},
])
def test_invalid_interrupted_marker_blocks_an_alternate_state_root(rotation, monkeypatch, tmp_path, capsys, marker):
    module, _ = rotation
    path = Path(".git/fleet-rotation.interrupted")
    path.write_text(json.dumps(marker))
    alternate = tmp_path / "alternate-state"
    monkeypatch.setenv("STEADFASTE_STATE_DIR", str(alternate))
    monkeypatch.setattr(module, "launch", lambda *_: pytest.fail("invalid hold allowed a new session"))
    assert module.main(["pi", "would overlap the interrupted run"]) == 3
    assert "invalid interrupted-run marker" in capsys.readouterr().err or type(marker["version"]) is not int
    assert json.loads(path.read_text()) == marker and not list(alternate.glob("rotation/*/*.json"))


@pytest.mark.parametrize("damage", ["no phase", "no repo", "wrong repo", "wrong branch"])
def test_abandonment_keeps_the_hold_if_checkpoint_identity_is_invalid(rotation, monkeypatch, tmp_path, damage):
    module, directory = rotation

    def interrupt(*_):
        raise module.RotationError("fixture interrupted")

    monkeypatch.setattr(module, "launch", interrupt)
    assert module.main(["pi", "initial task"]) == 3
    path = next(directory.glob("rotation/*/*.json"))
    marker = Path(".git/fleet-rotation.interrupted")
    previous_marker = marker.read_bytes()
    state = json.loads(path.read_text())
    if damage == "no phase":
        state.pop("phase")
    elif damage == "no repo":
        state.pop("repo")
    elif damage == "wrong repo":
        state["repo"] = str(tmp_path / "another-checkout")
    else:
        state["branch"] = "refs/heads/another-branch"
    path.write_text(json.dumps(state))
    previous_state = path.read_bytes()
    assert module.main(["--abandon", path.stem]) == 3
    assert marker.read_bytes() == previous_marker
    assert path.read_bytes() == previous_state


@pytest.mark.parametrize("status", ["done", "blocked"])
def test_terminal_checkpoint_cannot_resume_or_clear_an_inconsistent_hold(rotation, monkeypatch, status, capsys):
    module, directory = rotation

    def milestone(*_):
        subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "milestone"], check=True)
        return checkpoint("continue", "another step")

    monkeypatch.setattr(module, "launch", milestone)
    assert module.main(["pi", "--max-sessions", "1", "initial task"]) == 3
    path = next(directory.glob("rotation/*/*.json"))
    state = json.loads(path.read_text())
    state["checkpoint"] = json.loads(checkpoint(status, "inspect" if status == "blocked" else "").split(" ", 1)[1])
    path.write_text(json.dumps(state))
    saved = path.read_bytes()
    monkeypatch.setattr(module, "launch", lambda *_: pytest.fail("terminal checkpoint authorized a successor"))
    assert module.main(["--resume", path.stem]) == 3
    assert "checkpoint status conflicts" in capsys.readouterr().err
    marker = Path(".git/fleet-rotation.interrupted")
    module.save(marker, {"version": 1, "checkpoint": str(path)})
    old_marker = marker.read_bytes()
    assert module.main(["--abandon", path.stem]) == 3
    assert "checkpoint status conflicts" in capsys.readouterr().err
    assert marker.read_bytes() == old_marker and path.read_bytes() == saved


def test_checkpoint_failure_never_launches_successor(rotation, monkeypatch):
    module, _ = rotation
    save = module.save
    attempts = []

    def launch(*args):
        attempts.append("launched")
        subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "progress"], check=True)
        return checkpoint("continue", "second step")

    def fail_final_write(path, state):
        if state.get("checkpoint") and state.get("phase") == "ready":
            raise OSError("checkpoint store unavailable")
        save(path, state)

    monkeypatch.setattr(module, "launch", launch)
    monkeypatch.setattr(module, "save", fail_final_write)
    assert module.main(["claude", "task"]) == 3
    assert attempts == ["launched"]


def test_flat_deployment_finds_rotation_runner(tmp_path):
    import shutil

    deployed = tmp_path / "scripts"
    deployed.mkdir()
    shutil.copyfile(SCRIPTS / "fleet" / "fleet.py", deployed / "fleet.py")
    shutil.copyfile(SCRIPTS / "fleet-session-rotation.py", deployed / "fleet-session-rotation.py")
    result = subprocess.run([sys.executable, deployed / "fleet.py", "run", "--help"],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "Run a coding task in bounded fresh sessions" in result.stdout


@pytest.mark.parametrize("status", ["continue", "done", "blocked"])
@pytest.mark.parametrize("divergent", [False, True])
def test_rewritten_history_is_not_a_safe_boundary(rotation, monkeypatch, divergent, status):
    module, _ = rotation
    subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "starting point"], check=True)
    calls = []

    def launch(*args):
        calls.append(1)
        if divergent:
            tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], text=True).strip()
            other = subprocess.check_output(["git", "commit-tree", tree, "-m", "unrelated"],
                                            text=True).strip()
        else:
            other = "HEAD^"
        subprocess.run(["git", "reset", "--quiet", "--hard", other], check=True)
        return checkpoint(status, "" if status == "done" else "next")

    monkeypatch.setattr(module, "launch", launch)
    assert module.main(["pi", "task"]) == 3
    assert calls == [1]
    assert Path(".git/fleet-rotation.interrupted").is_file()


def test_blocked_child_that_switches_branch_keeps_checkout_hold(rotation, monkeypatch, tmp_path):
    module, directory = rotation

    def switch_branch(*_):
        subprocess.run(["git", "switch", "-qc", "other"], check=True)
        return checkpoint("blocked", "inspect the work")

    monkeypatch.setattr(module, "launch", switch_branch)
    assert module.main(["codex", "initial task"]) == 3
    saved = next(directory.glob("rotation/*/*.json"))
    assert json.loads(saved.read_text())["phase"] == "running"
    assert Path(".git/fleet-rotation.interrupted").is_file()
    monkeypatch.setenv("STEADFASTE_STATE_DIR", str(tmp_path / "alternate-state"))
    monkeypatch.setattr(module, "launch", lambda *_: pytest.fail("unsafe blocked child lost the hold"))
    assert module.main(["codex", "next task"]) == 3


def test_interrupted_peer_run_blocks_ready_resume(rotation, monkeypatch):
    module, state = rotation

    def first_milestone(*args):
        subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "progress"], check=True)
        return checkpoint("continue", "next")

    monkeypatch.setattr(module, "launch", first_milestone)
    assert module.main(["pi", "--max-sessions", "1", "first task"]) == 3
    ready = next(state.glob("rotation/*/*.json"))

    def interrupted(*args):
        raise module.RotationError("interrupted before a checkpoint")

    monkeypatch.setattr(module, "launch", interrupted)
    assert module.main(["pi", "second task"]) == 3
    other = next(path for path in state.glob("rotation/*/*.json") if path != ready)
    called = []
    monkeypatch.setattr(module, "launch", lambda *args: called.append(True) or checkpoint("done"))
    assert module.main(["--resume", ready.stem]) == 3
    assert called == []
    assert module.main(["--abandon", other.stem]) == 0
    assert module.main(["--resume", ready.stem]) == 0
    assert called == [True]


@pytest.mark.parametrize(("stdout", "rc"), [
    ('{"covered": true, "repo_path": "__REPO__"}', 0),
    ('not a conclusive result', 1),
    ('{"covered": false, "repo_path": "/different"}', 1),
    ('{"covered": false, "repo_path": "__REPO__"}', 3),
])
@pytest.mark.parametrize("after_first", [False, True])
def test_bad_governance_reply_prevents_child_launch(rotation, monkeypatch, tmp_path, stdout, rc, after_first):
    module, _ = rotation
    deploy = tmp_path / "test-fleet"
    scripts = deploy / "scripts"
    scripts.mkdir(parents=True)
    cli = scripts / "loop-gov.py"
    repo = os.getcwd()

    def write_verdict(payload, status):
        cli.write_text(f"print({payload!r})\nraise SystemExit({status})\n")

    if after_first:
        write_verdict(json.dumps({"repo_path": repo, "covered": False}), 1)
    else:
        write_verdict(stdout.replace("__REPO__", repo), rc)
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(deploy))
    # Reload the real executable-probe implementation hidden by the unit fixture.
    module.require_unlocked = module.real_require_unlocked
    called = []

    def launch(*args):
        called.append(True)
        subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "progress"], check=True)
        write_verdict(stdout.replace("__REPO__", repo), rc)
        return checkpoint("continue", "next")

    monkeypatch.setattr(module, "launch", launch)
    assert module.main(["pi", "task"]) == 3
    assert called == ([True] if after_first else [])


@pytest.mark.parametrize("final_text", [None, checkpoint("done", done="final step")])
def test_open_code_checkpoint_must_belong_to_final_completed_step(rotation, final_text):
    module, _ = rotation
    events = [
        {"type": "step_start"},
        {"type": "text", "part": {"text": checkpoint("done", done="pre-tool step")}},
        {"type": "step_finish", "part": {"reason": "tool-calls"}},
        {"type": "step_start"},
    ]
    if final_text is not None:
        events.append({"type": "text", "part": {"text": final_text}})
    events.append({"type": "step_finish", "part": {"reason": "stop"}})
    output = "\n".join(json.dumps(event) for event in events)
    if final_text is None:
        with pytest.raises(module.RotationError, match="final completed step"):
            module.read_checkpoint(output, "opencode")
    else:
        assert module.read_checkpoint(output, "opencode")["done"] == "final step"
