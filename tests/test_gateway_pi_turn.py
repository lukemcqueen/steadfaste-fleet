"""pi_control.py turn: pi's JSON events become progress lines and one answer."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ADAPTER = REPO / "ops" / "scripts" / "fleet_gateway" / "pi_control.py"
EXAMPLE = REPO / "ops" / "scripts" / "gateway-pi.example.yaml"


def say(text, **extra):
    return {"type": "message_end", "message": {
        "role": "assistant", "content": [{"type": "text", "text": text}], **extra}}


def run(tmp_path, events, *args, rc=0):
    exe = tmp_path / "pi"
    exe.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f"open({str(tmp_path / 'argv.json')!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        f"for e in {events!r}: print(json.dumps(e), flush=True)\n"
        f"print('extension chatter', file=sys.stderr)\nsys.exit({rc})\n")
    exe.chmod(0o755)
    return subprocess.run([sys.executable, str(ADAPTER), "turn", *args],
                          env={**os.environ, "PI_BIN": str(exe)},
                          capture_output=True, text=True, timeout=60)


EVENTS = [say("looking"),
          {"type": "tool_execution_start", "toolName": "read", "args": {"path": "a.py"}},
          {"type": "tool_execution_end", "toolName": "read"},
          say("it says hello")]


def test_tool_calls_are_progress_and_the_last_message_is_the_answer(tmp_path):
    r = run(tmp_path, EVENTS, "--session-id", "fleet-pi-1", "--model", "m/x", "-h me")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "it says hello\n"
    assert "read: a.py" in r.stderr and "looking" in r.stderr
    assert "extension chatter" not in r.stderr
    argv = json.loads((tmp_path / "argv.json").read_text())
    assert argv == ["--mode", "json", "-p", "--session-id", "fleet-pi-1",
                    "--model", "m/x", "\n-h me"]


@pytest.mark.parametrize("message,sent", [
    ("- milk\n- eggs", "\n- milk\n- eggs"), ("--help", "\n--help"),
    ("@/etc/hosts", "\n@/etc/hosts"), ("hi - there", "hi - there")])
def test_a_message_is_never_read_by_pi_as_an_option_or_a_file(tmp_path, message, sent):
    r = run(tmp_path, EVENTS, "--session-id", "s", message)
    assert r.returncode == 0, r.stderr
    assert json.loads((tmp_path / "argv.json").read_text())[-1] == sent


def test_a_failed_turn_says_why(tmp_path):
    r = run(tmp_path, [say("", stopReason="error", errorMessage="no credit")],
            "--session-id", "s", "hi")
    assert r.returncode == 3 and r.stderr.strip().endswith("no credit")
    r = run(tmp_path, [], "--session-id", "s", "hi", rc=1)
    assert r.returncode == 3 and "extension chatter" in r.stderr


def test_the_example_runs_turns_through_the_adapter():
    text = EXAMPLE.read_text()
    assert 'pi_control.py", "turn"]' in text
    assert '"stream_stderr": true' in text
