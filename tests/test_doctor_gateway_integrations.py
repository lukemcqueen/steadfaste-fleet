"""The doctor judges every gateway integration; the safe repair is automatic.

Hermetic: deploy, env file, HOME, pi and launchctl all live under tmp_path.
The installer, config_repair, the daemon's backend builder and pi_control are
the repo's own, linked into the temporary deploy.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "ops" / "scripts"
sys.path.insert(0, str(SCRIPTS / "manage" / "fleet_doctor"))
sys.path.insert(0, str(SCRIPTS))

import gateway_integrations as G  # noqa: E402
from fleet_gateway import agents, config_repair as CR  # noqa: E402

PY = sys.executable


def _exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class Results:
    def __init__(self):
        self.checks = []

    def add(self, name, status, detail="", fix=""):
        self.checks.append((name, status, detail, fix))


@pytest.fixture
def host(tmp_path, monkeypatch):
    deploy = tmp_path / "deploy"
    (deploy / "scripts").mkdir(parents=True)
    for name in ("fleet_gateway", "fleet_lib", "gateway_envelope.py", "bot_locks.py"):
        (deploy / "scripts" / name).symlink_to(SCRIPTS / name)
    (deploy / "scripts" / "install-gateway-agent.sh").symlink_to(
        SCRIPTS / "install" / "install-gateway-agent.sh")
    env = tmp_path / "fleet.env"
    env.write_text("TELEGRAM_BOT_TOKEN_PI=" + "pi-" + "bot\n"
                   "TELEGRAM_ALLOWED_USERS=1\nTELEGRAM_HOME_CHANNEL=1\n"
                   "GATEWAY_SECRET=" + "s" * 8 + "\n")
    # launchctl stub: a job is "loaded" when $HOME/jobs/<label> exists, and its
    # content is what `launchctl list` prints. Every call is logged.
    _exe(tmp_path / "bin" / "launchctl",
         'echo "$@" >> "$HOME/launchctl.log"\n'
         '[ "$1" = list ] || exit 0\n[ -f "$HOME/jobs/$2" ] && cat "$HOME/jobs/$2" || exit 113\n')
    (tmp_path / "jobs").mkdir()
    pi = _exe(tmp_path / "pi-home" / "pi", "echo 1.0\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(deploy))
    monkeypatch.setenv("FLEET_ENV_FILE", str(env))
    monkeypatch.setenv("HERMES_ENV_FILE", str(tmp_path / "no-hermes.env"))
    monkeypatch.setenv("PI_BIN", str(pi))
    return {"home": tmp_path, "deploy": deploy, "env": env, "pi": pi}


def _legacy(host) -> dict:
    """The shape shipped before the turn adapter: the bare pi binary."""
    adapter = str(host["deploy"] / "scripts" / "fleet_gateway" / "pi_control.py")
    return {"state_namespace": "pi", "backends": [{
        "name": "pi", "kind": "command", "command": [str(host["pi"])], "output": "raw",
        "session": "per_chat", "session_args": ["--session-id", "{session_id}"],
        "model_args": ["--model", "{model}"], "model": "m/x",
        "commands": {
            "compact": {"argv": [PY, adapter, "compact", "--session-id", "{session_id}"]},
            "doctor": {"argv": [PY, adapter, "doctor"]}}}],
        "bots": [{"token_ref": "TELEGRAM_BOT_TOKEN_PI", "channel": "telegram"}],
        "routing": {"default": "pi"}}


def _write(host, cfg, name="gateway-pi.yaml") -> Path:
    path = host["deploy"] / name
    path.write_text(cfg if isinstance(cfg, str) else json.dumps(cfg))
    return path


def _load(host, label="com.fleet.gateway-pi", running=True):
    (host["home"] / "jobs" / label).write_text('{ "PID" = 7; }' if running else "{ }")


def _check(host):
    res = Results()
    G.check_gateway_integrations(res)
    assert len(res.checks) == 1
    return res.checks[0]


def _upgraded(host):
    cfg = _legacy(host)
    cfg["backends"][0].update(CR.turn_upgrade(cfg["backends"][0]))
    return cfg


def test_a_healthy_running_integration_passes(host):
    _write(host, _upgraded(host))
    _load(host)
    name, status, detail, _ = _check(host)
    assert (name, status) == ("Gateway integration: gateway-pi.yaml", "PASS"), detail


def test_the_old_job_name_still_counts_as_running(host):
    _write(host, _upgraded(host))
    _load(host, "com.hermes.fleet-gateway-pi")
    assert _check(host)[1] == "PASS"


def test_the_old_generic_config_name_fails_with_the_rename_command(host):
    _write(host, _upgraded(host), name="gateway.yaml")
    _load(host, "com.fleet." + "fleet-gateway")
    _, status, detail, fix = _check(host)
    assert status == "FAIL" and "named for its agent" in detail, detail
    assert "fleet-update.sh  # renames it" in fix


def test_not_loaded_warns_with_the_command_and_starts_nothing(host):
    _write(host, _upgraded(host))
    _, status, detail, fix = _check(host)
    assert status == "WARN" and "not loaded" in detail
    assert "install-gateway-agent.sh pi" in fix
    assert "bootstrap" not in (host["home"] / "launchctl.log").read_text()


def test_loaded_but_not_running_fails(host):
    _write(host, _upgraded(host))
    _load(host, running=False)
    assert _check(host)[1] == "FAIL"


@pytest.mark.parametrize("break_it, says", [
    (lambda c, h: h["env"].write_text("TELEGRAM_ALLOWED_USERS=1\n"), "GATEWAY_SECRET"),
    (lambda c, h: c["bots"][0].update(token_ref="TELEGRAM_BOT_TOKEN_NOPE"), "is not set"),
    (lambda c, h: c["backends"][0].update(command=["/home/<user>/x"]), "placeholder"),
    (lambda c, h: c["backends"][0].update(command=["/no/such/pi"]), "does not exist"),
    (lambda c, h: c["backends"][0].update(session_args=["--x"]), "daemon rejects"),
    (lambda c, h: h["pi"].write_text("#!/bin/sh\nexit 1\n"), "doctor FAILED"),
    (lambda c, h: c["backends"][0].setdefault("env", {}).update(
        FLEET_SESSION_REPO="/no/repo"), "FLEET_SESSION_REPO"),
])
def test_each_breakage_is_named_and_fails_only_when_loaded(host, break_it, says):
    cfg = _upgraded(host)
    cfg["backends"][0].get("env", {}).pop("PI_BIN", None)
    break_it(cfg, host)
    _write(host, cfg)
    _, status, detail, _ = _check(host)
    assert status == "WARN" and says in detail, detail
    _load(host)
    assert _check(host)[1] == "FAIL"


def test_invalid_json_is_reported(host):
    _write(host, '{\n  # a comment\n}')
    _, status, detail, _ = _check(host)
    assert status == "WARN" and "not readable JSON" in detail


def test_a_legacy_config_is_reported_as_repairable(host):
    _write(host, _legacy(host))
    _load(host)
    _, status, detail, fix = _check(host)
    assert status == "WARN" and "legacy command" in detail and "config_repair.py" in fix


def test_fix_upgrades_backs_up_and_restarts_only_a_loaded_job(host):
    path = _write(host, _legacy(host))
    original = path.read_bytes()
    _load(host)
    ok, messages = G.repair_and_restart(host["deploy"])
    assert ok and messages == ["restarted com.fleet.gateway-pi"]
    backend = json.loads(path.read_text())["backends"][0]
    assert backend["command"][1:] == [str(host["deploy"] / "scripts/fleet_gateway/pi_control.py"), "turn"]
    assert backend["stream_stderr"] is True and backend["env"]["PI_BIN"] == str(host["pi"])
    assert path.with_name("gateway-pi.yaml.before-repair").read_bytes() == original
    assert _check(host)[1] == "PASS"
    assert G.repair_and_restart(host["deploy"]) == (True, [])          # idempotent


def test_fix_never_starts_an_unloaded_bot(host):
    _write(host, _legacy(host))
    assert G.repair_and_restart(host["deploy"]) == (True, [])
    log = (host["home"] / "launchctl.log").read_text()
    assert "kickstart" not in log and "bootstrap" not in log


def test_the_backup_is_never_wider_than_the_config(host, monkeypatch):
    """Even if the final chmod fails under an open umask, the copy stays private."""
    def no_chmod(*_a, **_k):
        raise OSError("chmod refused")
    monkeypatch.setattr(CR.os, "chmod", no_chmod)
    copy = host["home"] / "copy"
    old = os.umask(0)
    try:
        with pytest.raises(OSError):
            CR.write_private(copy, b"x", 0o600)
    finally:
        os.umask(old)
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600


@pytest.mark.parametrize("custom", [
    {"command": ["PI", "--thinking", "high"]},
    {"command": ["/opt/wrapper"]},
    {"session_args": ["--session", "{session_id}"]},
    {"model_args": ["-m", "{model}"]},
    {"output": "last_line"},
])
def test_a_customised_backend_is_never_rewritten(host, custom):
    backend = _legacy(host)["backends"][0]
    backend.update(custom)
    assert CR.turn_upgrade(backend) is None


def test_the_upgraded_command_answers_through_the_real_argv_builder(host):
    """The daemon's argv for the upgraded config must be one `turn` accepts."""
    host["pi"].write_text(
        "#!/bin/sh\necho '{\"type\":\"message_end\",\"message\":{\"role\":\"assistant\","
        "\"content\":[{\"type\":\"text\",\"text\":\"pong\"}]}}'\n")
    backend = _upgraded(host)["backends"][0]
    spec = agents.AgentSpec.from_dict(backend)
    argv = agents.CommandBackend(spec)._argv("ping", "chat-1")
    run = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                         env={**os.environ, **{"PI_BIN": backend["env"]["PI_BIN"]}})
    assert run.returncode == 0 and run.stdout.strip() == "pong", run.stderr


@pytest.mark.parametrize("example", sorted(SCRIPTS.glob("gateway*.example.yaml")),
                         ids=lambda p: p.name)
def test_every_shipped_example_loads_the_way_the_daemon_loads_it(example):
    cfg = json.loads(example.read_text())
    agents.build_backends(cfg["backends"], {"bus_url": "", "bus_headers": {}, "secret": "x"})


def test_the_doctor_runs_it_and_the_deploy_ships_it():
    cli = (SCRIPTS / "manage" / "fleet_doctor" / "cli.py").read_text()
    assert "\n        check_gateway_integrations,\n" in cli
    update = (SCRIPTS / "fleet-update.sh").read_text()
    for src in ("fleet_doctor/gateway_integrations.py", "ops/scripts/gateway-pi.example.yaml"):
        assert src in update
    body = update[update.index("repair_gateway_configs() {"):]
    assert "restart_running_fleet_gateways" in body[:body.index("\n}")]
