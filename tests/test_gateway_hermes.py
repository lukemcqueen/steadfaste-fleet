"""The Hermes agent on its own fleet gateway (fleet-gateway-hermes).

`hermes acp` is a stand-in script speaking the protocol, so no model is called.
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "ops" / "scripts"
sys.path.insert(0, str(SCRIPTS))

ADAPTER = SCRIPTS / "fleet_gateway" / "hermes_control.py"
EXAMPLE = SCRIPTS / "gateway-hermes.example.yaml"


# A stand-in for `hermes acp`: speaks the protocol and logs what it was asked.
FAKE_ACP = r"""
import json, os, sys, time
from pathlib import Path
home = Path(__file__).parent
if sys.argv[1:] == ["--version"]:
    print("fake hermes 1.0"); sys.exit(0)
assert sys.argv[1:] == ["acp"], sys.argv
state = home / "sessions.json"
sessions = json.loads(state.read_text()) if state.exists() else {}
MODELS = ["openrouter:small", "openrouter:big", "nous:big"]
def log(*entry):
    with open(home / "log", "a") as fh: fh.write(json.dumps(entry) + "\n")
def send(obj):
    print(json.dumps({"jsonrpc": "2.0", **obj}), flush=True)
def update(sid, kind, **kw):
    send({"method": "session/update",
          "params": {"sessionId": sid, "update": {"sessionUpdate": kind, **kw}}})
def chunk(sid, text):
    update(sid, "agent_message_chunk", content={"type": "text", "text": text})
def info(sid):
    return {"models": {"currentModelId": sessions[sid],
                       "availableModels": [{"modelId": m} for m in MODELS]}}
for line in sys.stdin:
    m = json.loads(line)
    method, p, i = m.get("method"), m.get("params", {}), m.get("id")
    if method == "initialize":
        send({"id": i, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        sid = "s%d" % (len(sessions) + 1)
        sessions[sid] = "openrouter:small"; log("new", p["cwd"])
        send({"id": i, "result": {"sessionId": sid, **info(sid)}})
    elif method == "session/resume":
        if p["sessionId"] not in sessions:
            send({"id": i, "error": {"code": -32603, "message": "Internal error",
                                     "data": {"details": "not_found"}}}); continue
        chunk(p["sessionId"], "REPLAYED HISTORY"); log("resume", p["sessionId"])
        send({"id": i, "result": info(p["sessionId"])})
    elif method == "session/set_model":
        if p["modelId"].startswith("nous:"):
            send({"id": i, "error": {"code": -32603, "message": "Internal error",
                                     "data": {"details": "model_resolution_failed"}}}); continue
        sessions[p["sessionId"]] = p["modelId"]; log("set_model", p["modelId"])
        send({"id": i, "result": {}})
    elif method == "session/prompt":
        sid, text = p["sessionId"], p["prompt"][0]["text"]
        log("prompt", text)
        if text == "/compress" and (home / "ended").exists():
            send({"id": i, "error": {"code": -32603, "message": "Internal error",
                                     "data": {"details": "request_failed"}}}); continue
        if text == "/compress":
            chunk(sid, "Context compressed.")
        elif text == "hang":
            state.write_text(json.dumps(sessions))
            while True:
                n = json.loads(sys.stdin.readline())
                if n.get("method") == "session/cancel":
                    log("cancelled"); break
            send({"id": i, "result": {"stopReason": "cancelled"}}); continue
        else:
            chunk(sid, "let me look")
            update(sid, "tool_call", title="read_file: a.py")
            if text == "danger":
                send({"id": 900, "method": "session/request_permission",
                      "params": {"sessionId": sid, "toolCall": {"title": "rm -rf build"},
                                 "options": []}})
                log("permission", json.loads(sys.stdin.readline())["result"])
            chunk(sid, "the "); chunk(sid, "answer")
        send({"id": i, "result": {"stopReason": "end_turn"}})
    state.write_text(json.dumps(sessions))
"""


@pytest.fixture()
def hermes(tmp_path):
    exe = tmp_path / "hermes"
    exe.write_text(f"#!{sys.executable}\n{FAKE_ACP}")
    exe.chmod(0o755)
    (tmp_path / "work").mkdir()

    def env(**extra):
        return {**os.environ, "HERMES_BIN": str(exe),
                "HERMES_GATEWAY_WORKDIR": str(tmp_path / "work"),
                "HERMES_GATEWAY_STATE": str(tmp_path / "state"), **extra}

    def run(*args, **extra):
        return subprocess.run([sys.executable, str(ADAPTER), *args], env=env(**extra),
                              capture_output=True, text=True, timeout=60)

    def log():
        f = tmp_path / "log"
        lines = f.read_text().splitlines() if f.exists() else []
        return [json.loads(x) for x in lines]

    run.log, run.env, run.work = log, env, tmp_path / "work"
    return run


def turn(hermes, prompt, model="default", session="fleet-hermes-42"):
    return hermes("turn", "--session-id", session, "--model", model, prompt)


def test_a_chat_keeps_one_session_and_shows_progress(hermes):
    first = turn(hermes, "hello")
    assert first.returncode == 0, first.stderr
    assert first.stdout == "the answer\n"
    assert "let me look" in first.stderr and "read_file: a.py" in first.stderr
    second = turn(hermes, "again")
    assert "REPLAYED" not in second.stdout + second.stderr
    kinds = [e[0] for e in hermes.log()]
    assert kinds == ["new", "prompt", "resume", "prompt"]
    assert Path(hermes.log()[0][1]).resolve() == hermes.work.resolve()
    turn(hermes, "other chat", session="fleet-hermes-7")
    assert [e[0] for e in hermes.log()].count("new") == 2


@pytest.mark.parametrize("prompt", ["--yolo", "-h", "$(id) `id`"])
def test_a_message_is_only_ever_text(hermes, prompt):
    assert turn(hermes, prompt).returncode == 0
    assert hermes.log()[-1] == ["prompt", prompt]


def test_model_switches_and_resets(hermes):
    turn(hermes, "hi")
    assert turn(hermes, "hi", model="openrouter:big").returncode == 0
    turn(hermes, "hi", model="openrouter:big")          # already set: no second call
    turn(hermes, "hi")                                  # /model reset
    assert [e[1] for e in hermes.log() if e[0] == "set_model"] == [
        "openrouter:big", "openrouter:small"]
    assert turn(hermes, "hi", model="big").returncode == 0   # current provider wins
    assert hermes.log()[-2] == ["set_model", "openrouter:big"]


def test_a_model_hermes_cannot_resolve_fails_visibly(hermes):
    r = turn(hermes, "hi", model="nous:big")
    assert r.returncode == 3 and "model_resolution_failed" in r.stderr


def test_check_model_uses_the_list_hermes_reported(hermes):
    assert hermes("check-model", "default").returncode == 0
    assert hermes("check-model", "openrouter:big").returncode == 3    # no list yet
    turn(hermes, "hi")
    assert hermes("check-model", "small").returncode == 0
    ambiguous = hermes("check-model", "gone")
    assert ambiguous.returncode == 1 and "gone" in ambiguous.stderr


def test_compact_compresses_the_chat_session(hermes):
    turn(hermes, "hi")
    r = hermes("compact", "--session-id", "fleet-hermes-42", "--model", "default")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "Context compressed.\n"
    assert hermes.log()[-1] == ["prompt", "/compress"]


def test_a_refused_compaction_says_what_to_do(hermes):
    turn(hermes, "hi")
    (hermes.work.parent / "ended").write_text("")
    r = hermes("compact", "--session-id", "fleet-hermes-42")
    assert r.returncode == 3
    assert "/new" in r.stderr and "request_failed" in r.stderr


def test_stop_cancels_inside_hermes(hermes):
    proc = subprocess.Popen(
        [sys.executable, str(ADAPTER), "turn", "--session-id", "s", "hang"],
        env=hermes.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True)
    end = time.time() + 20
    while ["prompt", "hang"] not in hermes.log():
        assert time.time() < end
        time.sleep(0.05)
    os.killpg(proc.pid, signal.SIGTERM)
    proc.communicate(timeout=20)
    assert hermes.log()[-1] == ["cancelled"]


def test_an_approval_request_is_refused_and_reported(hermes):
    r = turn(hermes, "danger")
    assert r.returncode == 0, r.stderr
    assert ["permission", {"outcome": {"outcome": "cancelled"}}] in hermes.log()
    assert "rm -rf build" in r.stdout and "Refused" in r.stdout


def test_bad_arguments_are_refused(hermes):
    assert turn(hermes, "x", session="--yolo").returncode == 1
    assert turn(hermes, "x", session="../../etc").returncode == 1
    assert hermes("turn", "--model", "default", "x").returncode == 1   # no session


def test_a_session_hermes_lost_starts_a_new_one(hermes):
    turn(hermes, "hi")
    (hermes.work.parent / "sessions.json").unlink()
    r = turn(hermes, "still there?")
    assert r.returncode == 0 and r.stdout == "the answer\n"
    assert "starting a new one" in r.stderr


def test_missing_cli_is_could_not_run(hermes, tmp_path):
    env = {"HERMES_BIN": str(tmp_path / "absent"), "PATH": "/nonexistent",
           "HOME": str(tmp_path)}
    for args in (("doctor",), ("turn", "--session-id", "s", "hi")):
        r = hermes(*args, **env)
        assert r.returncode == 3, (args, r.stderr)
        assert "hermes executable not found" in r.stderr


def test_example_gateway_runs_the_adapter(tmp_path):
    from fleet_gateway.agents import AgentSpec
    cfg = json.loads(EXAMPLE.read_text())
    assert cfg["state_namespace"] == "hermes"
    assert cfg["bots"][0]["token_ref"] == "TELEGRAM_BOT_TOKEN_HERMES"
    assert cfg["routing"]["default"] == "hermes"
    backend = cfg["backends"][0]
    assert backend["name"] == "hermes" and backend["kind"] == "command"
    assert backend["command"][-2].endswith("hermes_control.py")
    spec = AgentSpec.from_dict(backend)
    spec.validate()
    assert spec.session == "per_chat" and spec.model == "default"
    assert {"compact", "check_model", "doctor"} <= set(spec.commands)
    assert spec.stream and spec.stream_stderr
    # Same session variables the Claude and pi gateways set.
    env = backend["env"]
    assert env["FLEET_SESSION_HARNESS"] == "hermes"
    assert env["FLEET_SESSION_KEY"] == "{session_id}"
    assert env["FLEET_SESSION_REPO"] == env["HERMES_GATEWAY_WORKDIR"]


def test_installer_gives_hermes_its_own_named_job(tmp_path):
    """`install-gateway-agent.sh hermes` validates gateway-hermes.yaml and refuses
    a bot Hermes's own gateway still polls."""
    deploy = tmp_path / "deploy"
    (deploy / "templates").mkdir(parents=True)
    (deploy / "templates" / "com.fleet.fleet-gateway.plist").write_text("<plist/>")
    (deploy / "gateway-hermes.yaml").write_text(json.dumps({
        "state_namespace": "hermes",
        "bots": [{"token_ref": "TELEGRAM_BOT_TOKEN_HERMES"}]}))
    fleet_env = tmp_path / "fleet.env"
    fleet_env.write_text("TELEGRAM_BOT_TOKEN_HERMES=111:bot\n")
    hermes_env = tmp_path / "hermes.env"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TELEGRAM")}
    env.update(FLEET_DEPLOY_HOME=str(deploy), FLEET_ENV_FILE=str(fleet_env),
               HERMES_ENV_FILE=str(hermes_env), HOME=str(tmp_path / "home"))
    installer = SCRIPTS / "install" / "install-gateway-agent.sh"

    def check():
        return subprocess.run(["bash", str(installer), "hermes", "--check"], env=env,
                              capture_output=True, text=True, timeout=60)

    hermes_env.write_text("TELEGRAM_BOT_TOKEN=111:bot\n")
    still_polled = check()
    assert still_polled.returncode == 1 and "already has a poller" in still_polled.stderr
    hermes_env.write_text("")
    moved = check()
    assert moved.returncode == 0, moved.stderr
    assert "gateway-hermes.yaml" in moved.stdout
