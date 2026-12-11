"""Stage 3 of docs/plans/fleet-naming.md: services move to fleet names.

launchctl and systemctl are stand-ins that keep their state in a file, so no
real service is touched. FLEET_SERVICE_RUNNER picks the runner explicitly.
"""
import os
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "ops" / "scripts" / "lib" / "fleet-services.sh"

LAUNCHCTL = r'''#!/usr/bin/env bash
S="$STUB_STATE"; echo "launchctl $*" >> "$S/calls"
case "$1" in
  list) grep -qx "$2" "$S/loaded" ;;
  bootout)
    label="${2##*/}"
    [[ " ${STUB_STUCK:-} " == *" $label "* ]] && exit 1
    grep -vx "$label" "$S/loaded" > "$S/tmp"; mv "$S/tmp" "$S/loaded" ;;
  bootstrap)
    label="$(basename "$3" .plist)"
    [[ " ${STUB_BROKEN:-} " == *" $label "* ]] && { echo "Bootstrap failed" >&2; exit 5; }
    grep -qx "$label" "$S/loaded" || echo "$label" >> "$S/loaded" ;;
  unload)
    grep -vx "$(basename "$2" .plist)" "$S/loaded" > "$S/tmp"; mv "$S/tmp" "$S/loaded" ;;
  print-disabled) for d in ${STUB_DISABLED:-}; do echo "  \"$d\" => disabled"; done ;;
esac
'''

SYSTEMCTL = r'''#!/usr/bin/env bash
S="$STUB_STATE"; shift; echo "systemctl $*" >> "$S/calls"
verb="$1"; shift; [[ "$1" == "--quiet" ]] && shift
unit="${1:-}"
case "$verb" in
  is-enabled) grep -qx "$unit" "$S/enabled" ;;
  is-active)  grep -qx "$unit" "$S/loaded" ;;
  enable)  grep -qx "$unit" "$S/enabled" || echo "$unit" >> "$S/enabled" ;;
  disable) grep -vx "$unit" "$S/enabled" > "$S/tmp"; mv "$S/tmp" "$S/enabled" ;;
  start)
    [[ " ${STUB_BROKEN:-} " == *" $unit "* ]] && exit 1
    grep -qx "$unit" "$S/loaded" || echo "$unit" >> "$S/loaded" ;;
  stop) grep -vx "$unit" "$S/loaded" > "$S/tmp"; mv "$S/tmp" "$S/loaded" ;;
esac
'''

PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>Label</key><string>com.hermes.{name}</string>
  <key>Log</key><string>$HOME/Library/Logs/com.hermes.{name}.log</string>
  <key>Other</key><string>com.hermes.{name}-claude and ai.hermes.gateway</string>
</dict></plist>
"""


class Host:
    def __init__(self, tmp_path, runner):
        self.home = tmp_path / "home"
        self.state = tmp_path / "stub"
        bin_dir = tmp_path / "bin"
        self.agents = self.home / "Library" / "LaunchAgents"
        self.units = self.home / ".config" / "systemd" / "user"
        for d in (self.agents, self.units, self.state, bin_dir):
            d.mkdir(parents=True)
        for name in ("loaded", "enabled", "calls"):
            (self.state / name).write_text("")
        for name, body in (("launchctl", LAUNCHCTL), ("systemctl", SYSTEMCTL)):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.env = {
            "HOME": str(self.home), "PATH": f"{bin_dir}:/usr/bin:/bin",
            "STUB_STATE": str(self.state), "FLEET_SERVICE_RUNNER": runner,
            "FLEET_SERVICE_RETRY_S": "0",
        }

    def run(self, script, **env):
        return subprocess.run(
            ["bash", "-c", f'set -euo pipefail; source "{LIB}"; {script}'],
            env={**self.env, **env}, capture_output=True, text=True, timeout=60)

    def agent(self, name, loaded=True):
        (self.agents / f"com.hermes.{name}.plist").write_text(PLIST.format(name=name))
        if loaded:
            self.add("loaded", f"com.hermes.{name}")

    def add(self, what, value):
        with open(self.state / what, "a") as fh:
            fh.write(value + "\n")

    def get(self, what):
        return sorted((self.state / what).read_text().split())

    def files(self, directory):
        return sorted(p.name for p in directory.iterdir() if p.is_file())


@pytest.fixture
def mac(tmp_path):
    return Host(tmp_path / "mac", "launchd")


@pytest.fixture
def linux(tmp_path):
    return Host(tmp_path / "linux", "systemd")


def test_loaded_service_moves_and_stays_loaded(mac):
    mac.agent("fleet-gateway-claude")
    proc = mac.run("fleet_move_services")
    assert proc.returncode == 0, proc.stderr
    assert mac.files(mac.agents) == ["com.fleet.gateway-claude.plist"]
    assert mac.get("loaded") == ["com.fleet.gateway-claude"]
    body = (mac.agents / "com.fleet.gateway-claude.plist").read_text()
    assert "<string>com.fleet.gateway-claude</string>" in body
    assert "Logs/com.fleet.gateway-claude.log" in body
    # a longer name and Hermes's own service are not this service
    assert "com.hermes.fleet-gateway-claude-claude and ai.hermes.gateway" in body


def test_every_fleet_service_moves_and_others_are_left(mac):
    for name in ["fleet-gateway-claude", "fleet-dashboard", "fleet-update",
                 "health-push", "gateway"]:
        mac.agent(name)
    doubled = "com.fleet." + "fleet-gateway-pi"
    (mac.agents / f"{doubled}.plist").write_text(f"<string>{doubled}</string>")
    mac.add("loaded", doubled)
    assert mac.run("fleet_move_services").returncode == 0
    assert mac.get("loaded") == sorted(
        [f"com.fleet.{n}" for n in ("gateway-claude", "gateway-pi", "dashboard",
                                    "update", "health-push")] + ["com.hermes.gateway"])


def test_paused_service_is_renamed_but_not_started(mac):
    mac.agent("fleet-gateway-claude", loaded=False)
    assert mac.run("fleet_move_services").returncode == 0
    assert mac.files(mac.agents) == ["com.fleet.gateway-claude.plist"]
    assert mac.get("loaded") == []


def test_disabled_stays_disabled(mac):
    mac.agent("fleet-update", loaded=False)
    assert mac.run("fleet_move_services",
                   STUB_DISABLED="com.hermes.fleet-update").returncode == 0
    assert "launchctl disable gui/" in (mac.state / "calls").read_text()


def test_new_service_that_will_not_start_restores_the_old_one(mac):
    mac.agent("fleet-gateway-claude")
    proc = mac.run("fleet_move_services", STUB_BROKEN="com.fleet.gateway-claude")
    assert proc.returncode != 0
    assert mac.files(mac.agents) == ["com.hermes.fleet-gateway-claude.plist"]
    assert mac.get("loaded") == ["com.hermes.fleet-gateway-claude"]


def test_old_service_that_will_not_stop_changes_nothing(mac):
    mac.agent("fleet-gateway-claude")
    proc = mac.run("fleet_move_services", STUB_STUCK="com.hermes.fleet-gateway-claude")
    assert proc.returncode != 0
    assert mac.files(mac.agents) == ["com.hermes.fleet-gateway-claude.plist"]
    assert mac.get("loaded") == ["com.hermes.fleet-gateway-claude"]


def test_both_files_present_keeps_the_new_one_only(mac):
    mac.agent("fleet-dashboard", loaded=False)
    (mac.agents / "com.fleet.dashboard.plist").write_text("newer")
    mac.add("loaded", "com.fleet.dashboard")
    assert mac.run("fleet_move_services").returncode == 0
    assert mac.files(mac.agents) == ["com.fleet.dashboard.plist"]
    assert (mac.agents / "com.fleet.dashboard.plist").read_text() == "newer"


def test_rerun_finishes_an_interrupted_move(mac):
    (mac.agents / "com.fleet.dashboard.plist").write_text("x")
    marker = mac.home / ".steadfaste-fleet" / "state" / "old-services"
    marker.mkdir(parents=True)
    (marker / "dashboard.loading").write_text("")
    assert mac.run("fleet_move_services").returncode == 0
    assert mac.get("loaded") == ["com.fleet.dashboard"]
    assert not (marker / "dashboard.loading").exists()


def test_service_running_the_update_is_moved_after_it_exits(mac):
    mac.agent("fleet-update")
    proc = mac.run("fleet_move_services", XPC_SERVICE_NAME="com.hermes.fleet-update")
    assert proc.returncode == 0, proc.stderr
    deadline = time.time() + 30
    while time.time() < deadline and mac.get("loaded") != ["com.fleet.update"]:
        time.sleep(0.2)
    assert mac.get("loaded") == ["com.fleet.update"]
    assert mac.files(mac.agents) == ["com.fleet.update.plist"]


def _unit(linux, name, suffixes, running=True):
    for suffix in suffixes:
        (linux.units / f"{name}.{suffix}").write_text(f"Description={name}\n")
    if running:
        linux.add("loaded", f"{name}.{suffixes[-1]}")
        linux.add("enabled", f"{name}.{suffixes[-1]}")


def test_linux_units_move(linux):
    _unit(linux, "com.hermes.fleet-update", ["service", "timer"])
    _unit(linux, "hermes-agent-worker", ["service"])
    proc = linux.run("fleet_move_services")
    assert proc.returncode == 0, proc.stderr
    assert linux.files(linux.units) == [
        "fleet-agent-worker.service", "fleet-update.service", "fleet-update.timer"]
    expected = ["fleet-agent-worker.service", "fleet-update.timer"]
    assert linux.get("loaded") == expected
    assert linux.get("enabled") == expected


def test_linux_unit_that_will_not_start_restores_the_old_one(linux):
    _unit(linux, "hermes-agent-worker", ["service"])
    proc = linux.run("fleet_move_services", STUB_BROKEN="fleet-agent-worker.service")
    assert proc.returncode != 0
    assert linux.files(linux.units) == ["hermes-agent-worker.service"]
    assert linux.get("loaded") == ["hermes-agent-worker.service"]
    assert linux.get("enabled") == ["hermes-agent-worker.service"]


def test_nothing_installed_does_nothing(mac, linux):
    assert mac.run("fleet_move_services").returncode == 0
    assert (mac.state / "calls").read_text() == ""


def test_no_installer_creates_a_hermes_named_service():
    """Names Hermes owns stay; every service the fleet writes is fleet-named."""
    tracked = subprocess.run(
        ["git", "ls-files", "ops/install", "ops/scripts/install", "ops/scripts/agent",
         "ops/services", "docs/templates", "ops/scripts/fleet-update.sh"],
        cwd=REPO, capture_output=True, text=True, check=True).stdout.split()
    created = ("com.hermes.fleet-", "com.hermes.health-push", "hermes-agent-worker")
    offenders = []
    for rel in tracked:
        path = REPO / rel
        if rel.endswith(".md") or not path.is_file():
            continue
        for number, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
            # either-name lookups and clean-up of old installs say so on the line
            if any(c in line for c in created) and "old name" not in line:
                offenders.append(f"{rel}:{number}")
    assert offenders == []


# systemd-run stand-in: like the real one, the command gets only the variables
# passed with --setenv, and runs outside the caller.
SYSTEMD_RUN = r'''#!/usr/bin/env bash
echo "systemd-run $*" >> "$STUB_STATE/calls"
[[ -n "${STUB_NO_SYSTEMD_RUN:-}" ]] && exit 1
vars=("STUB_STATE=$STUB_STATE")
while [[ "$1" != "--" ]]; do
  [[ "$1" == --setenv=* ]] && vars+=("${1#--setenv=}")
  shift
done
shift
nohup env -i "${vars[@]}" "$@" >/dev/null 2>&1 &
'''


def _inside_old_worker(host, tmp_path):
    unit = host.units / "hermes-agent-worker.service"
    unit.write_text("[Service]\nExecStart=/bin/true\n")
    host.add("loaded", "hermes-agent-worker.service")
    host.add("enabled", "hermes-agent-worker.service")
    stub = tmp_path / "bin" / "systemd-run"
    stub.write_text(SYSTEMD_RUN)
    stub.chmod(0o755)
    cgroup = tmp_path / "cgroup"
    cgroup.write_text("0::/user.slice/app.slice/hermes-agent-worker.service\n")
    return {"FLEET_SERVICE_CGROUP": str(cgroup)}


def test_linux_unit_running_the_update_moves_from_outside_its_cgroup(tmp_path):
    host = Host(tmp_path, "systemd")
    env = _inside_old_worker(host, tmp_path)
    proc = host.run("fleet_move_services", **env)
    assert proc.returncode == 0, proc.stderr
    assert "systemd-run --user" in (host.state / "calls").read_text()
    new = host.units / "fleet-agent-worker.service"
    for _ in range(100):
        if "fleet-agent-worker.service" in (host.state / "loaded").read_text():
            break
        time.sleep(0.2)
    assert new.exists()
    assert "fleet-agent-worker.service" in (host.state / "loaded").read_text()
    assert not (host.units / "hermes-agent-worker.service").exists()


def test_linux_unit_stays_put_when_the_move_cannot_be_scheduled(tmp_path):
    host = Host(tmp_path, "systemd")
    env = _inside_old_worker(host, tmp_path)
    proc = host.run("fleet_move_services", STUB_NO_SYSTEMD_RUN="1", **env)
    assert proc.returncode != 0
    assert (host.units / "hermes-agent-worker.service").exists()
    assert "hermes-agent-worker.service" in (host.state / "loaded").read_text()


@pytest.mark.parametrize("old_installed,label", [
    (False, "com.fleet.gateway-pi"),
    (True, "com.hermes.fleet-gateway-pi"),  # old name
])
def test_system_check_reports_the_fleet_gateway(tmp_path, old_installed, label):
    host = Host(tmp_path, "launchd")
    uname = tmp_path / "bin" / "uname"
    uname.write_text("#!/bin/sh\necho Darwin\n")
    uname.chmod(0o755)
    if old_installed:
        host.agent("fleet-gateway-pi", loaded=False)
    host.add("loaded", label)
    deploy = host.home / ".steadfaste-fleet"
    deploy.mkdir(parents=True, exist_ok=True)
    (deploy / "gateway-pi.yaml").write_text("{}")
    source = (REPO / "ops/scripts/install/check-system.sh").read_text()
    start = source.index("check_service_manager() {")
    func = source[start:source.index("\n}\n", start) + 3]
    shim = 'for f in pass warn info fail; do eval "$f() { echo $f \\"\\$2\\"; }"; done\n'
    script = shim + "header() { :; }\njson_append() { :; }\nMODE=x\n" + func
    proc = subprocess.run(["bash", "-c", script + "check_service_manager"],
                          env=host.env, capture_output=True, text=True, timeout=60)
    line = [l for l in proc.stdout.splitlines() if "Fleet Gateway" in l]
    assert line and "not yet installed" not in line[0], proc.stdout + proc.stderr


def test_linux_rollback_says_when_the_old_unit_stays_down(tmp_path):
    host = Host(tmp_path, "systemd")
    (host.units / "hermes-agent-worker.service").write_text("[Service]\n")
    host.add("loaded", "hermes-agent-worker.service")
    proc = host.run("fleet_move_services || true",
                    STUB_BROKEN="fleet-agent-worker.service hermes-agent-worker.service")
    assert "could not restart hermes-agent-worker either" in proc.stderr  # old name
