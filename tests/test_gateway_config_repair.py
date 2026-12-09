"""Live gateway configs are brought up to contract; the primary gateway is addressable.

(c) fleet_gateway/config_repair.py adds the adapters' commands.doctor to
    configs that predate it (found 2026-12-09: gateway.yaml and
    gateway-claude.yaml on titus had none, so install --check never ran it).
(d) install-gateway-agent.sh <agent> finds an agent whose bot is the PRIMARY
    gateway (gateway.yaml), e.g. `pi --check`, on launchd and on systemd.

Hermetic: every path is under tmp_path; launchctl/systemctl are stubs; no real
HOME, deploy directory, job runner, network or Telegram is touched.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "gw_config_repair", _REPO / "ops" / "scripts" / "fleet_gateway" / "config_repair.py")
CR = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(CR)
INSTALLER = _REPO / "ops" / "scripts" / "install" / "install-gateway-agent.sh"
FLEET_UPDATE = _REPO / "ops" / "scripts" / "fleet-update.sh"


def _backend(name, script, extra_cmds=None):
    cmds = {"compact": {"argv": ["/usr/bin/python3", f"/home/u/.steadfaste-fleet/scripts/fleet_gateway/{script}",
                                 "compact", "--session-id", "{session_id}"], "timeout_s": 420}}
    cmds.update(extra_cmds or {})
    return {"name": name, "kind": "command", "argv": ["/bin/" + name], "commands": cmds}


def _write(path: Path, cfg) -> Path:
    path.write_text(cfg if isinstance(cfg, str) else json.dumps(cfg, indent=2))
    return path


# ── (c) config repair ─────────────────────────────────────────────────────────
def test_doctor_is_derived_from_the_hosts_own_adapter_path(tmp_path):
    p = _write(tmp_path / "gateway.yaml", {"bots": [{"token_ref": "PI"}],
                                           "backends": [_backend("pi", "pi_control.py")]})
    assert CR.run(tmp_path, "apply") == 0
    doc = json.loads(p.read_text())["backends"][0]["commands"]["doctor"]
    assert doc["argv"] == ["/usr/bin/python3",
                           "/home/u/.steadfaste-fleet/scripts/fleet_gateway/pi_control.py", "doctor"]
    assert doc["timeout_s"] > 30            # outlives the adapter's own 30s probe


def test_claude_config_gets_the_claude_doctor_and_nothing_else_changes(tmp_path):
    cfg = {"state_namespace": "claude", "bots": [{"token_ref": "C"}],
           "backends": [_backend("claude", "claude_control.py")], "menu": ["x"]}
    p = _write(tmp_path / "gateway-claude.yaml", cfg)
    CR.run(tmp_path, "apply")
    new = json.loads(p.read_text())
    assert "claude --version" in new["backends"][0]["commands"]["doctor"]["description"]
    del new["backends"][0]["commands"]["doctor"]
    assert new == cfg


def test_repair_is_idempotent(tmp_path):
    p = _write(tmp_path / "gateway.yaml", {"backends": [_backend("pi", "pi_control.py")]})
    CR.run(tmp_path, "apply")
    first = p.read_bytes()
    out = []
    class W:  # collects output
        def write(self, s): out.append(s)
        def flush(self): pass
    assert CR.run(tmp_path, "apply", out=W()) == 0
    assert p.read_bytes() == first and "".join(out).strip() == ""


def test_an_existing_doctor_is_never_replaced(tmp_path):
    mine = {"argv": ["/opt/x", "doctor"], "timeout_s": 5}
    p = _write(tmp_path / "gateway.yaml",
               {"backends": [_backend("pi", "pi_control.py", {"doctor": mine})]})
    before = p.read_bytes()
    CR.run(tmp_path, "apply")
    assert p.read_bytes() == before


def test_unknown_adapter_is_reported_not_invented(tmp_path, capsys):
    p = _write(tmp_path / "gateway-codex.yaml",
               {"backends": [_backend("codex", "codex_control.py"),
                             {"name": "bare", "kind": "command", "argv": ["/bin/x"]}]})
    before = p.read_bytes()
    assert CR.run(tmp_path, "apply", out=sys.stdout) == 0
    assert p.read_bytes() == before
    err = capsys.readouterr().out
    assert "'codex'" in err and "'bare'" in err and "add it by hand" in err


def test_examples_and_non_command_backends_are_untouched(tmp_path):
    ex = _write(tmp_path / "gateway-claude.example.yaml",
                {"backends": [_backend("claude", "claude_control.py")]})
    hermes = _write(tmp_path / "gateway.yaml", {"backends": [{"name": "hermes", "kind": "hermes"}]})
    before = (ex.read_bytes(), hermes.read_bytes())
    CR.run(tmp_path, "apply")
    assert (ex.read_bytes(), hermes.read_bytes()) == before


def test_check_and_dry_run_never_write(tmp_path):
    p = _write(tmp_path / "gateway.yaml", {"backends": [_backend("pi", "pi_control.py")]})
    before = p.read_bytes()
    assert CR.run(tmp_path, "check") == 1
    assert CR.run(tmp_path, "dry-run") == 0
    assert p.read_bytes() == before
    CR.run(tmp_path, "apply")
    assert CR.run(tmp_path, "check") == 0


def test_file_mode_is_kept(tmp_path):
    p = _write(tmp_path / "gateway.yaml", {"backends": [_backend("pi", "pi_control.py")]})
    p.chmod(0o600)
    CR.run(tmp_path, "apply")
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert not [f for f in tmp_path.iterdir() if f.name.startswith(".gateway")]   # no temp left


def test_an_edit_made_meanwhile_is_not_clobbered(tmp_path, monkeypatch):
    p = _write(tmp_path / "gateway.yaml", {"backends": [_backend("pi", "pi_control.py")]})
    real = CR.write_if_unchanged

    def racing(path, original, cfg):
        path.write_text('{"backends": [], "operator": "edited"}')   # lands mid-repair
        return real(path, original, cfg)
    monkeypatch.setattr(CR, "write_if_unchanged", racing)
    CR.run(tmp_path, "apply")
    assert json.loads(p.read_text())["operator"] == "edited"


def test_unreadable_config_is_reported_and_left_alone(tmp_path):
    p = _write(tmp_path / "gateway.yaml", "{not json")
    assert CR.run(tmp_path, "apply") == 1
    assert p.read_text() == "{not json"


def test_cli_with_no_deploy_dir_is_a_no_op(tmp_path):
    r = subprocess.run([sys.executable, str(_spec.origin), "--deploy", str(tmp_path / "nope")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "nothing to repair" in r.stdout


def test_fleet_update_deploys_and_runs_the_repair():
    src = FLEET_UPDATE.read_text()
    assert ('register "ops/scripts/fleet_gateway/config_repair.py" '
            '"${FLEET_DEPLOY_HOME}/scripts/fleet_gateway/config_repair.py"') in src
    main = src[src.index("\n  install_precommit_hook\n"):]
    assert "\n  repair_gateway_configs\n" in main[:400]
    body = src[src.index("repair_gateway_configs() {"):]
    body = body[:body.index("\n}\n")]
    assert "--dry-run" in body and "config_repair.py" in body


# ── (d) the primary gateway is addressable by its agent's name ────────────────
def _setup(tmp_path, configs, env_lines):
    deploy = tmp_path / "deploy"
    (deploy / "templates").mkdir(parents=True)
    shutil.copy(_REPO / "docs" / "templates" / "com.hermes.fleet-gateway.plist",
                deploy / "templates" / "com.hermes.fleet-gateway.plist")
    shutil.copy(_REPO / "docs" / "templates" / "fleet-gateway.service",
                deploy / "templates" / "fleet-gateway.service")
    for name, cfg in configs.items():
        _write(deploy / name, cfg)
    env_file = tmp_path / "fleet.env"
    env_file.write_text("\n".join(env_lines) + "\n")
    hermes_env = tmp_path / "hermes.env"
    hermes_env.write_text("TELEGRAM_BOT_TOKEN=999:hermes\n")
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("TELEGRAM")}
    env.update(FLEET_DEPLOY_HOME=str(deploy), FLEET_ENV_FILE=str(env_file),
               HERMES_ENV_FILE=str(hermes_env), HOME=str(home), GATEWAY_LOAD_RETRY_S="0")
    return env, home


def _pi_primary(doctor_ok=True):
    b = {"name": "pi", "kind": "command", "argv": ["/bin/pi"],
         "commands": {"doctor": {"argv": [sys.executable, "-c",
                                          "pass" if doctor_ok else "raise SystemExit(3)"],
                                 "timeout_s": 30}}}
    return {"bots": [{"token_ref": "PI_TELEGRAM_BOT_TOKEN"}], "backends": [b]}


def _check(env, agent):
    return subprocess.run(["bash", str(INSTALLER), agent, "--check"],
                          capture_output=True, text=True, env=env, timeout=120)


def test_pi_check_validates_the_primary_gateway_yaml(tmp_path):
    env, _ = _setup(tmp_path, {"gateway.yaml": _pi_primary()},
                    ["PI_TELEGRAM_BOT_TOKEN=222:pi"])
    r = _check(env, "pi")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert "pi is the primary gateway (gateway.yaml)" in out
    assert "default — primary gateway" in out and "doctor ok" in out
    assert "222:pi" not in out


def test_the_primary_still_fails_a_broken_cli(tmp_path):
    env, _ = _setup(tmp_path, {"gateway.yaml": _pi_primary(doctor_ok=False)},
                    ["PI_TELEGRAM_BOT_TOKEN=222:pi"])
    r = _check(env, "pi")
    assert r.returncode == 1 and "doctor FAILED" in r.stdout + r.stderr


def test_an_agent_the_primary_does_not_serve_still_needs_its_own_config(tmp_path):
    env, _ = _setup(tmp_path, {"gateway.yaml": _pi_primary()},
                    ["PI_TELEGRAM_BOT_TOKEN=222:pi"])
    r = _check(env, "codex")
    assert r.returncode == 1 and "no config at" in r.stderr and "gateway-codex.yaml" in r.stderr


def test_an_own_config_wins_over_the_primary_and_must_be_a_different_bot(tmp_path):
    own = {"state_namespace": "pi2", "bots": [{"token_ref": "PI2_TOKEN"}]}
    env, _ = _setup(tmp_path, {"gateway.yaml": _pi_primary(), "gateway-pi.yaml": own},
                    ["PI_TELEGRAM_BOT_TOKEN=222:pi", "PI2_TOKEN=222:pi"])
    r = _check(env, "pi")
    assert "primary gateway" not in r.stdout
    assert r.returncode == 1 and "same bot as gateway.yaml" in r.stderr


def _toolbin(tmp_path, runner):
    """A PATH holding only what the installer needs, plus a stub job runner.
    The stub records calls and reports every job as loaded/active."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("bash", "python3", "sed", "grep", "cp", "mv", "rm", "mkdir", "dirname",
                 "basename", "id", "cat", "sleep", "plutil"):
        found = shutil.which(tool)
        if found:
            (bindir / tool).symlink_to(found)
    log = tmp_path / f"{runner}.log"
    body = {"launchctl": 'echo "$*" >> {log}\nexit 0\n',
            "systemctl": 'echo "$*" >> {log}\nexit 0\n'}[runner].format(log=log)
    (bindir / runner).write_text("#!/bin/bash\n" + body)
    (bindir / runner).chmod(0o755)
    py = bindir / "python3"
    if not py.exists():
        py.symlink_to(sys.executable)
    return str(bindir), log


@pytest.mark.parametrize("runner", ["launchctl", "systemctl"])
def test_installing_the_primary_reloads_its_own_job_never_a_duplicate(tmp_path, runner):
    env, home = _setup(tmp_path, {"gateway.yaml": _pi_primary()},
                       ["PI_TELEGRAM_BOT_TOKEN=222:pi"])
    env["PATH"], log = _toolbin(tmp_path, runner)
    r = subprocess.run([shutil.which("bash"), str(INSTALLER), "pi"],
                       capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text()
    if runner == "launchctl":
        job = home / "Library" / "LaunchAgents" / "com.hermes.fleet-gateway.plist"
        assert "bootstrap" in calls and "com.hermes.fleet-gateway.plist" in calls
        assert not list(job.parent.glob("com.hermes.fleet-gateway-*"))
    else:
        job = home / ".config" / "systemd" / "user" / "fleet-gateway.service"
        assert "enable --now fleet-gateway.service" in calls
        assert not list(job.parent.glob("fleet-gateway-*"))
    assert job.read_text().count("gateway.yaml") >= 1
    assert "gateway-pi.yaml" not in job.read_text()


def test_with_no_job_runner_check_works_and_install_refuses_clearly(tmp_path):
    """A host with neither launchctl nor systemctl (a container, a Linux box
    without systemd) can still validate; only loading a job needs a runner."""
    env, home = _setup(tmp_path, {"gateway.yaml": _pi_primary()},
                       ["PI_TELEGRAM_BOT_TOKEN=222:pi"])
    env["PATH"], _log = _toolbin(tmp_path, "systemctl")
    (Path(env["PATH"]) / "systemctl").unlink()           # no runner at all
    bash = shutil.which("bash")
    r = subprocess.run([bash, str(INSTALLER), "pi", "--check"],
                       capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run([bash, str(INSTALLER), "pi"],
                       capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 1 and "cannot load the gateway job" in r.stderr
    assert not (home / "Library").exists() and not (home / ".config").exists()
    r = subprocess.run([bash, str(INSTALLER), "--restart-loaded"],
                       capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 1 and "cannot restart gateway jobs" in r.stderr
