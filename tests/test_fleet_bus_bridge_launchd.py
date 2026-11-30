#!/usr/bin/env python3
"""Hermetic tests for the launchd mode of ops/scripts/fleet-bus-bridge-generate.py.

Pins the cron→launchd translator and plist emission for the macOS bridge
(cycle 10482, launchd-bridge-macos). Expected values are the MEASURED outputs
of the functions, derived from `man launchd.plist` semantics:

  * StartCalendarInterval is "a dictionary of integers or array of dictionaries
    of integers"; missing arguments are wildcards. Multiple dictionaries
    schedule multiple calendar intervals.
  * Weekday: "0 and 7 are Sunday" — the SAME convention as cron, so the
    mapping is identity (no remap).
  * Day+Weekday both set: job starts "if either one matches" — cron DOW/DOM
    OR semantics.
  * StartInterval (seconds) is the interval primitive; launchd has no */N
    minute or hour step inside StartCalendarInterval.
  * AbandonProcessGroup=true disables launchd killing remaining processes in
    the job's process group when the job's main process exits — the analog of
    systemd KillMode=process.

Import-safe: the module only runs its CLI under `if __name__ == "__main__"`.
"""
import importlib.util
import json
import plistlib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
GEN = REPO / "ops" / "scripts" / "fleet-bus-bridge-generate.py"
CM = REPO / "ops" / "scripts" / "manage" / "cron_manifest.py"

_spec = importlib.util.spec_from_file_location("fleet_bus_bridge_generate_launchd_ut", GEN)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)

_cm_spec = importlib.util.spec_from_file_location("cron_manifest_launchd_ut", CM)
cm = importlib.util.module_from_spec(_cm_spec)
_cm_spec.loader.exec_module(cm)


# ── cron → StartCalendarInterval / StartInterval ───────────────────────────

@pytest.mark.parametrize("expr,expected", [
    # single daily time
    ("0 3 * * *", [{"Minute": 0, "Hour": 3}]),
    # multiple hours → array of dicts, one per firing time
    ("0 8,20 * * *", [{"Minute": 0, "Hour": 8}, {"Minute": 0, "Hour": 20}]),
    # hour range → one dict per hour in range
    ("30 9-17 * * *", [{"Minute": 30, "Hour": h} for h in range(9, 18)]),
    # weekly, Weekday identity mapping (cron 1 = Mon = launchd 1)
    ("0 4 * * 1", [{"Minute": 0, "Hour": 4, "Weekday": 1}]),
    # cron 0 = Sunday = launchd 0 (identity, no remap)
    ("0 23 * * 0", [{"Minute": 0, "Hour": 23, "Weekday": 0}]),
    # cron 7 = Sunday = launchd 7 (identity)
    ("5 2 * * 7", [{"Minute": 5, "Hour": 2, "Weekday": 7}]),
    # weekday list + multi-hour: cron fires at each (hour, weekday) pair =
    # cartesian product (13:30 AND 20:30 on Mon-Fri, 10 dicts, hour-major).
    ("30 13,20 * * 1-5",
     [{"Minute": 30, "Hour": 13, "Weekday": w} for w in range(1, 6)]
     + [{"Minute": 30, "Hour": 20, "Weekday": w} for w in range(1, 6)]),
    # hour step 0 */N * * * → one dict per hour 0,N,2N,...
    ("0 */6 * * *", [{"Minute": 0, "Hour": h} for h in range(0, 24, 6)]),
    # day-of-month (dom) fixed: same as daily (dom is a wildcard in cron if
    # day-of-week is set; a FIXED dom is the OR-match case — see below)
    ("0 3 1 * *", [{"Minute": 0, "Hour": 3, "Day": 1}]),
])
def test_cron_to_launchd_calendar(expr, expected):
    got = gen.cron_to_launchd(expr)
    assert got == expected, f"{expr}: {got} != {expected}"


@pytest.mark.parametrize("expr,expected", [
    # minute step → StartInterval seconds (launchd has no */N calendar step)
    ("*/10 * * * *", 600),
    ("*/30 * * * *", 1800),
])
def test_cron_to_launchd_interval(expr, expected):
    got = gen.cron_to_launchd(expr)
    # translator returns a tuple (kind, payload); interval kind carries seconds
    assert got == ("interval", expected), f"{expr}: {got}"


@pytest.mark.parametrize("expr", ["@daily", "* * * *", "bad", "*/5 * * * * *", ""])
def test_cron_to_launchd_unsupported_returns_none(expr):
    assert gen.cron_to_launchd(expr) is None


def test_cron_to_launchd_none_is_safe():
    """Adversarial gate (A4) fuzzes None into str params — the translators
    must return None, never raise AttributeError on expr.split()."""
    assert gen.parse_cron(None) is None
    assert gen.cron_to_launchd(None) is None
    assert gen.instance_to_launchd(None) is None
    assert gen.instance_to_launchd({}) is None


@pytest.mark.parametrize("sched,expected", [
    ({"kind": "every", "every": "2h"}, ("interval", 7200)),
    ({"every": "360m"}, ("interval", 21600)),
    ({"every": "10m"}, ("interval", 600)),
    ({"display": "every 5m"}, ("interval", 300)),
    ({"every": "70m"}, None),            # non-dividing minute step → refuse
    ({"every": "90m"}, None),            # >=60 but not whole hour → refuse
])
def test_instance_to_launchd(sched, expected):
    got = gen.instance_to_launchd(sched)
    assert got == expected, f"{sched}: {got}"


# ── plist emission ─────────────────────────────────────────────────────────

def test_build_plist_roundtrip_and_keys():
    """build_plist returns bytes parseable by plistlib with the contract keys."""
    data = gen.build_launchd_plist(
        name="agent-ip-submission",
        script="agent-ip-submission.sh",
        deliver="origin",
        interpreter="/Users/luke/.steadfaste-fleet/venv/bin/python3",
        runner="/Users/luke/steadfaste-fleet/ops/scripts/fleet-bus-bridge-run.py",
        calendar=[{"Minute": 0, "Hour": 3}],
        disabled=False,
    )
    pl = plistlib.loads(data)
    assert pl["Label"] == "com.fleet-bridge-agent-ip-submission"
    assert pl["ProgramArguments"][0] == "/Users/luke/.steadfaste-fleet/venv/bin/python3"
    assert pl["ProgramArguments"][1] == "/Users/luke/steadfaste-fleet/ops/scripts/fleet-bus-bridge-run.py"
    assert "--name" in pl["ProgramArguments"]
    assert "agent-ip-submission" in pl["ProgramArguments"]
    assert pl["StartCalendarInterval"] == [{"Minute": 0, "Hour": 3}]
    assert pl["AbandonProcessGroup"] is True  # KillMode=process analog
    assert pl.get("Disabled", False) is False
    assert pl["RunAtLoad"] is False


def test_build_plist_disabled_paused_job():
    """A job paused for a reason carries Disabled=true → NOT bridge-owned."""
    data = gen.build_launchd_plist(
        name="agent-daily-bible-reading",
        script="agent-daily-bible-reading.py",
        deliver="origin",
        interpreter="/Users/luke/.steadfaste-fleet/venv/bin/python3",
        runner="/Users/luke/steadfaste-fleet/ops/scripts/fleet-bus-bridge-run.py",
        calendar=[{"Minute": 0, "Hour": 1}],
        disabled=True,
    )
    pl = plistlib.loads(data)
    assert pl["Disabled"] is True


def test_build_plist_interval_schedule():
    """StartInterval schedule → plist carries StartInterval seconds."""
    data = gen.build_launchd_plist(
        name="agent-message-handler",
        script="agent-message-handler.py",
        deliver="local",
        interpreter="/Users/luke/.steadfaste-fleet/venv/bin/python3",
        runner="/Users/luke/steadfaste-fleet/ops/scripts/fleet-bus-bridge-run.py",
        interval=300,
        disabled=False,
    )
    pl = plistlib.loads(data)
    assert pl["StartInterval"] == 300
    assert "StartCalendarInterval" not in pl


# ── cron_manifest._bridge_owned_launchd (darwin ownership marker) ───────────

def test_bridge_owned_launchd_only_non_disabled_plists(tmp_path):
    """Owned = plist present WITHOUT Disabled; Disabled=true is NOT owned;
    foreign plists are ignored."""
    (tmp_path / "com.fleet-bridge-agent-a.plist").write_bytes(
        gen.build_launchd_plist(
            name="agent-a", script="a.sh", deliver="",
            interpreter="/usr/bin/python3", runner="/x/run.py",
            calendar=[{"Minute": 0, "Hour": 3}], disabled=False))
    (tmp_path / "com.fleet-bridge-agent-b.plist").write_bytes(
        gen.build_launchd_plist(
            name="agent-b", script="b.sh", deliver="",
            interpreter="/usr/bin/python3", runner="/x/run.py",
            calendar=[{"Minute": 0, "Hour": 3}], disabled=True))
    (tmp_path / "com.other.thing.plist").write_bytes(b"<plist/>")
    assert cm._bridge_owned_launchd(tmp_path) == {"agent-a"}


def _doctor_verdicts(units, owned, declared, live):
    """Call classify_bridge_ownership from fleet_doctor.checks hermetic —
    no filesystem, no yaml, no launchctl."""
    import sys
    sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))
    sys.path.insert(0, str(REPO / "ops" / "scripts"))
    import fleet_doctor.checks as _c
    return _c.classify_bridge_ownership(
        unit_names=set(units), owned_names=set(owned),
        declared=set(declared), live=set(live), platform_kind="launchd")


def test_bridge_owned_launchd_missing_dir_is_empty(tmp_path):
    assert cm._bridge_owned_launchd(tmp_path / "nope") == set()


def test_bridge_owned_launchd_unreadable_plist_not_owned(tmp_path):
    p = tmp_path / "com.fleet-bridge-agent-c.plist"
    p.write_bytes(b"not a plist")
    assert cm._bridge_owned_launchd(tmp_path) == set()


def test_generator_skips_paused_jobs(tmp_path, monkeypatch):
    """A paused (enabled=false) job gets NO plist — it keeps its Hermes row
    and the migration-gap logic exempts it. Writing Disabled=true plists for
    paused host-local crons created UNDECLARED-plist noise (measured on the
    2026-11-30 launchd migration); the generator now skips them entirely."""
    jobs = {"jobs": [
        {"name": "agent-paused", "no_agent": True, "script": "x.sh",
         "enabled": False, "schedule": {"kind": "cron", "expr": "0 3 * * *"}},
        {"name": "agent-live", "no_agent": True, "script": "y.sh",
         "enabled": True, "schedule": {"kind": "cron", "expr": "0 4 * * *"}},
    ]}
    jf = tmp_path / "jobs.json"
    jf.write_text(json.dumps(jobs))
    out = tmp_path / "LaunchAgents"
    args = type("A", (), {"only": None, "dry_run": False})()
    rc = gen._main_launchd(args, jf, out)
    assert rc == 0
    plists = sorted(p.name for p in out.glob("*.plist"))
    assert plists == ["com.fleet-bridge-agent-live.plist"], plists
    # paused job's plist must not exist
    assert not (out / "com.fleet-bridge-agent-paused.plist").exists()


def test_disabled_plist_plus_hermes_row_is_not_double_ownership():
    """A job paused for a reason keeps a Disabled=true plist AND its Hermes
    row by design (runbook: 'leave those paused in Hermes'). The DOUBLE
    condition must test the OWNED (enabled) set, not any-state units —
    regression found when the launchd migration generated Disabled plists for
    paused jobs and the any-state set flagged them as double owners."""
    # owned set empty (plists all Disabled) + live Hermes rows → correct
    # paused shape, silent.
    vs2 = _doctor_verdicts(
        units={"agent-hermes-update"}, owned=set(),
        declared={"agent-hermes-update"}, live={"agent-hermes-update"})
    assert vs2 == [], f"paused job must be silent, got {vs2}"
    # owned (enabled) + live row → DOUBLE OWNERSHIP.
    vs3 = _doctor_verdicts(
        units={"agent-ip-submission"}, owned={"agent-ip-submission"},
        declared={"agent-ip-submission"}, live={"agent-ip-submission"})
    assert any("DOUBLE OWNERSHIP" in v["detail"] for v in vs3)


def test_launchd_plist_roundtrip_ownership_marker(tmp_path):
    """A generated (non-disabled) plist must be detected as owned after a
    write→read roundtrip; a Disabled one must not — the exact contract the
    installers and doctor consume."""
    for name, disabled, expected in [("agent-d", False, {"agent-d"}),
                                     ("agent-e", True, set())]:
        d = tmp_path / name
        d.mkdir()
        p = d / f"com.fleet-bridge-{name}.plist"
        p.write_bytes(gen.build_launchd_plist(
            name=name, script="x.sh", deliver="",
            interpreter="/usr/bin/python3", runner="/x/run.py",
            calendar=[{"Minute": 0, "Hour": 3}], disabled=disabled))
        assert cm._bridge_owned_launchd(d) == expected
