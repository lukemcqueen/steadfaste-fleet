#!/usr/bin/env python3
"""Fleet crons come from the MANIFEST, not from Hermes (cycle 12124).

`fleet-bus-bridge-generate.py --from-manifest` builds the bridge units for
every in-scope, bridge-eligible no_agent cron in ops/install/cron-manifest.yaml,
so a host WITHOUT Hermes still gets its fleet crons. Hermes stays an
integration: a name with any Hermes row is left to the Hermes adapter.

Hermetic: tmp HOME, tmp manifest, tmp jobs.json, tmp launchd/systemd dirs; the
service-manager seam (`gen._run`) is replaced, so no test touches real
launchd, systemd, ~/.hermes or ~/.steadfaste-fleet.
"""
from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
GEN = REPO / "ops" / "scripts" / "fleet-bus-bridge-generate.py"

_spec = importlib.util.spec_from_file_location("bridge_gen_manifest_ut", GEN)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)

MANIFEST = """\
version: 1
crons:
- name: job-every
  scope: universal
  schedule: every 10m
  script: job-every.py
  deliver: local
  no_agent: true
- name: job-daily
  scope: universal
  schedule: 0 3 * * *
  script: job-daily.py
  deliver: telegram:{{HOME_CHANNEL}}
  no_agent: true
- name: job-agent
  scope: universal
  schedule: 0 4 * * *
  script: ''
  prompt: do a thing
  no_agent: false
- name: job-orch
  scope: orchestrator
  schedule: 0 5 * * *
  script: job-orch.py
  no_agent: true
- name: job-needs-cli
  scope: universal
  schedule: 0 6 * * *
  script: job-needs-cli.py
  no_agent: true
  requires:
  - definitely-not-a-real-cli-xyz
- name: job-on-hermes
  scope: universal
  schedule: 0 7 * * *
  script: job-on-hermes.py
  no_agent: true
"""


@pytest.fixture
def host(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FLEET_PYTHON", sys.executable)
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", "4242")
    manifest = tmp_path / "cron-manifest.yaml"
    manifest.write_text(MANIFEST)
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps({"jobs": [{"name": "job-on-hermes", "enabled": False}]}))
    cm = gen.load_cron_manifest_module()
    monkeypatch.setattr(cm, "_is_orchestrator", lambda: False)
    monkeypatch.setattr(gen, "load_cron_manifest_module", lambda: cm)
    calls = []

    def fake_run(cmd):
        calls.append(list(cmd))
        return host_state["rc"].get(tuple(cmd[:3]), 0), ""

    host_state = {"rc": {}, "calls": calls}
    monkeypatch.setattr(gen, "_run", fake_run)
    return types.SimpleNamespace(
        tmp=tmp_path, manifest=manifest, jobs=jobs, cm=cm, calls=calls, state=host_state,
        launchd=tmp_path / "LaunchAgents", units=tmp_path / "systemd-user")


def _args(host, **kw):
    a = dict(manifest=str(host.manifest), only=None, dry_run=False, activate=False)
    a.update(kw)
    return types.SimpleNamespace(**a)


def _go(host, launchd=True, **kw):
    return gen.main_from_manifest(_args(host, **kw), jobs_file=host.jobs, launchd=launchd,
                                  units_dir=host.units, launchd_dir=host.launchd)


# ── planning ─────────────────────────────────────────────────────────────────

def test_manifest_schedule_shapes():
    assert gen.manifest_schedule("every 10m") == {"kind": "every", "every": "10m",
                                                  "display": "every 10m"}
    assert gen.manifest_schedule("0 3 * * *") == {"kind": "cron", "expr": "0 3 * * *"}
    assert gen.instance_to_launchd(gen.manifest_schedule("every 360m")) == ("interval", 21600)


def test_plan_filters_scope_eligibility_requires_and_one_owner(host):
    crons = host.cm.load_manifest(host.manifest)
    entries, skipped = gen.plan_from_manifest(
        crons, in_scope=host.cm.is_in_scope, hermes_names={"job-on-hermes"},
        expand=host.cm._expand_placeholders)
    assert [e["name"] for e in entries] == ["job-every", "job-daily"]
    why = dict(skipped)
    assert "not bridge-eligible" in why["job-agent"]
    assert "definitely-not-a-real-cli-xyz" in why["job-needs-cli"]
    assert "left on Hermes" in why["job-on-hermes"]
    assert "job-orch" not in why, "out-of-scope crons are not this host's: silent"
    daily = next(e for e in entries if e["name"] == "job-daily")
    assert daily["deliver"] == "telegram:4242" and not daily["downgraded"]


def test_empty_channel_downgrades_to_local_and_says_so(host, monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", "")
    assert _go(host) == 0
    out = capsys.readouterr().out
    assert "DOWNGRADED-DELIVERY job-daily" in out
    pl = plistlib.loads((host.launchd / "com.fleet-bridge-job-daily.plist").read_bytes())
    assert pl["ProgramArguments"][-2:] == ["--deliver", "local"]


def test_runner_is_the_generators_sibling():
    assert gen.runner_path() == GEN.resolve().with_name("fleet-bus-bridge-run.py")
    assert gen.runner_path().is_file()


# ── launchd ──────────────────────────────────────────────────────────────────

def test_launchd_writes_then_is_idempotent(host, capsys):
    assert _go(host) == 0
    p = host.launchd / "com.fleet-bridge-job-every.plist"
    pl = plistlib.loads(p.read_bytes())
    assert pl["StartInterval"] == 600
    assert pl["ProgramArguments"][:2] == [sys.executable, str(gen.runner_path())]
    assert sorted(x.name for x in host.launchd.iterdir()) == [
        "com.fleet-bridge-job-daily.plist", "com.fleet-bridge-job-every.plist"]
    before = p.stat().st_mtime_ns
    capsys.readouterr()
    assert _go(host) == 0
    assert "0 created, 0 updated, 2 unchanged" in capsys.readouterr().out
    assert p.stat().st_mtime_ns == before


def test_launchd_activation_loads_created_and_unloaded_only(host):
    assert _go(host, activate=True) == 0
    boots = [c for c in host.calls if c[1] == "bootstrap"]
    assert len(boots) == 2, "both created plists are loaded"
    host.calls.clear()
    # unchanged + loaded → only a `print` probe, no reload
    assert _go(host, activate=True) == 0
    assert {c[1] for c in host.calls} == {"print"}
    host.calls.clear()
    # unchanged + NOT loaded → bootstrap
    host.state["rc"][("launchctl", "print", f"gui/{os.getuid()}/com.fleet-bridge-job-every")] = 113
    assert _go(host, activate=True) == 0
    assert [c for c in host.calls if c[1] == "bootstrap"] == [
        ["launchctl", "bootstrap", f"gui/{os.getuid()}",
         str(host.launchd / "com.fleet-bridge-job-every.plist")]]


def test_launchd_hand_set_disabled_is_not_a_pause(host):
    """The pause file is the only authority: a hand-set Disabled=true cannot be
    told apart from a generator-written one, so it is converged back on."""
    assert _go(host) == 0
    p = host.launchd / "com.fleet-bridge-job-every.plist"
    pl = plistlib.loads(p.read_bytes())
    pl["Disabled"] = True
    p.write_bytes(plistlib.dumps(pl))
    host.calls.clear()
    assert _go(host, activate=True) == 0
    assert "Disabled" not in plistlib.loads(p.read_bytes())
    assert any(c[1] == "bootstrap" and c[-1] == str(p) for c in host.calls)


def test_launchd_unpause_lifts_the_pause(host, monkeypatch):
    """Close-review ADV-12124-1 (high): removing the name from the pause file
    must un-pause the job on the next run."""
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(host.tmp))
    pause = host.tmp / "cron-bridge-paused"
    pause.write_text("job-daily\n")
    assert _go(host, activate=True) == 0
    p = host.launchd / "com.fleet-bridge-job-daily.plist"
    assert plistlib.loads(p.read_bytes()).get("Disabled") is True
    pause.write_text("")
    host.calls.clear()
    assert _go(host, activate=True) == 0
    assert "Disabled" not in plistlib.loads(p.read_bytes())
    assert ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(p)] in host.calls


def test_launchd_pause_list_marks_disabled_and_unloads(host, monkeypatch):
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(host.tmp))
    assert _go(host, activate=True) == 0
    (host.tmp / "cron-bridge-paused").write_text("job-daily\n")
    host.calls.clear()
    assert _go(host, activate=True) == 0
    p = host.launchd / "com.fleet-bridge-job-daily.plist"
    assert plistlib.loads(p.read_bytes()).get("Disabled") is True
    label = f"gui/{os.getuid()}/com.fleet-bridge-job-daily"
    assert ["launchctl", "bootout", label] in host.calls
    assert not any(c[1] == "bootstrap" and "job-daily" in c[-1] for c in host.calls)


def test_launchd_bootstrap_failure_is_rc1(host):
    host.state["rc"][("launchctl", "bootstrap", f"gui/{os.getuid()}")] = 5
    assert _go(host, activate=True) == 1


# ── systemd ──────────────────────────────────────────────────────────────────

def _enable_link(host, name):
    wants = host.units / "timers.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    (wants / f"fleet-bridge-{name}.timer").symlink_to(host.units / f"fleet-bridge-{name}.timer")


def test_systemd_created_enabled_updated_restarted(host):
    assert _go(host, launchd=False, activate=True) == 0
    assert ["systemctl", "--user", "daemon-reload"] in host.calls
    assert ["systemctl", "--user", "enable", "--now", "fleet-bridge-job-every.timer"] in host.calls
    svc = (host.units / "fleet-bridge-job-every.service").read_text()
    assert "KillMode=process" in svc and f"{gen.runner_path()} --name job-every" in svc
    assert "OnCalendar=*-*-* *:0/10:00" in (host.units / "fleet-bridge-job-every.timer").read_text()
    _enable_link(host, "job-every")
    _enable_link(host, "job-daily")
    host.manifest.write_text(MANIFEST.replace("every 10m", "every 5m"))
    host.calls.clear()
    assert _go(host, launchd=False, activate=True) == 0
    assert ["systemctl", "--user", "restart", "fleet-bridge-job-every.timer"] in host.calls
    assert not any("enable" in c for c in host.calls)


def test_systemd_generated_without_activate_is_not_a_pause(host, capsys):
    """Regression (Linux container, cycle 12124): units written by a plain run
    are not enabled yet; the next --activate run must enable them, not read
    'not enabled' as an operator pause."""
    assert _go(host, launchd=False) == 0
    assert "0 paused" in capsys.readouterr().out
    host.calls.clear()
    assert _go(host, launchd=False, activate=True) == 0
    assert ["systemctl", "--user", "enable", "--now", "fleet-bridge-job-every.timer"] in host.calls
    assert ["systemctl", "--user", "enable", "--now", "fleet-bridge-job-daily.timer"] in host.calls


def test_systemd_pause_list_disables_and_never_reenables(host, monkeypatch):
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(host.tmp))
    assert _go(host, launchd=False, activate=True) == 0
    _enable_link(host, "job-daily")
    (host.tmp / "cron-bridge-paused").write_text("# maintenance\njob-daily  # until Friday\n")
    host.calls.clear()
    assert _go(host, launchd=False, activate=True) == 0
    assert ["systemctl", "--user", "disable", "--now", "fleet-bridge-job-daily.timer"] in host.calls
    (host.units / "timers.target.wants" / "fleet-bridge-job-daily.timer").unlink()
    host.calls.clear()
    assert _go(host, launchd=False, activate=True) == 0
    assert not any("fleet-bridge-job-daily" in " ".join(c) for c in host.calls)


def test_systemd_without_user_manager_could_not_activate(host):
    host.state["rc"][("systemctl", "--user", "show-environment")] = 1
    assert _go(host, launchd=False, activate=True) == 3


# ── fail closed ──────────────────────────────────────────────────────────────

def test_unreadable_manifest_is_rc3(host):
    host.manifest.write_text("crons: [unclosed")
    assert _go(host) == 3


def test_corrupt_jobs_json_is_rc3_one_owner_unverifiable(host):
    host.jobs.write_text("{not json")
    assert _go(host) == 3
    assert not host.launchd.exists(), "nothing written when one-owner cannot be verified"


def test_existing_unit_plus_hermes_row_is_reported_double_owner(host, capsys):
    """Close-review ADV-12124-2: the generator never GIVES a Hermes-owned name a
    unit, and when one already exists it says so instead of staying silent."""
    host.jobs.unlink()
    assert _go(host) == 0
    host.jobs.write_text(json.dumps({"jobs": [{"name": "job-on-hermes", "enabled": True}]}))
    capsys.readouterr()
    assert _go(host, activate=True) == 0
    out = capsys.readouterr().out
    assert "DOUBLE-OWNER job-on-hermes" in out and "fix-cron-bridge-duplicates" in out
    assert "DOUBLE-OWNER job-every" not in out


def test_no_hermes_at_all_still_schedules_fleet_crons(host):
    host.jobs.unlink()
    assert _go(host) == 0
    assert (host.launchd / "com.fleet-bridge-job-on-hermes.plist").exists()


def test_activate_requires_from_manifest(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["gen", "--activate"])
    with pytest.raises(SystemExit):
        gen.main()


# ── doctor coverage ──────────────────────────────────────────────────────────

sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))
sys.path.insert(0, str(REPO / "ops" / "scripts"))
import fleet_doctor.checks as C  # noqa: E402


class _Res:
    def __init__(self):
        self.rows = []

    def add(self, name, status, detail="", fix=""):
        self.rows.append((name, status, detail, fix))


def test_doctor_warns_unscheduled_and_infos_paused_on_hermes(host, monkeypatch):
    monkeypatch.setattr(C, "_load_cron_manifest_mod", lambda: types.SimpleNamespace(
        load_manifest=lambda: host.cm.load_manifest(host.manifest),
        is_in_scope=host.cm.is_in_scope))
    monkeypatch.setattr(C, "_bridge_unit_names", lambda: {"job-every"})
    res = _Res()
    C._check_manifest_bridge_coverage(res, [{"name": "job-on-hermes", "enabled": False}])
    by = {r[1]: r for r in res.rows}
    assert "job-daily" in by["WARN"][2] and "job-every" not in by["WARN"][2]
    assert "job-needs-cli" not in by["WARN"][2], "a job whose required CLI is absent is not a gap"
    assert "job-on-hermes" in by["INFO"][2]


def test_doctor_coverage_passes_when_all_scheduled(host, monkeypatch):
    monkeypatch.setattr(C, "_load_cron_manifest_mod", lambda: types.SimpleNamespace(
        load_manifest=lambda: host.cm.load_manifest(host.manifest),
        is_in_scope=host.cm.is_in_scope))
    monkeypatch.setattr(C, "_bridge_unit_names", lambda: {"job-every", "job-daily", "job-on-hermes"})
    res = _Res()
    C._check_manifest_bridge_coverage(res, [])
    assert [r[1] for r in res.rows] == ["PASS"]
