"""fleet-bus-bridge tests — S2a systemd-timer bridge for no_agent cron jobs.

component-hermes-separation scope 2, slice S2a. Proves the bridge:
  - the RUNNER (fleet-bus-bridge-run.py) runs a job's script standalone and
    delivers non-empty stdout (silent-when-clean preserved), WITHOUT any Hermes
    runtime import;
  - the GENERATOR (fleet-bus-bridge-generate.py) maps simple no_agent jobs to
    systemd OnCalendar values that systemd-analyze validates, and skips only
    what it should (LLM/chained jobs, unsupported schedules).
"""
import importlib.util
import re
import shutil
import subprocess
import pytest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "ops" / "scripts"

# systemd-analyze is Linux-only; the OnCalendar validation cannot run on a
# macOS host (no systemd binary). Skipped there rather than failed — the
# suite must pass on every fleet host, and the launchd-mode tests cover the
# macOS equivalent (test_fleet_bus_bridge_launchd.py).
_needs_systemd_analyze = pytest.mark.skipif(
    shutil.which("systemd-analyze") is None,
    reason="systemd-analyze not available on this host (systemd is Linux-only)",
)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, str(SCRIPTS / f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── Generator schedule translation ──────────────────────────────────────────
def test_generator_maps_common_cron_forms():
    g = _load("fleet-bus-bridge-generate")
    cases = {
        "0 1 * * *": "*-*-* 01:00:00",
        "15 3 * * *": "*-*-* 03:15:00",
        "*/5 * * * *": "*-*-* *:0/5:00",
        # 0 */6 = every 6 HOURS → hour-step 00/6 (not minute-step *:00/6)
        "0 */6 * * *": "*-*-* 00/6:00:00",
        "17 * * * *": "*-*-* *:17:00",
        "0 9-18 * * 1-5": "Mon..Fri *-*-* 09..18:00:00",
        "0 11,17 * * 6": "Sat *-*-* 11,17:00:00",
    }
    for expr, want in cases.items():
        assert g.cron_to_oncalendar(expr) == want, f"{expr} -> {want}"


def test_generator_maps_interval_forms():
    g = _load("fleet-bus-bridge-generate")
    assert g.instance_interval({"kind": "every", "every": "5m"}) == "*-*-* *:0/5:00"
    assert g.instance_interval({"kind": "every", "every": "2h"}) == "*-*-* 00/2:00:00"
    assert g.instance_interval({"kind": "every", "every": "360m"}) == "*-*-* 00/6:00:00"


def test_generator_skips_unsupported():
    g = _load("fleet-bus-bridge-generate")
    assert g.cron_to_oncalendar("0 1 * * *")  # sanity
    assert g.cron_to_oncalendar("bad expr here") is None
    assert g.instance_interval({"kind": "every", "every": "70m"}) is None  # non-dividing
    assert g.instance_interval({}) is None


def test_generator_job_is_simple_filter():
    """The simple/no_agent filter decides what becomes a systemd unit. Each shape is
    declared INLINE so the four expectations are self-evident from this test."""
    g = _load("fleet-bus-bridge-generate")
    daily = {"name": "j-daily", "no_agent": True, "script": "x.py",
             "schedule": {"kind": "cron", "expr": "0 1 * * *"}}
    every5 = {"name": "j-every5min", "no_agent": True, "script": "y.py",
              "schedule": {"kind": "every", "every": "5m"}}
    llm = {"name": "j-llm", "no_agent": False, "script": "z.py",
           "schedule": {"kind": "cron", "expr": "0 0 * * *"}}
    chained = {"name": "j-chained", "no_agent": True, "script": "w.py",
               "context_from": "prev", "schedule": {"kind": "cron", "expr": "0 2 * * *"}}
    assert g.job_is_simple(daily) is True      # no_agent + cron expr
    assert g.job_is_simple(every5) is True     # no_agent + interval
    assert g.job_is_simple(llm) is False       # LLM job
    assert g.job_is_simple(chained) is False   # chained (context_from)


@_needs_systemd_analyze
def test_generated_on_calendar_values_all_pass_systemd():
    """Validate deterministic supported examples, independent of this host's cron db.

    The four job shapes are declared INLINE below (not borrowed from a helper
    elsewhere in the file) so the inputs, the skip filter and the expected count are
    all auditable from this test alone. Two are simple no_agent jobs — a daily cron
    and a 5-minute interval — and two must be skipped: an LLM job (``no_agent``
    False) and a chained one (``context_from``).
    """
    g = _load("fleet-bus-bridge-generate")
    jobs = [
        {"name": "j-daily", "no_agent": True, "script": "x.py",
         "schedule": {"kind": "cron", "expr": "0 1 * * *"}},
        {"name": "j-every5min", "no_agent": True, "script": "y.py",
         "schedule": {"kind": "every", "every": "5m"}},
        {"name": "j-llm", "no_agent": False, "script": "z.py",
         "schedule": {"kind": "cron", "expr": "0 0 * * *"}},
        {"name": "j-chained", "no_agent": True, "script": "w.py",
         "context_from": "prev", "schedule": {"kind": "cron", "expr": "0 2 * * *"}},
    ]
    simple = [j for j in jobs if g.job_is_simple(j)]
    skipped = [j for j in jobs if not g.job_is_simple(j)]
    assert [j["name"] for j in simple] == ["j-daily", "j-every5min"], (
        f"filter kept the wrong jobs: {[j['name'] for j in simple]}")
    assert [j["name"] for j in skipped] == ["j-llm", "j-chained"], (
        f"filter skipped the wrong jobs: {[j['name'] for j in skipped]}")
    vals = set()
    for job in simple:
        schedule = job["schedule"]
        value = (g.cron_to_oncalendar(schedule["expr"])
                 if schedule["kind"] == "cron" else g.instance_interval(schedule))
        assert value, f"stub job {job['name']} yielded no OnCalendar value"
        vals.add(value)
    assert len(vals) == 2, f"expected daily + interval examples, got {sorted(vals)}"
    for value in sorted(vals):
        result = subprocess.run(["systemd-analyze", "calendar", value],
                                capture_output=True, text=True)
        assert result.returncode == 0 and "Normalized form:" in result.stdout, (
            f"systemd rejects generated OnCalendar '{value}': {result.stderr.strip()}"
        )


# ── Runner: standalone, silent-when-clean, delivers non-empty stdout ─────────
def test_runner_sources_loaded_and_script_resolution(tmp_path, monkeypatch):
    r = _load("fleet-bus-bridge-run")
    # _resolve_script: relative resolves under the deployed scripts dir when the
    # script is deployed there; absolute stays. Hermetic: a tmp scripts dir, not
    # the real ~/.steadfaste-fleet/scripts (absent on a fresh or CI host).
    monkeypatch.setattr(r, "_SCRIPTS_DIR", tmp_path)
    (tmp_path / "agent-daily-bible-reading.py").write_text("")
    assert r._resolve_script("agent-daily-bible-reading.py") == \
        str(tmp_path / "agent-daily-bible-reading.py")
    assert r._resolve_script("not-deployed.py") == "not-deployed.py"
    assert r._resolve_script("/tmp/nope.py") == "/tmp/nope.py"


def test_runner_executes_python_script_and_captures_stdout(tmp_path):
    r = _load("fleet-bus-bridge-run")
    script = tmp_path / "echo.py"
    script.write_text("print('hello from test')\n")
    import os, subprocess as sp
    # HERMETIC: deliver=local + FLEET_DEPLOY_HOME=tmp_path means this run saves
    # the captured stdout to a temp log and can never reach the real messenger
    # (a prior version omitted --deliver, so every pytest run sent a 'cron:test-
    # echo / hello from test' telegram to the home channel — a real side-effect
    # a unit test must never have).
    env = dict(os.environ)
    env["FLEET_DEPLOY_HOME"] = str(tmp_path)
    proc = sp.run(
        ["/usr/bin/env", "python3", str(SCRIPTS / "fleet-bus-bridge-run.py"),
         "--name", "test-echo", "--script", str(script),
         "--deliver", "local", "--enabled", "true"],
        capture_output=True, text=True, timeout=120, env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Traceback" not in (proc.stderr or ""), proc.stderr
    # Prove stdout was captured and routed through the local-delivery path.
    log = tmp_path / "cron-output" / "test-echo.log"
    assert log.exists(), "runner must save captured stdout under cron-output"
    assert log.read_text().strip() == "hello from test"
    # And it must NOT have gone to the messenger (no telegram-notify state file
    # was touched inside this hermetic FLEET_DEPLOY_HOME).
    assert not (tmp_path / "state" / "telegram-notify.json").exists()


def test_runner_local_deliver_saves_not_sends(tmp_path, monkeypatch):
    r = _load("fleet-bus-bridge-run")
    # _deliver('local') must write the output file and NOT touch the messenger.
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(tmp_path))
    saved_env = r._FLEET_ENV
    r._FLEET_ENV = tmp_path
    try:
        r._deliver("internal output", "testjob", "local")
        log = tmp_path / "cron-output" / "testjob.log"
        assert log.read_text().strip() == "internal output"
    finally:
        r._FLEET_ENV = saved_env


def test_runner_default_deliver_is_telegram(tmp_path, monkeypatch):
    # Non-'local' deliver must route to the messenger code path (not the local
    # save). We assert the dispatch decision: _deliver with deliver='' reaches
    # the notify branch (which attempts the real messenger; gated by env token
    # presence in the deployed lib, so we mock the import).
    r = _load("fleet-bus-bridge-run")
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(tmp_path))
    saved_env = r._FLEET_ENV
    r._FLEET_ENV = tmp_path
    calls = []
    def fake_notify(text, subject=""):
        calls.append((text, subject))
    r_notify_holder = {"notify": fake_notify}
    # Monkeypatch the imported notify by injecting a module into sys.modules
    # before _deliver imports lib.telegram_notify.
    import sys, types
    fake_lib = types.ModuleType("lib")
    fake_lib.telegram_notify = types.SimpleNamespace(notify=fake_notify)
    sys.modules["lib"] = fake_lib
    sys.modules["lib.telegram_notify"] = fake_lib.telegram_notify
    try:
        r._deliver("report", "testjob", "origin")
    finally:
        sys.modules.pop("lib", None)
        sys.modules.pop("lib.telegram_notify", None)
    assert calls, "default/telegram deliver must reach notify"
    assert calls[0][0] == "report"
    # And local must NOT be written for a telegram job.
    assert not (tmp_path / "cron-output" / "testjob.log").exists()


def test_runner_hermes_free():
    r = _load("fleet-bus-bridge-run")
    src = Path(r.__file__).read_text()
    # The wrapper must not import the Hermes runtime.
    for bad in ("import hermes", "from hermes", "hermes_bus", "hermes_models"):
        assert bad not in src, f"runner must not reference {bad}"


# ── KillMode=process: a oneshot tick must not kill detached children ─────────
# A bridge unit is Type=oneshot; with KillMode left at its default
# (control-group) systemd tears down the unit cgroup when the tick exits, which
# SIGTERMs any worker the job deliberately detached (the fleet UPDATE_REQUEST
# worker, spawned with start_new_session=True). Measured 2026-10-24: four
# UPDATE_REQUESTs consumed, none updated, all four answered only at the 30-min
# sweep timeout.
def _service_body() -> str:
    """The [Service] section of the unit the generator would write.

    The generator builds its unit template inline in main(); there is no
    `unit_text` helper (the old one was refactored away). Assert against the
    generator's own template so the test tracks the real emitted unit instead
    of a dead API.
    """
    g = _load("fleet-bus-bridge-generate")
    src = Path(g.__file__).read_text()
    # Extract the service_text f-string body: from 'service_text = ' up to the
    # next 'timer_text = ' assignment.
    m = re.search(r"service_text = f\"\"\"(.*?)\"\"\"\n\s*timer_text",
                  src, re.DOTALL)
    assert m, "generator service_text template not found"
    body = m.group(1) if m.group(1) is not None else ""
    # The template carries {_KILLMODE_LINE}, which the generator substitutes
    # from its module constant at write time — expand it so the test asserts
    # on the real emitted value, not a placeholder.
    return body.replace("{_KILLMODE_LINE}", g._KILLMODE_LINE)


def test_generated_service_sets_killmode_process():
    body = _service_body()
    assert "Type=oneshot" in body
    assert "KillMode=process" in body, (
        "a oneshot bridge unit without KillMode=process lets systemd's cgroup "
        "teardown kill the detached worker the job spawned"
    )
    # It must land in the [Service] section, not [Unit].
    before_exec = body.split("ExecStart=")[0]
    assert "KillMode=process" in before_exec, "KillMode must precede ExecStart"
    assert body.index("KillMode=process") > body.index("[Service]")


def test_with_killmode_inserts_after_type_and_is_idempotent():
    g = _load("fleet-bus-bridge-generate")
    # Shape of a real already-deployed unit (esther, 2026-10-24) — no KillMode.
    deployed = (
        "[Unit]\n"
        "Description=Cortex bridge — agent-message-handler (no_agent cron, standalone runner)\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "ExecStart=/usr/bin/env python3 /home/e/steadfaste-fleet/ops/scripts/"
        "fleet-bus-bridge-run.py --name agent-message-handler --script "
        "agent-message-handler.py --deliver local\n"
    )
    assert g.unit_needs_killmode(deployed) is True
    fixed = g.with_killmode(deployed)
    lines = fixed.splitlines()
    assert lines[lines.index("Type=oneshot") + 1] == "KillMode=process"
    assert fixed.count("KillMode=process") == 1
    # The rest of the unit is untouched, byte for byte.
    assert fixed.replace("KillMode=process\n", "") == deployed
    # Idempotent: a repaired unit is returned byte-identical.
    assert g.with_killmode(fixed) == fixed
    assert g.unit_needs_killmode(fixed) is False


def test_with_killmode_respects_an_explicit_operator_override():
    g = _load("fleet-bus-bridge-generate")
    # An operator who deliberately chose another mode must not be overwritten.
    unit = "[Service]\nType=oneshot\nKillMode=control-group\nExecStart=/bin/true\n"
    assert g.unit_needs_killmode(unit) is False
    assert g.with_killmode(unit) == unit


def test_repair_units_fixes_deployed_units_and_is_idempotent(tmp_path, capsys, monkeypatch):
    g = _load("fleet-bus-bridge-generate")
    units = tmp_path / "user"
    units.mkdir()
    old = units / "fleet-bridge-agent-message-handler.service"
    old.write_text("[Service]\nType=oneshot\nExecStart=/bin/true\n")
    good = units / "fleet-bridge-already-fine.service"
    good.write_text("[Service]\nType=oneshot\nKillMode=process\nExecStart=/bin/true\n")
    other = units / "some-other.service"
    other.write_text("[Service]\nType=oneshot\nExecStart=/bin/true\n")
    monkeypatch.setattr(g, "_UNITS", units)

    assert g.repair_units() == 0
    assert "KillMode=process" in old.read_text()
    # A unit that already had it is untouched, and an unrelated unit is never
    # touched (the repair scans only fleet-bridge-*.service).
    assert good.read_text() == "[Service]\nType=oneshot\nKillMode=process\nExecStart=/bin/true\n"
    assert "KillMode" not in other.read_text()
    assert "1 unit(s) given" in capsys.readouterr().out

    # Second run is a no-op.
    capsys.readouterr()
    assert g.repair_units() == 0
    assert "0 unit(s) given" in capsys.readouterr().out


def test_repair_units_reports_unreadable_units_nonzero(tmp_path, capsys, monkeypatch):
    """ADV-0-1: a unit that cannot be read must be reported, not silently skipped."""
    g = _load("fleet-bus-bridge-generate")
    units = tmp_path / "user"
    units.mkdir()
    (units / "fleet-bridge-ok.service").write_text(
        "[Service]\nType=oneshot\nExecStart=/bin/true\n")
    (units / "fleet-bridge-unreadable.service").write_text("x")
    monkeypatch.setattr(g, "_UNITS", units)
    # Make only the second file unreadable at read time.
    target = units / "fleet-bridge-unreadable.service"
    real_read = Path.read_text

    def fake_read(self, *a, **k):
        if self == target:
            raise PermissionError(13, "Permission denied")
        return real_read(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", fake_read)
    rc = g.repair_units()
    err = capsys.readouterr().err
    assert rc == 1, "an unreadable unit must make the repair exit non-zero"
    assert "fleet-bridge-unreadable.service" in err
    assert "repair FAILED" in err