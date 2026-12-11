"""The Hermes agent on its own fleet gateway (fleet-gateway-hermes).

`hermes` is a stand-in script that records its argv, so no model is called.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "ops" / "scripts"
sys.path.insert(0, str(SCRIPTS))

ADAPTER = SCRIPTS / "fleet_gateway" / "hermes_control.py"
EXAMPLE = SCRIPTS / "gateway-hermes.example.yaml"


@pytest.fixture()
def hermes(tmp_path):
    exe = tmp_path / "hermes"
    exe.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(tmp_path / 'argv.json')!r}, 'w').write("
        "json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}))\n"
        "print('the answer')\n")
    exe.chmod(0o755)
    (tmp_path / "work").mkdir()

    def run(*args, **env):
        full = {**os.environ, "HERMES_BIN": str(exe),
                "HERMES_GATEWAY_WORKDIR": str(tmp_path / "work"), **env}
        return subprocess.run([sys.executable, str(ADAPTER), *args], env=full,
                              capture_output=True, text=True, timeout=60)

    run.seen = lambda: json.loads((tmp_path / "argv.json").read_text())
    run.work = tmp_path / "work"
    return run


def test_turn_continues_the_chat_session(hermes):
    r = hermes("turn", "--session-id", "fleet-hermes-42", "--model", "default", "hello")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "the answer\n"
    argv = hermes.seen()["argv"]
    assert argv[:2] == ["chat", "-Q"]
    assert argv[argv.index("--continue") + 1] == "fleet-hermes-42"
    assert "--create-if-missing" in argv
    assert argv[-1] == "--query=hello"
    assert "-m" not in argv                    # "default" keeps Hermes's own model
    assert "--yolo" not in argv                # approvals stay Hermes's decision
    assert Path(hermes.seen()["cwd"]).resolve() == hermes.work.resolve()


@pytest.mark.parametrize("prompt", ["-h", "--yolo", "--help me", "$(id) `id`"])
def test_a_message_is_never_read_as_an_option(hermes, prompt):
    assert hermes("turn", "--session-id", "s", prompt).returncode == 0
    argv = hermes.seen()["argv"]
    assert argv[-1] == f"--query={prompt}"
    assert prompt not in argv


def test_another_model_is_refused_not_passed(hermes):
    """Hermes freezes a session's options: `-m` on a chat with history exits 2 and
    the chat gets no answer. Refuse the switch instead of breaking the chat."""
    check = hermes("check-model", "openai/gpt-5")
    assert check.returncode == 1 and "cannot switch" in check.stderr
    turn = hermes("turn", "--session-id", "s", "--model", "openai/gpt-5", "hi")
    assert turn.returncode == 1 and "cannot switch" in turn.stderr


def test_bad_arguments_are_refused(hermes):
    assert hermes("turn", "--session-id", "--yolo", "x").returncode == 1
    assert hermes("turn", "--model", "default", "x").returncode == 1   # no session
    assert hermes("check-model", "default").returncode == 0
    assert hermes("check-model", "--yolo").returncode == 1
    assert hermes("check-model", "two words").returncode == 1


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
    assert {"check_model", "doctor"} <= set(spec.commands)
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
