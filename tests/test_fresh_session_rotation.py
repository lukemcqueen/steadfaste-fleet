"""Fleet runs each milestone in a fresh command and hands off only its checkpoint."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "ops" / "scripts"


@pytest.fixture
def rotation(tmp_path, monkeypatch):
    path = SCRIPTS / "fleet-session-rotation.py"
    spec = importlib.util.spec_from_file_location("session_rotation", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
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


def test_ambiguous_interruption_is_never_replayed(rotation, monkeypatch):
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
    assert module.main(["--resume", run_id]) != 0


def test_running_agent_excludes_a_second_fleet_run(rotation, monkeypatch):
    module, _ = rotation

    def launch(*args):
        assert module.main(["pi", "overlapping task"]) == 3
        return checkpoint("done")

    monkeypatch.setattr(module, "launch", launch)
    assert module.main(["pi", "single task"]) == 0


def test_checkpoint_failure_never_launches_successor(rotation, monkeypatch):
    module, _ = rotation
    save = module.save
    attempts = []

    def launch(*args):
        attempts.append("launched")
        subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "progress"], check=True)
        return checkpoint("continue", "second step")

    def fail_final_write(path, state):
        if state["checkpoint"]:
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
