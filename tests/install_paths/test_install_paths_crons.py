"""The cron gap (cycle 11920 phase C): install.sh no longer installs the
orchestrator crons, so `fleet install` (which the local install flow runs) does —
on orchestrator hosts only, under the same Hermes gate as the Hermes crons, and
idempotently. The agent-learning job is agent-learning-collector, a Hermes cron
install-crons.sh creates; its retired send-agent-learning installer stays deleted.
"""
from __future__ import annotations

import subprocess

from fleet_fixture import REPO

ORCH = REPO / "ops" / "scripts" / "install" / "install-orch-crons.sh"

# A stateful hermes CLI stub: `cron create --name X` records X; `cron list` prints them.
HERMES_STATEFUL = r'''
state="$HOME/.hermes-stub-crons"
if [ "$1 $2" = "cron create" ]; then
  shift 2
  while [ $# -gt 0 ]; do [ "$1" = "--name" ] && { echo "Name: $2" >> "$state"; break; }; shift; done
  exit 0
fi
if [ "$1 $2" = "cron list" ]; then [ -f "$state" ] && cat "$state"; exit 0; fi
'''


def as_orchestrator(env, host="moses"):
    """hostname + getent stubs: the orchestrator rule (hostname moses|esther AND home
    /home/<host>) holds without touching the real host."""
    env.stub("hostname", f'echo {host}; exit 0')
    env.stub("getent", f'echo "u:x:1:1::/home/{host}:/bin/bash"; exit 0')


def fleet(env, clone, *args, **kw):
    return env.run(["bash", clone / "ops/scripts/fleet/bin/fleet", *args], timeout=600, **kw)


def installed(env):
    clone = env.make_clone(env.home / "steadfaste-fleet", full=True)
    env.stub_deploy(clone)
    assert env.run(["bash", clone / "ops/scripts/fleet-update.sh"]).returncode == 0
    r = env.run(["bash", clone / "ops/scripts/install/paths.inc.sh", "resolve", "cli",
                 "--write=force"], extra_env={"FLEET_REPO": str(clone)})
    assert r.returncode == 0, r.stderr
    return clone


def stub_orch_script(env):
    p = env.deploy / "scripts" / "install-orch-crons.sh"
    p.write_text('#!/bin/bash\necho "orch-crons $*" >> "$FLEET_STUB_LOG"\n')
    return p


def orch_runs(env):
    return [l for l in env.calls.read_text().splitlines() if l.startswith("orch-crons")] \
        if env.calls.exists() else []


def test_is_orchestrator_verb(fleet_env):
    surf = REPO / "ops/scripts/install/mcp-surface.inc.sh"
    assert fleet_env.run(["bash", surf, "is-orchestrator"]).returncode == 1
    as_orchestrator(fleet_env)
    assert fleet_env.run(["bash", surf, "is-orchestrator"]).returncode == 0


def test_fleet_install_runs_orch_crons_on_an_orchestrator_only(fleet_env):
    clone = installed(fleet_env)
    stub_orch_script(fleet_env)
    fleet_env.stub("hermes")
    r = fleet(fleet_env, clone, "install")
    assert "── orchestrator crons" in r.stdout and "not an orchestrator host" in r.stdout
    assert orch_runs(fleet_env) == []
    as_orchestrator(fleet_env)
    r = fleet(fleet_env, clone, "install")
    assert orch_runs(fleet_env) == ["orch-crons "], r.stdout[-2000:]


def test_orch_crons_follow_the_hermes_gate(fleet_env):
    clone = installed(fleet_env)
    stub_orch_script(fleet_env)
    as_orchestrator(fleet_env)
    fleet_env.stub("hermes")
    marker = fleet_env.deploy / "state" / "harness-optout" / "hermes"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("x\n")
    r = fleet(fleet_env, clone, "install")
    assert "orchestrator crons are Hermes crons" in r.stdout
    assert orch_runs(fleet_env) == []


def test_install_orch_crons_is_idempotent(fleet_env):
    as_orchestrator(fleet_env)
    fleet_env.stub("hermes", HERMES_STATEFUL)
    he = fleet_env.home / ".hermes"
    he.mkdir()
    (he / ".env").write_text("TELEGRAM_HOME_CHANNEL=0\n")
    env = {"LLM_CRON_MODEL": "m", "LLM_CRON_PROVIDER": "p"}
    r1 = fleet_env.run(["bash", ORCH], extra_env=env)
    assert r1.returncode == 0, (r1.stdout[-2000:], r1.stderr[-2000:])
    first = [c for c in fleet_env.calls_of("hermes") if c.startswith("hermes cron create")]
    assert first, "the first run creates crons"
    r2 = fleet_env.run(["bash", ORCH], extra_env=env)
    assert r2.returncode == 0, r2.stderr[-2000:]
    second = [c for c in fleet_env.calls_of("hermes") if c.startswith("hermes cron create")]
    assert second == first, "a second run creates nothing new"


def test_agent_learning_job_is_an_install_crons_hermes_cron():
    src = (REPO / "ops/scripts/install-crons.sh").read_text()
    assert 'create_cron "agent-learning-collector"' in src
    tracked = subprocess.run(["git", "-C", str(REPO), "ls-files", "--",
                              "*install-send-agent-learning-cron.sh"],
                             capture_output=True, text=True).stdout.strip()
    assert tracked == "", "the retired learning-cron installer stays deleted"
