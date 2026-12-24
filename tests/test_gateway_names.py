"""Every fleet gateway is named for its agent (docs/plans/gateway-per-agent-names.md).

The old generic gateway.yaml and its job are renamed with their chat state; the
launchctl/systemctl stand-ins come from test_service_rename.py.
"""
import json
import re
import subprocess
from pathlib import Path

import pytest

from test_service_rename import REPO, Host

DOUBLED = "fleet-"  # old labels are built from parts
OLD = f"com.fleet.{DOUBLED}gateway"
CONFIG = {"bots": [{"token_ref": "PI_TELEGRAM_BOT_TOKEN"}],
          "backends": [{"name": "pi", "kind": "command"}], "routing": {"default": "pi"}}
BOOKS = {"state/gateway-sessions.json": '{"7": 3}', "state/gateway-models.json": '{"7": "m"}',
         "state/gateway-restarts.json": "{}", "paired_chats.json": "[7]"}
RENAMED = {"state/gateway-sessions.json": "state/gateway-pi-sessions.json",
           "state/gateway-models.json": "state/gateway-pi-models.json",
           "state/gateway-restarts.json": "state/gateway-pi-restarts.json",
           "paired_chats.json": "paired_chats-pi.json"}


def _deploy(host, config=CONFIG):
    deploy = host.home / ".steadfaste-fleet"
    (deploy / "state").mkdir(parents=True)
    (deploy / "gateway.yaml").write_text(json.dumps(config))
    (deploy / "gateway.yaml").chmod(0o600)
    (deploy / "state" / "gateway-offset-PI_TELEGRAM_BOT_TOKEN.json").write_text("41")
    for rel, body in BOOKS.items():
        (deploy / rel).write_text(body)
    return deploy


def _old_job(host, runner, running=True):
    if runner == "launchd":
        (host.agents / f"{OLD}.plist").write_text(
            f"<string>{OLD}</string>\n<string>run --config $HOME/.steadfaste-fleet/gateway.yaml "
            f">>$HOME/Library/Logs/{OLD}.log</string>\n")
        if running:
            host.add("loaded", OLD)
    else:
        (host.units / "fleet-gateway.service").write_text(
            "[Service]\nExecStart=run --config %h/.steadfaste-fleet/gateway.yaml\n")
        if running:
            host.add("loaded", "fleet-gateway.service")
            host.add("enabled", "fleet-gateway.service")


def _job(host, runner, name="pi"):
    if runner == "launchd":
        return host.agents / f"com.fleet.gateway-{name}.plist", f"com.fleet.gateway-{name}"
    return host.units / f"fleet-gateway-{name}.service", f"fleet-gateway-{name}.service"


def _assert_renamed(deploy):
    cfg = json.loads((deploy / "gateway-pi.yaml").read_text())
    assert cfg == {**CONFIG, "state_namespace": "pi"}
    assert (deploy / "gateway-pi.yaml").stat().st_mode & 0o777 == 0o600
    assert not (deploy / "gateway.yaml").exists()
    for old, new in RENAMED.items():
        assert (deploy / new).read_text() == BOOKS[old]
        assert not (deploy / old).exists()
    assert (deploy / "state" / "gateway-offset-PI_TELEGRAM_BOT_TOKEN.json").read_text() == "41"
    assert not (deploy / "state" / "old-services" / "gateway-primary.journal").exists()


def _assert_untouched(deploy):
    assert json.loads((deploy / "gateway.yaml").read_text()) == CONFIG
    for rel, body in BOOKS.items():
        assert (deploy / rel).read_text() == body
    assert not (deploy / "gateway-pi.yaml").exists()
    assert not any((deploy / new).exists() for new in RENAMED.values())


@pytest.fixture(params=["launchd", "systemd"])
def host(request, tmp_path):
    h = Host(tmp_path, request.param)
    h.runner = request.param
    return h


def test_old_gateway_is_renamed_for_its_agent_with_its_history(host):
    deploy = _deploy(host)
    _old_job(host, host.runner)
    proc = host.run("fleet_move_services")
    assert proc.returncode == 0, proc.stderr
    job, running = _job(host, host.runner)
    assert "gateway-pi.yaml" in job.read_text() and "/gateway.yaml" not in job.read_text()
    assert host.get("loaded") == [running]
    _assert_renamed(deploy)
    again = host.run("fleet_move_services")
    assert again.returncode == 0 and "✓" not in again.stderr
    _assert_renamed(deploy)


def test_a_paused_gateway_is_renamed_and_stays_paused(host):
    deploy = _deploy(host)
    _old_job(host, host.runner, running=False)
    assert host.run("fleet_move_services").returncode == 0
    assert _job(host, host.runner)[0].exists() and host.get("loaded") == []
    _assert_renamed(deploy)


def test_a_new_job_that_will_not_start_leaves_everything_as_it_was(host):
    deploy = _deploy(host)
    _old_job(host, host.runner)
    before = host.get("loaded")
    proc = host.run("fleet_move_services", STUB_BROKEN=_job(host, host.runner)[1])
    assert proc.returncode != 0
    assert host.get("loaded") == before
    assert not _job(host, host.runner)[0].exists()
    _assert_untouched(deploy)


@pytest.mark.parametrize("new_started", [False, True])
def test_an_interrupted_rename_is_finished_or_redone(host, new_started):
    deploy = _deploy(host)
    _old_job(host, host.runner, running=False)
    job, running = _job(host, host.runner)
    subprocess.run(["python3", str(REPO / "ops/scripts/fleet_gateway/rename.py"), "copy",
                    str(deploy)], check=True, capture_output=True, timeout=30)
    job.write_text("half written --config gateway-pi.yaml\n")
    if new_started:
        host.add("loaded", running)
    elif host.runner == "launchd":
        (deploy / "state" / "old-services" / "gateway-pi.loading").write_text("")
    else:
        (deploy / "state" / "old-services" / "gateway-primary.active").write_text("")
    proc = host.run("fleet_move_services")
    assert proc.returncode == 0, proc.stderr
    assert host.get("loaded") == [running]          # one poller, never two
    old_files = [p for p in (host.agents, host.units) for p in p.iterdir()
                 if p.name in (f"{OLD}.plist", "fleet-gateway.service")]
    assert old_files == []
    _assert_renamed(deploy)


def test_an_existing_gateway_of_that_agent_stops_the_rename(host):
    deploy = _deploy(host)
    _old_job(host, host.runner)
    (deploy / "gateway-pi.yaml").write_text("{}")
    before = host.get("loaded")
    proc = host.run("fleet_move_services")
    assert proc.returncode != 0 and "already there" in proc.stderr
    assert host.get("loaded") == before
    assert (deploy / "gateway.yaml").exists() and (deploy / "gateway-pi.yaml").read_text() == "{}"


@pytest.mark.parametrize("config,name", [
    ({"backends": ["hermes"], "routing": {"default": "hermes"}}, "hermes"),
    ({"backends": [{"name": "codex"}, {"name": "pi"}], "routing": {"default": "gone"}}, "codex"),
])
def test_the_name_comes_from_the_backend(tmp_path, config, name):
    host = Host(tmp_path, "launchd")
    deploy = _deploy(host, config)
    assert host.run("fleet_move_services").returncode == 0
    assert (deploy / f"gateway-{name}.yaml").exists()


def test_a_backend_that_cannot_be_a_name_changes_nothing(tmp_path):
    host = Host(tmp_path, "launchd")
    deploy = _deploy(host, {"backends": ["Bad Name"]})
    proc = host.run("fleet_move_services")
    assert proc.returncode != 0 and "cannot name this gateway" in proc.stderr
    assert (deploy / "gateway.yaml").exists()


GENERIC = re.compile(r"com\.fleet\.fleet-|(?<![-\w])gateway\.yaml|fleet-gateway\.(service|plist)")
# the bus relay (msg-gateway.py) is not an agent gateway and keeps its own file name
SCOPE = ["ops/scripts/fleet-update.sh", "ops/scripts/install", "ops/scripts/lib",
         "ops/install/install.sh", "ops/services/dashboard", "docs/templates"]


def _generic_lines(rel, text):
    return [f"{rel}:{n}" for n, line in enumerate(text.splitlines(), 1)
            if GENERIC.search(line) and "old name" not in line]


def test_nothing_the_fleet_installs_has_a_generic_gateway_name():
    tracked = subprocess.run(["git", "ls-files", *SCOPE], cwd=REPO, capture_output=True,
                             text=True, check=True, timeout=60).stdout.split()
    offenders = []
    for rel in tracked:
        if (REPO / rel).is_file() and not rel.endswith(".md"):
            offenders += _generic_lines(rel, (REPO / rel).read_text(errors="ignore"))
    assert offenders == []


@pytest.mark.parametrize("line", ["LABEL=com.fleet." + "fleet-update",
                                  "cp x $DEPLOY/gateway" + ".yaml"])
def test_the_generic_name_scan_can_fail(line):
    assert _generic_lines("x", line) == ["x:1"]


@pytest.mark.parametrize("name", sorted(p.name for p in (REPO / "ops/scripts").glob("gateway*.example.yaml")))
def test_every_example_config_is_named_for_its_agent(name):
    """A copy of an example must pass the installer, which requires the namespace."""
    agent = name[len("gateway-"):].split(".")[0].split("-")[0]
    assert json.loads((REPO / "ops/scripts" / name).read_text())["state_namespace"] == agent


def _copy_dashboard(tmp_path, installed):
    """Run fleet-update.sh's own copy_file for the dashboard LaunchAgent."""
    src = (REPO / "ops/scripts/fleet-update.sh").read_text()
    funcs = "".join(src[src.index(f"{n}() {{"):src.index("\n}\n", src.index(f"{n}() {{")) + 3]
                    for n in ("_fleet_label", "_install_over", "copy_file"))
    agents = tmp_path / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    if installed:
        (agents / f"{installed}.plist").write_text("old")
    new = tmp_path / "new.plist"
    new.write_text("new")
    dest = agents / "com.fleet.dashboard.plist"
    script = ('warn() { echo "$*"; }; info() { :; }; DRY_RUN=false\n'
              f'REPO_DIR="{tmp_path}"; STATE_DIR="{tmp_path}/state"\n' + funcs +
              f'copy_file "{new}" "{dest}"\n')
    proc = subprocess.run(["bash", "-c", script], env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True, timeout=30)
    return proc, dest


@pytest.mark.parametrize("old", [f"com.fleet.{DOUBLED}dashboard", "com.hermes.fleet-dashboard",
                                 "com.hermes.dashboard"])
def test_a_service_still_on_an_old_name_gets_no_second_job_file(tmp_path, old):
    proc, dest = _copy_dashboard(tmp_path, old)
    assert not dest.exists() and "not written" in proc.stdout, proc.stdout + proc.stderr


def test_the_job_file_is_written_when_no_old_name_is_installed(tmp_path):
    proc, dest = _copy_dashboard(tmp_path, None)
    assert dest.read_text() == "new", proc.stdout + proc.stderr


HERMES_ERA = "com.hermes.fleet-gateway"


def _two_old_copies(tmp_path):
    host = Host(tmp_path, "launchd")
    deploy = _deploy(host)
    _old_job(host, "launchd", running=False)
    (host.agents / f"{HERMES_ERA}.plist").write_text(f"<string>{HERMES_ERA}</string>\n")
    host.add("loaded", HERMES_ERA)
    return host, deploy


def test_the_running_copy_decides_when_two_old_jobs_are_installed(tmp_path):
    host, deploy = _two_old_copies(tmp_path)
    proc = host.run("fleet_move_services")
    assert proc.returncode == 0, proc.stderr
    assert host.get("loaded") == ["com.fleet.gateway-pi"]
    assert host.files(host.agents) == ["com.fleet.gateway-pi.plist"]
    _assert_renamed(deploy)


def test_an_old_copy_that_will_not_stop_stays_installed_and_is_reported(tmp_path):
    host, _ = _two_old_copies(tmp_path)
    host.add("loaded", OLD)
    proc = host.run("fleet_move_services", STUB_STUCK=HERMES_ERA)
    assert proc.returncode != 0
    assert f"{HERMES_ERA} did not stop" in proc.stderr
    assert (host.agents / f"{HERMES_ERA}.plist").exists()


@pytest.mark.parametrize("old", [f"com.fleet.{DOUBLED}update", "com.hermes.fleet-update"])
def test_uninstalling_the_nightly_update_leaves_no_update_job(tmp_path, old):
    host = Host(tmp_path, "launchd")
    (host.agents / f"{old}.plist").write_text(f"<string>{old}</string>\n")
    host.add("loaded", old)
    proc = subprocess.run(
        ["bash", str(REPO / "ops/scripts/install/install-fleet-update-cron.sh"), "--uninstall"],
        env={**host.env, "FLEET_OS": "macos"}, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert host.files(host.agents) == [] and host.get("loaded") == []
