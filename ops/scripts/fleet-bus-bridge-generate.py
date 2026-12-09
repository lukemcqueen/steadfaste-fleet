#!/usr/bin/env python3
r"""
fleet-bus-bridge-generate.py — generate systemd user timer units for simple
no_agent cron jobs (component-hermes-separation S2a).

Reads ~/.hermes/cron/jobs.json, and for each SIMPLE no_agent job (a pure
script job with no context_from/continuity chaining and no model pin — i.e. a
job that needs only a scheduler + a messenger, not the Hermes agent loop),
writes a user-scope systemd pair:

    ~/.config/systemd/user/<name>.service
                      ExecStart=.../fleet-bus-bridge-run.py --name <name> --script <script>
    ~/.config/systemd/user/<name>.timer
                      OnCalendar=<converted-from-cron-expr>

The service unit's stdout/stderr are captured by the bridge-run wrapper and
delivered (non-empty) to the messenger; empty = silent. This removes the
load-bearing coupling "gateway process down → no_agent jobs don't run",
proving S2a on one job at a time.

KillMode=process (2026-10-24)
-----------------------------
Every generated service unit sets `KillMode=process`. A bridge unit is
`Type=oneshot`, whose default `KillMode=control-group` makes systemd tear down
the whole unit cgroup when the tick's ExecStart exits — SIGTERMing any child the
job deliberately detached (e.g. the UPDATE_REQUEST worker spawned with
`start_new_session=True` in agent-message-handler.py). KillMode=process is a
design decision: it kills only the tick itself and lets detached children
finish, closing the failure where a control-group teardown kills a detached
worker mid-flight. install-bridge-killmode.sh and the `--repair` mode add it
to every bridge unit.

--repair exists because the template alone cannot fix a migrated host: after
migration the Hermes jobs.json entry is REMOVED, so the generator never emits
that unit again and the on-disk file can only be corrected in place.

LIMITS (deliberate):
- ONLY simple no_agent script jobs. LLM jobs, chained jobs (context_from/
  continuity), and job with model pins stay on the Hermes cronjob scheduler.
- This GENERATES the units (+ writes them to ~/.config/systemd/user/); it does
  NOT auto-enable. The caller runs `systemctl --user daemon-reload` then
  `systemctl --user enable --now <name>.timer` per job, in the planned sequence.
- Unit name prefix:  fleet-bridge-  (KEPT: the live bridge units carry this infra name; unit
  renames are P5-deferred, authorized in
  docs/evidence/p3-step3-rename-audit-2026-11-06.md. File/runner names are
  fleet-*; the unit prefix follows in P5.)  — so `systemctl --user list-timers` groups
  the bridge together and they're unmistakably ours).

Usage:
    python3 fleet-bus-bridge-generate.py                # write all simple units
    python3 fleet-bus-bridge-generate.py --dry-run      # print, don't write
    python3 fleet-bus-bridge-generate.py --only <name>  # one job
    python3 fleet-bus-bridge-generate.py --repair       # add KillMode=process
                                                         # to already-deployed
                                                         # bridge units
    python3 fleet-bus-bridge-generate.py --launchd      # macOS: write
                                      # ~/Library/LaunchAgents/com.fleet-bridge-*.plist
                                      # (same eligibility; launchd schedule)
    python3 fleet-bus-bridge-generate.py --launchd --dry-run  # print, don't write

Launchd mode (macOS, cycle 10482)
----------------------------------
The systemd bridge is Linux-only. On macOS the fleet equivalent hosts the
same simple no_agent jobs on launchd agents:

    ~/Library/LaunchAgents/com.fleet-bridge-<name>.plist
        ProgramArguments = [<fleet python>, fleet-bus-bridge-run.py,
                            --name <name> --script <script> --deliver <deliver>]

Same one-owner rule: a bridged job is REMOVED from Hermes jobs.json and its
plist is the single owner. Ownership marker (filesystem-only, mirrors the
systemd enable symlink): launchd loads every plist present in
~/Library/LaunchAgents/ at login, so a plist present WITHOUT a `Disabled` key
means the bridge owns the job.

A PAUSED job (enabled=false) gets NO plist at all: it keeps its Hermes row
and the doctor's migration-gap logic exempts it ("a paused job with no unit
is simply not running and needs no bridge unit"). A `Disabled` plist would
only create UNDECLARED-plist noise for host-local crons not in the manifest.
The `Disabled` key is still honoured defensively by the installers/doctor as
present-but-not-owned, should a hand-written plist carry it.

`AbandonProcessGroup=true` is the launchd analog of systemd KillMode=process:
launchd's default kills the remaining process group when the job's main
process exits (the UPDATE_REQUEST detached-worker kill, measured 2026-10-24
on systemd); setting it true lets detached children finish.

Schedule translation (man launchd.plist, verified):
  * StartCalendarInterval is "a dictionary of integers or array of
    dictionaries of integers"; missing args are wildcards; multiple dicts
    schedule multiple intervals. Multi-hour / hour-range / hour-step crons
    expand to one dict per firing time.
  * Weekday: "0 and 7 are Sunday" — the SAME convention as cron, so the
    mapping is identity (no remap).
  * Day+Weekday both set: launchd fires when EITHER matches (cron DOW/DOM OR
    semantics); a fixed dom with dow=* maps to {Day: N}.
  * `*/N * * * *` minute steps use StartInterval (seconds) — launchd has no
    */N inside StartCalendarInterval.
  * No catch-up: launchd has no systemd Persistent=true analog; a missed
    firing is missed (accepted — bridge jobs are idempotent collectors).
  * The interpreter embedded in ProgramArguments is an ABSOLUTE path
    (FLEET_PYTHON, else ~/.steadfaste-fleet/venv/bin/python3, else the
    resolved python3) — launchd does not run under a shell, so no
    `env python3` PATH lookup. The runner runs job scripts with
    sys.executable, so this is also the job interpreter (must be the fleet
    interpreter, yaml/mcp-capable, per AGENTS.md).

Cron→OnCalendar translation: cron has 5 fields (min hour dom mon dow); systemd
OnCalendar uses the same meaning but each field is optional-separated. We map
the common subset: */N → *\/N, explicit numbers stay, and interval-style
(every 5m / every 2h) are parsed from the job.schedule display. Unsupported
expressions are SKIPPED with a warning (never block the whole run).
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import sys
from pathlib import Path

_HOME = Path.home()
_JOBS = Path(os.environ.get("CRON_JOBS_FILE", str(_HOME / ".hermes" / "cron" / "jobs.json")))
_UNITS = Path.home() / ".config" / "systemd" / "user"
_LAUNCHD_DIR = Path.home() / "Library" / "LaunchAgents"
_RUNNER = "ops/scripts/fleet-bus-bridge-run.py"  # repo-relative; resolved at install
_PREFIX = "fleet-bridge-"
# A bridge unit is Type=oneshot; the default KillMode (control-group) would kill
# any child the job detached when the tick exits. See the module docstring.
_KILLMODE_LINE = "KillMode=process"


def parse_cron(expr: str):
    """Parse a 5-field cron expression into (min, hour, dom, mon, dow), each a
    str (possibly '*/N' or '*'). Returns None on unsupported shapes — a
    None/non-str expr included (adversarial gate: fuzzers pass None; a bare
    expr.split() would raise AttributeError)."""
    if not isinstance(expr, str):
        return None
    f = expr.split()
    if len(f) != 5:
        return None
    return f


def cron_to_oncalendar(expr: str) -> str | None:
    """Best-effort cron→systemd OnCalendar. Returns None if unsupported."""
    fields = parse_cron(expr)
    if fields is None:
        return None
    minute, hour, dom, mon, dow = fields
    # systemd OnCalendar: each unit is optional; we serialize non-* fields in
    # systemd order (hour:minute day-of-month month day-of-week).
    parts = []
    # MM:DD -> systemd "DOW YYYY-MM-DD HH:MM" differs; simplest robust mapping
    # is to emit the five cron fields in systemd's order. systemd accepts
    # "HH:MM", "day-of-month month day-of-week" etc. Map the common cases:
    #   * * * * * -> every minute: OnCalendar=*-*-* *:*:00
    if minute == "*" and hour == "*" and dom == "*" and mon == "*" and dow == "*":
        return "*-*-* *:*:00"
    #   */N * * * * -> every N minutes (systemd: *:0/N:00)
    m = re.fullmatch(r"\*/(\d+)", minute)
    if m and hour == "*" and dom == "*" and mon == "*" and dow == "*":
        return f"*-*-* *:0/{m.group(1)}:00"
    #   0 */N * * * -> every N hours at minute 0. systemd hour-step is
    #   '*-*-* 00/N:00:00' (the /N goes on the HOUR field) — fires on every
    #   Nth hour (0,6,12,18...). Regression 2026-11-10: was '*:00/N:00'
    #   (minute step) which ran a 6h job every 6 MINUTES.
    m2 = re.fullmatch(r"\*/(\d+)", hour)
    if m2 and minute in ("*", "0") and dom == "*" and mon == "*" and dow == "*":
        return f"*-*-* 00/{m2.group(1)}:00:00"
    #   M * * * * / 0 * * * * -> every hour at minute M (systemd *:MM:00)
    if re.fullmatch(r"\d+", minute) and hour == "*" \
            and dom == "*" and mon == "*" and dow == "*":
        return f"*-*-* *:{int(minute):02d}:00"
    #   M H * * * -> daily at H:M
    if re.fullmatch(r"\d+", minute) and re.fullmatch(r"\d+", hour) \
            and dom == "*" and mon == "*" and dow == "*":
        return f"*-*-* {int(hour):02d}:{int(minute):02d}:00"
    #   M H1,H2 * * * -> daily at each listed hour (systemd comma list)
    if re.fullmatch(r"\d+", minute) and re.fullmatch(r"\d+(?:,\d+)+", hour) \
            and dom == "*" and mon == "*" and dow == "*":
        hours = ",".join(f"{int(h):02d}" for h in hour.split(","))
        return f"*-*-* {hours}:{int(minute):02d}:00"
    #   M H1-H2 * * * -> daily every hour in range H1..H2 at minute M
    if re.fullmatch(r"\d+", minute) and re.fullmatch(r"\d+-\d+", hour) \
            and dom == "*" and mon == "*" and dow == "*":
        lo, _, hi = hour.partition("-")
        return f"*-*-* {int(lo):02d}..{int(hi):02d}:{int(minute):02d}:00"
    #   M H * * D / D D2 / D-D3 -> weekly on (list of) day(s)
    day_names = {"0": "Sun", "1": "Mon", "2": "Tue", "3": "Wed",
                 "4": "Thu", "5": "Fri", "6": "Sat", "7": "Sun"}
    def _map_dow(field: str) -> str | None:
        # field like '1-5' -> 'Mon..Fri'; '11'-stray handled elsewhere.
        elems: list[str] = []
        for tok in field.split(","):
            if re.fullmatch(r"\d+", tok):
                elems.append(day_names.get(tok, tok))
            elif "-" in tok:
                a, _, b = tok.partition("-")
                if a.isdigit() and b.isdigit() and int(b) < int(a):
                    return None
                elems.append(f"{day_names.get(a, a)}..{day_names.get(b, b)}")
            else:
                return None
        return ",".join(elems)
    if re.fullmatch(r"\d+", minute) and dom == "*" and mon == "*" and dow != "*":
        days = _map_dow(dow)
        if days is None:
            return None
        mm = int(minute)
        # hour may be a single, a list (H1,H2), or a range (H1-H2).
        if re.fullmatch(r"\d+", hour):
            htxt = f"{int(hour):02d}"
        elif re.fullmatch(r"\d+(?:,\d+)+", hour):
            htxt = ",".join(f"{int(h):02d}" for h in hour.split(","))
        elif re.fullmatch(r"\d+-\d+", hour):
            lo, _, hi = hour.partition("-")
            htxt = f"{int(lo):02d}..{int(hi):02d}"
        else:
            return None
        return f"{days} *-*-* {htxt}:{mm:02d}:00"
    # Fall back to the "every N" interval display forms handled separately.
    return None


def instance_interval(schedule: dict) -> str | None:
    """Parse a hermes schedule {kind:'every', every:'2h'} or natural display
    'every 2h' form into a systemd OnCalendar interval string if possible."""
    every = (schedule or {}).get("every")
    if not every and (schedule or {}).get("kind") == "every":
        every = str((schedule or {}).get("every"))
    if not every:
        disp = (schedule or {}).get("display") or ""
        m = re.fullmatch(r"every (\d+)([mh])", disp.strip())
        if m:
            every = m.group(1) + m.group(2)
    if not every:
        return None
    m = re.fullmatch(r"(\d+)([mh])", str(every).strip())
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    if unit == "h":
        # every Nh = every N hours -> HOUR step '00/N' (fires hours 0,N,2N...)
        return f"*-*-* 00/{n}:00:00"
    if unit == "m":
        # >=60m that divides into whole hours (e.g. every 360m = 6h) -> hourly
        # step '00/N'. Otherwise systemd supports minute-step '*:0/N:00' (fires
        # every N minutes on the :00 phase) — reliable when N divides 60; refuse
        # non-dividing N (e.g. 70) rather than under-fire.
        if n >= 60 and n % 60 == 0:
            return f"*-*-* 00/{n // 60}:00:00"
        if 60 % n == 0:
            return f"*-*-* *:0/{n}:00"
        return None
    return None


# ── launchd mode (macOS, cycle 10482) ───────────────────────────────────────

def _expand_field(field: str, lo: int, hi: int) -> list[int] | None:
    """Expand a cron field into concrete values: 'N', 'N1,N2', 'N1-N2', '*/S'
    (step over [lo,hi]). Returns None on any unsupported element — never a
    partial list, so a caller can refuse the whole schedule visibly."""
    out: list[int] = []
    for tok in field.split(","):
        m = re.fullmatch(r"\*/(\d+)", tok)
        if m:
            step = int(m.group(1))
            if step < 1:
                return None
            out.extend(range(lo, hi + 1, step))
            continue
        if re.fullmatch(r"\d+", tok):
            out.append(int(tok))
            continue
        m = re.fullmatch(r"(\d+)-(\d+)", tok)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                return None
            out.extend(range(a, b + 1))
            continue
        return None
    if not out:
        return None
    return sorted(set(out))


def cron_to_launchd(expr: str):
    """cron → launchd schedule. Returns ("calendar", [dicts]) for
    StartCalendarInterval, ("interval", seconds) for StartInterval, or None
    for unsupported shapes (never guessed).

    man launchd.plist semantics, verified:
      * StartCalendarInterval is a dict or array of dicts; missing args are
        wildcards; multiple dicts schedule multiple intervals.
      * Weekday "0 and 7 are Sunday" — the SAME convention as cron, so the
        mapping is identity (no remap).
      * Day+Weekday both set: fires when EITHER matches — cron DOW/DOM OR.
      * `*/N * * * *` minute steps use StartInterval (launchd has no */N in
        StartCalendarInterval); N must divide 60, else refuse.
      * `* * * * *` (every minute) uses StartInterval 60."""
    fields = parse_cron(expr)
    if fields is None:
        return None
    minute, hour, dom, mon, dow = fields

    if minute == "*" and hour == "*" and dom == "*" and mon == "*" and dow == "*":
        return ("interval", 60)
    m = re.fullmatch(r"\*/(\d+)", minute)
    if m and hour == "*" and dom == "*" and mon == "*" and dow == "*":
        n = int(m.group(1))
        if 60 % n == 0:
            return ("interval", n * 60)
        return None
    # minute must be a single concrete value from here on
    if not re.fullmatch(r"\d+", minute):
        return None
    minute_v = int(minute)
    if not 0 <= minute_v <= 59:
        return None

    hour_v = None if hour == "*" else _expand_field(hour, 0, 23)
    if hour != "*" and hour_v is None:
        return None
    if hour_v is not None and any(h < 0 or h > 23 for h in hour_v):
        return None

    day_v = None
    if dom != "*":
        d = _expand_field(dom, 1, 31)
        if d is None or len(d) != 1:
            return None  # multi-day dom unsupported → refuse, not guess
        day_v = d[0]
        if not 1 <= day_v <= 31:
            return None

    mon_v = None
    if mon != "*":
        mo = _expand_field(mon, 1, 12)
        if mo is None or len(mo) != 1:
            return None
        mon_v = mo[0]
        if not 1 <= mon_v <= 12:
            return None

    dow_v = None
    if dow != "*":
        w = _expand_field(dow, 0, 7)
        if w is None or any(v < 0 or v > 7 for v in w):
            return None
        dow_v = w

    # cartesian product over hour × weekday → array of dicts (hour-major),
    # matching cron's "fires at every (hour, weekday) pair". Calendar shapes
    # return the plain dict list (directly usable as StartCalendarInterval);
    # only interval shapes carry the ("interval", seconds) tuple.
    hours = hour_v if hour_v is not None else [None]
    weekdays = dow_v if dow_v is not None else [None]
    dicts = []
    for h in hours:
        for w in weekdays:
            d: dict = {"Minute": minute_v}
            if h is not None:
                d["Hour"] = h
            if day_v is not None:
                d["Day"] = day_v
            if mon_v is not None:
                d["Month"] = mon_v
            if w is not None:
                d["Weekday"] = w
            dicts.append(d)
    return dicts


def instance_to_launchd(schedule: dict):
    """Hermes interval schedule → ("interval", seconds) or None (refuse).
    Same eligibility as instance_interval: non-dividing minute steps and
    non-whole-hour >=60m are refused rather than under-fired."""
    every = (schedule or {}).get("every")
    if not every and (schedule or {}).get("kind") == "every":
        every = str((schedule or {}).get("every"))
    if not every:
        disp = (schedule or {}).get("display") or ""
        m = re.fullmatch(r"every (\d+)([mh])", disp.strip())
        if m:
            every = m.group(1) + m.group(2)
    if not every:
        return None
    m = re.fullmatch(r"(\d+)([mh])", str(every).strip())
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    if unit == "h":
        return ("interval", n * 3600)
    if n >= 60 and n % 60 == 0:
        return ("interval", n * 60)
    if 60 % n == 0:
        return ("interval", n * 60)
    return None


def _resolve_fleet_python() -> str:
    """Absolute interpreter for launchd ProgramArguments. launchd does not run
    under a shell, so there is no `env python3` PATH lookup (the systemd unit
    uses one; embedding an absolute path is a deliberate improvement). The
    runner executes job scripts with sys.executable, so this must be the fleet
    interpreter (yaml/mcp-capable, per AGENTS.md FLEET_PYTHON)."""
    env = os.environ.get("FLEET_PYTHON") or ""
    if env and Path(env).is_file():
        return env
    venv = _HOME / ".steadfaste-fleet" / "venv" / "bin" / "python3"
    if venv.is_file():
        return str(venv)
    found = shutil.which("python3")
    if found:
        return found
    return "/usr/bin/python3"


def build_launchd_plist(name: str, script: str, deliver: str,
                        interpreter: str, runner: str,
                        calendar=None, interval=None, disabled: bool = False) -> bytes:
    """Emit com.fleet-bridge-<name>.plist bytes for one job.

    calendar: list of StartCalendarInterval dicts (cron_to_launchd).
    interval: StartInterval seconds (cron_to_launchd / instance_to_launchd).
    Exactly one of calendar/interval must be given.

    `AbandonProcessGroup=true` is the launchd analog of systemd
    KillMode=process: launchd's default kills the remaining process group
    when the job's main process exits (the UPDATE_REQUEST detached-worker
    kill, measured 2026-10-24 on systemd); true lets detached children
    finish."""
    if (calendar is None) == (interval is None):
        raise ValueError("build_launchd_plist: need exactly one of calendar/interval")
    args = [interpreter, runner, "--name", name, "--script", script]
    if deliver:
        args += ["--deliver", deliver]
    log = str(_HOME / ".steadfaste-fleet" / "logs" / f"fleet-bridge-{name}.log")
    payload = {
        "Label": f"com.fleet-bridge-{name}",
        "ProgramArguments": args,
        "RunAtLoad": False,
        "AbandonProcessGroup": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    if calendar is not None:
        payload["StartCalendarInterval"] = calendar
    else:
        payload["StartInterval"] = interval
    if disabled:
        payload["Disabled"] = True
    return plistlib.dumps(payload)


_LAUNCHD_PREFIX = "com.fleet-bridge-"


def repair_launchd_units() -> int:
    """Add AbandonProcessGroup=true to deployed launchd bridge plists missing
    it. Idempotent; counts and names failures; exits non-zero on any failure
    (never a silent partial repair)."""
    if not _LAUNCHD_DIR.is_dir():
        return 0
    repaired, ok, failed = 0, 0, []
    for p in sorted(_LAUNCHD_DIR.glob(f"{_LAUNCHD_PREFIX}*.plist")):
        try:
            pl = plistlib.loads(p.read_bytes())
        except (OSError, plistlib.InvalidFileException) as e:
            failed.append(f"{p.name} (read: {e})")
            continue
        if pl.get("AbandonProcessGroup") is True:
            ok += 1
            continue
        pl["AbandonProcessGroup"] = True
        try:
            p.write_bytes(plistlib.dumps(pl))
        except OSError as e:
            failed.append(f"{p.name} (write: {e})")
            continue
        repaired += 1
    print(f"[bridge] launchd repair: {repaired} plist(s) given "
          f"AbandonProcessGroup=true; {ok} already correct")
    if failed:
        print(f"[bridge] launchd repair FAILED for {len(failed)} plist(s): "
              + "; ".join(failed[:5]) + (" …" if len(failed) > 5 else ""),
              file=sys.stderr)
        return 1
    return 0


def job_is_simple(job: dict) -> bool:
    return (bool(job.get("no_agent"))
            and bool(job.get("script"))
            and not job.get("context_from")
            and not job.get("continuity")
            and not job.get("model"))


def unit_needs_killmode(text: str) -> bool:
    """True when a bridge service unit has no explicit KillMode setting.

    An ABSENT directive means systemd's default (control-group for oneshot),
    which kills detached children — the defect this module guards against. A
    unit that explicitly sets any KillMode is honoured as-is (operator override).
    """
    return not re.search(r"(?m)^\s*KillMode\s*=", text)


def with_killmode(text: str) -> str | None:
    """Return `text` with KillMode=process added when it lacks a KillMode.

    Inserted directly after the `Type=` line so it lands inside the [Service]
    section; if there is no Type= line, before the first ExecStart=. Idempotent:
    a unit that already sets KillMode is returned byte-identical. A unit with
    NEITHER anchor returns None — a visible refusal, never a byte-identical
    no-op that reads as "already correct".
    """
    if not unit_needs_killmode(text):
        return text
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    done = False
    for line in lines:
        out.append(line)
        if not done and re.match(r"\s*Type\s*=", line):
            out.append(_KILLMODE_LINE + "\n")
            done = True
    if done:
        return "".join(out)
    # No Type= line (unexpected for a bridge unit): anchor before ExecStart.
    out2: list[str] = []
    for line in out:
        if re.match(r"\s*ExecStart\s*=", line):
            out2.append(_KILLMODE_LINE + "\n")
            break
        out2.append(line)
    else:
        # Neither anchor present — refuse visibly (None) rather than return a
        # byte-identical no-op that repair_units() would count as "correct".
        return None
    out2.extend(out[len(out2):])
    return "".join(out2)



def repair_units() -> int:
    """Add KillMode=process to already-deployed bridge service units.

    Needed because a migrated job is REMOVED from jobs.json, so the generator
    can never emit its unit again — only an in-place fix reaches it.

    Never silent about a unit it could not read or write: unreadable/unwritable
    units are counted and named, and the run exits non-zero, so a partial repair
    cannot be mistaken for a complete one (this behavior is pinned by a committed test that ships with this cycle).
    """
    units = sorted(_UNITS.glob(f"{_PREFIX}*.service")) if _UNITS.is_dir() else []
    repaired, ok, failed = 0, 0, []
    for p in units:
        try:
            text = p.read_text()
        except OSError as e:
            failed.append(f"{p.name} (read: {e.strerror or e})")
            continue
        new = with_killmode(text)
        if new is None:
            failed.append(f"{p.name} (no Type=/ExecStart= anchor — cannot repair)")
            continue
        if new == text:
            ok += 1
            continue
        try:
            p.write_text(new)
        except OSError as e:
            failed.append(f"{p.name} (write: {e.strerror or e})")
            continue
        repaired += 1
    print(f"[bridge] repair: {repaired} unit(s) given {_KILLMODE_LINE}; "
          f"{ok} already correct; {len(units)} scanned")
    if failed:
        print(f"[bridge] repair FAILED for {len(failed)} unit(s): "
              + "; ".join(failed[:5]) + (" …" if len(failed) > 5 else ""),
              file=sys.stderr)
        return 1
    if repaired:
        print("[bridge] next: systemctl --user daemon-reload")
    return 0


# ── manifest mode (Hermes decoupling, cycle 12124) ──────────────────────────
#
# The fleet's cron SOURCE OF TRUTH is ops/install/cron-manifest.yaml, not the
# Hermes scheduler. `--from-manifest` builds the bridge units for every
# in-scope, bridge-eligible no_agent cron straight from the manifest, so a
# host WITHOUT Hermes still gets its fleet crons, and a migrated host (whose
# Hermes rows are gone) still receives manifest schedule/script changes and
# new crons. Hermes stays an integration: a name with ANY Hermes row (enabled
# or paused) is left to the Hermes adapter — one owner, never two.
#
# Pausing a bridge job — ONE explicit, cross-platform mechanism: list the cron
# name in ~/.steadfaste-fleet/cron-bridge-paused (one per line, `#` comments).
# The file is the ONLY authority, on both platforms: a listed job gets
# `Disabled=true` and is booted out (launchd) or `disable --now` (systemd);
# removing the name un-pauses it on the next run. A hand-set `Disabled=true`,
# a bare `launchctl bootout` or `systemctl --user disable` is NOT a pause and
# is converged back on — a generator-written Disabled cannot be told apart
# from a hand-written one, and "not enabled" cannot be told apart from "never
# activated", so honoring either would make pauses impossible to lift.
#
# One owner: a name with a Hermes row is never GIVEN a bridge unit. If a unit
# for it already exists (two owners — the job runs twice) the run reports
# DOUBLE-OWNER and leaves both in place: which owner to keep is decided by
# fix-cron-bridge-duplicates.py and the doctor's "Cron bridge ownership" check,
# not guessed here.
#
# Exit codes: 0 ok; 1 some unit failed to activate; 3 COULD NOT VERIFY
# (manifest or jobs.json unreadable, no reachable service manager).

_SCHED_EVERY = re.compile(r"every \d+[mh]")


def runner_path() -> Path:
    """The runner ships next to this generator in BOTH layouts (repo
    ops/scripts/ and deployed ~/.steadfaste-fleet/scripts/)."""
    return Path(__file__).resolve().with_name("fleet-bus-bridge-run.py")


def load_cron_manifest_module():
    """cron_manifest.py lives in manage/ beside this file in both layouts."""
    import importlib.util
    path = Path(__file__).resolve().parent / "manage" / "cron_manifest.py"
    spec = importlib.util.spec_from_file_location("_bridge_cron_manifest", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def manifest_schedule(expr) -> dict:
    """Manifest schedule string → the Hermes-shaped dict the converters take."""
    expr = (expr or "").strip() if isinstance(expr, str) else ""
    if _SCHED_EVERY.fullmatch(expr):
        return {"kind": "every", "every": expr.split()[1], "display": expr}
    return {"kind": "cron", "expr": expr}


def hermes_job_names(jobs_file: Path) -> set:
    """Names with a row in the Hermes scheduler. Absent file = no Hermes rows.
    An unreadable file raises: the one-owner rule cannot be verified."""
    if not jobs_file.exists():
        return set()
    data = json.loads(jobs_file.read_text())
    jobs = data if isinstance(data, list) else data.get("jobs", [])
    return {j.get("name") for j in jobs if isinstance(j, dict) and j.get("name")}


def plan_from_manifest(crons, *, in_scope, hermes_names, expand,
                       which=shutil.which) -> tuple[list, list]:
    """Decide which manifest crons the bridge hosts on this host.

    Returns (entries, skipped). entries: dicts with name/script/deliver/
    schedule/downgraded/raw_deliver. skipped: (name, reason). Out-of-scope
    crons are omitted silently — they are not this host's."""
    entries, skipped = [], []
    for c in crons:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        name = c["name"]
        if not in_scope(c):
            continue
        if not job_is_simple(c):
            skipped.append((name, "not bridge-eligible (agent cron, chained or model-pinned)"))
            continue
        req = c.get("requires") or []
        if not isinstance(req, list) or not all(isinstance(r, str) and r for r in req):
            skipped.append((name, f"malformed 'requires' {req!r} (want a list of CLI names)"))
            continue
        missing = [r for r in req if not which(r)]
        if missing:
            skipped.append((name, f"requires {', '.join(missing)} (not installed on this host)"))
            continue
        if name in hermes_names:
            skipped.append((name, "left on Hermes (has a jobs.json row — one owner)"))
            continue
        raw = c.get("deliver") or "origin"
        deliver = expand(raw)
        downgraded = False
        if deliver.endswith(":"):
            deliver, downgraded = "local", True
        entries.append({"name": name, "script": c.get("script"), "deliver": deliver,
                        "raw_deliver": raw, "downgraded": downgraded,
                        "schedule": manifest_schedule(c.get("schedule"))})
    return entries, skipped


def systemd_unit_texts(name: str, runner: Path, script: str, deliver: str,
                       oncal: str) -> tuple[str, str]:
    """(service, timer) text — the one template both modes emit."""
    service_text = f"""[Unit]
Description=Cortex bridge — {name} (no_agent cron, standalone runner)  # kept until P5

[Service]
Type=oneshot
{_KILLMODE_LINE}
ExecStart=/usr/bin/env python3 {runner} --name {name} --script {script} --deliver {deliver or 'origin'}
"""
    timer_text = f"""[Unit]
Description=Cortex bridge timer — {name}

[Timer]
OnCalendar={oncal}
Persistent=true

[Install]
WantedBy=timers.target
"""
    return service_text, timer_text


def write_if_changed(path: Path, data: bytes, dry_run: bool) -> str:
    """'created' | 'updated' | 'unchanged'. Atomic (tmp + os.replace)."""
    try:
        old = path.read_bytes()
    except FileNotFoundError:
        old = None
    if old == data:
        return "unchanged"
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
        tmp.write_bytes(data)
        os.replace(tmp, path)
    return "created" if old is None else "updated"


def _run(cmd: list) -> tuple[int, str]:
    """The ONE seam for service-manager calls (tests replace it)."""
    import subprocess
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, f"{type(e).__name__}: {e}"
    return r.returncode, (r.stdout + r.stderr).strip()


def pause_file() -> Path:
    base = os.environ.get("FLEET_DEPLOY_HOME") or str(Path.home() / ".steadfaste-fleet")
    return Path(base) / "cron-bridge-paused"


def read_paused(path: Path) -> set:
    """Names listed in the pause file. Absent file = nothing paused."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return set()
    out = set()
    for line in text.splitlines():
        name = line.split("#", 1)[0].strip()
        if name:
            out.add(name)
    return out


def _manifest_units_launchd(entries, launchd_dir: Path, dry_run: bool, paused_names=frozenset()):
    interpreter = _resolve_fleet_python()
    runner = str(runner_path())
    results, skipped = [], []
    for e in entries:
        sched = e["schedule"]
        conv = cron_to_launchd(sched.get("expr", "")) if sched["kind"] == "cron" \
            else instance_to_launchd(sched)
        if conv is None:
            skipped.append((e["name"], f"unsupported schedule {sched}"))
            continue
        path = launchd_dir / f"{_LAUNCHD_PREFIX}{e['name']}.plist"
        paused = e["name"] in paused_names
        kw = {"interval": conv[1]} if isinstance(conv, tuple) and conv[0] == "interval" \
            else {"calendar": conv}
        data = build_launchd_plist(name=e["name"], script=e["script"], deliver=e["deliver"],
                                   interpreter=interpreter, runner=runner,
                                   disabled=paused, **kw)
        status = write_if_changed(path, data, dry_run)
        results.append({**e, "status": status, "paused": paused, "path": path,
                        "label": f"{_LAUNCHD_PREFIX}{e['name']}"})
    return results, skipped


def _manifest_units_systemd(entries, units_dir: Path, dry_run: bool, paused_names=frozenset()):
    runner = runner_path()
    results, skipped = [], []
    wants = units_dir / "timers.target.wants"
    for e in entries:
        sched = e["schedule"]
        oncal = cron_to_oncalendar(sched.get("expr", "")) if sched["kind"] == "cron" \
            else instance_interval(sched)
        if not oncal:
            skipped.append((e["name"], f"unsupported schedule {sched}"))
            continue
        unit = _PREFIX + e["name"]
        timer_path = units_dir / f"{unit}.timer"
        existed = timer_path.exists()
        paused = e["name"] in paused_names
        svc, tmr = systemd_unit_texts(e["name"], runner, e["script"], e["deliver"], oncal)
        s1 = write_if_changed(units_dir / f"{unit}.service", svc.encode(), dry_run)
        s2 = write_if_changed(timer_path, tmr.encode(), dry_run)
        status = "created" if not existed else (
            "updated" if "updated" in (s1, s2) or "created" in (s1, s2) else "unchanged")
        results.append({**e, "status": status, "paused": paused, "unit": unit,
                        "enabled": (wants / f"{unit}.timer").exists()})
    return results, skipped


def activate_launchd(results) -> list:
    """Load created/updated plists; load unchanged ones that are not loaded.
    Paused (Disabled=true) plists are never touched. Returns failures."""
    domain = f"gui/{os.getuid()}"
    failures = []
    for r in results:
        target = f"{domain}/{r['label']}"
        if r["paused"]:
            if r["status"] != "unchanged":  # just marked Disabled: unload it
                _run(["launchctl", "bootout", target])
            continue
        if r["status"] == "unchanged":
            rc, _ = _run(["launchctl", "print", target])
            if rc == 0:
                continue
        else:
            _run(["launchctl", "bootout", target])  # not-loaded is fine
        rc, out = _run(["launchctl", "bootstrap", domain, str(r["path"])])
        if rc != 0:
            failures.append((r["name"], f"launchctl bootstrap rc={rc}: {out[-200:]}"))
    return failures


def activate_systemd(results) -> tuple[list, str | None]:
    """daemon-reload once if anything changed; enable+start new timers;
    restart updated ones. Paused (disabled) timers stay paused.
    Returns (failures, fatal) — fatal = no reachable user manager."""
    rc, out = _run(["systemctl", "--user", "show-environment"])
    if rc != 0:
        return [], f"no reachable systemd user manager (systemctl --user rc={rc}: {out[-200:]})"
    failures = []
    if any(r["status"] != "unchanged" for r in results):
        rc, out = _run(["systemctl", "--user", "daemon-reload"])
        if rc != 0:
            return [], f"systemctl --user daemon-reload rc={rc}: {out[-200:]}"
    for r in results:
        timer = f"{r['unit']}.timer"
        if r["paused"]:
            if r["enabled"]:
                cmd = ["systemctl", "--user", "disable", "--now", timer]
                rc, out = _run(cmd)
                if rc != 0:
                    failures.append((r["name"], f"disable --now rc={rc}: {out[-200:]}"))
            continue
        if r["status"] == "created" or not r["enabled"]:
            cmd = ["systemctl", "--user", "enable", "--now", timer]
        elif r["status"] == "updated":
            cmd = ["systemctl", "--user", "restart", timer]
        else:
            rc, _ = _run(["systemctl", "--user", "is-active", "--quiet", timer])
            if rc == 0:
                continue
            cmd = ["systemctl", "--user", "start", timer]
        rc, out = _run(cmd)
        if rc != 0:
            failures.append((r["name"], f"{' '.join(cmd[2:])} rc={rc}: {out[-200:]}"))
    return failures, None


def main_from_manifest(args, *, jobs_file: Path, launchd: bool,
                       units_dir: Path, launchd_dir: Path) -> int:
    try:
        cm = load_cron_manifest_module()
        crons = cm.load_manifest(Path(args.manifest) if args.manifest else None)
    except Exception as e:  # ManifestLoadError, ImportError, yaml missing
        print(f"[bridge] COULD NOT VERIFY: cannot read the cron manifest: {e}", file=sys.stderr)
        return 3
    try:
        hermes_names = hermes_job_names(jobs_file)
    except (OSError, ValueError, AttributeError) as e:
        print(f"[bridge] COULD NOT VERIFY: cannot read {jobs_file} to keep one owner "
              f"per cron: {e}", file=sys.stderr)
        return 3
    if args.only:
        crons = [c for c in crons if isinstance(c, dict) and c.get("name") == args.only]
    entries, skipped = plan_from_manifest(
        crons, in_scope=cm.is_in_scope, hermes_names=hermes_names,
        expand=cm._expand_placeholders)
    paused_names = read_paused(pause_file())
    if launchd:
        results, more = _manifest_units_launchd(entries, launchd_dir, args.dry_run, paused_names)
    else:
        results, more = _manifest_units_systemd(entries, units_dir, args.dry_run, paused_names)
    skipped += more

    for name, why in skipped:
        print(f"[bridge] SKIP {name}: {why}")
    for name in sorted(n for n, _ in skipped if n in hermes_names):
        unit = (launchd_dir / f"{_LAUNCHD_PREFIX}{name}.plist") if launchd \
            else (units_dir / f"{_PREFIX}{name}.timer")
        if unit.exists():
            print(f"[bridge] DOUBLE-OWNER {name}: a bridge unit ({unit.name}) AND a Hermes "
                  f"row both schedule it — it runs twice. Keep one: "
                  f"fix-cron-bridge-duplicates.py (see the doctor's Cron bridge ownership)")
    for r in results:
        if r["downgraded"]:
            print(f"[bridge] DOWNGRADED-DELIVERY {r['name']}: deliver '{r['raw_deliver']}' "
                  f"has no channel on this host — delivering locally "
                  f"(set TELEGRAM_HOME_CHANNEL in ~/steadfaste-fleet/.env)")
        if r["paused"]:
            print(f"[bridge] PAUSED {r['name']}: kept paused ({r['status']})")
        elif r["status"] != "unchanged":
            print(f"[bridge] {r['status'].upper()} {r['name']}")
    counts = {k: sum(1 for r in results if r["status"] == k)
              for k in ("created", "updated", "unchanged")}
    where = launchd_dir if launchd else units_dir
    print(f"[bridge] manifest: {counts['created']} created, {counts['updated']} updated, "
          f"{counts['unchanged']} unchanged, {sum(r['paused'] for r in results)} paused, "
          f"{len(skipped)} skipped in {where}" + (" (dry run)" if args.dry_run else ""))

    if not args.activate or args.dry_run:
        return 0
    if launchd:
        failures, fatal = activate_launchd(results), None
    else:
        failures, fatal = activate_systemd(results)
    if fatal:
        print(f"[bridge] COULD NOT ACTIVATE: {fatal}", file=sys.stderr)
        return 3
    for name, why in failures:
        print(f"[bridge] ACTIVATE-FAILED {name}: {why}", file=sys.stderr)
    return 1 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", default=None)
    ap.add_argument("--launchd", action="store_true",
                    help="macOS: write ~/Library/LaunchAgents/com.fleet-bridge-*.plist "
                         "instead of systemd user timer units")
    ap.add_argument("--repair", action="store_true",
                    help="add KillMode=process to already-deployed bridge units "
                         "(with --launchd: add AbandonProcessGroup=true to plists)")
    ap.add_argument("--from-manifest", action="store_true",
                    help="build units from ops/install/cron-manifest.yaml (in-scope, "
                         "bridge-eligible no_agent crons) instead of Hermes jobs.json")
    ap.add_argument("--manifest", default=None,
                    help="with --from-manifest: manifest path (default: the repo's)")
    ap.add_argument("--activate", action="store_true",
                    help="with --from-manifest: load/enable changed units in launchd/systemd")
    args = ap.parse_args()

    if args.activate and not args.from_manifest:
        ap.error("--activate requires --from-manifest")
    if args.from_manifest:
        if args.repair:
            ap.error("--from-manifest and --repair are separate passes")
        return main_from_manifest(args, jobs_file=_JOBS, launchd=args.launchd,
                                  units_dir=_UNITS, launchd_dir=_LAUNCHD_DIR)

    if args.repair:
        if args.launchd:
            if args.dry_run:
                planned = 0
                if _LAUNCHD_DIR.is_dir():
                    for p in sorted(_LAUNCHD_DIR.glob(f"{_LAUNCHD_PREFIX}*.plist")):
                        try:
                            if plistlib.loads(p.read_bytes()).get("AbandonProcessGroup") is not True:
                                planned += 1
                        except (OSError, plistlib.InvalidFileException) as e:
                            print(f"[bridge] launchd repair: cannot read {p.name}: {e}",
                                  file=sys.stderr)
                print(f"[bridge] launchd repair --dry-run: {planned} plist(s) would be updated")
                return 0
            return repair_launchd_units()
        if args.dry_run:
            planned = 0
            for p in sorted(_UNITS.glob(f"{_PREFIX}*.service")) if _UNITS.is_dir() else []:
                try:
                    if unit_needs_killmode(p.read_text()):
                        planned += 1
                except OSError as e:
                    print(f"[bridge] repair: cannot read {p.name}: {e}", file=sys.stderr)
            print(f"[bridge] repair --dry-run: {planned} unit(s) would be updated")
            return 0
        return repair_units()

    if args.launchd:
        return _main_launchd(args, _JOBS, _LAUNCHD_DIR)

    if not _JOBS.exists():
        if args.dry_run:
            planned = 0
            for p in sorted(_UNITS.glob(f"{_PREFIX}*.service")) if _UNITS.is_dir() else []:
                try:
                    if unit_needs_killmode(p.read_text()):
                        planned += 1
                except OSError as e:
                    print(f"[bridge] repair: cannot read {p.name}: {e}", file=sys.stderr)
            print(f"[bridge] repair --dry-run: {planned} unit(s) would be updated")
            return 0
        return repair_units()

    if not _JOBS.exists():
        print(f"[bridge] no jobs file at {_JOBS}", file=sys.stderr)
        return 1
    data = json.loads(_JOBS.read_text())
    jobs = data if isinstance(data, list) else data.get("jobs", [])

    runner = runner_path()

    written = 0
    skipped = 0
    for job in jobs:
        name = job.get("name")
        if args.only and name != args.only:
            continue
        if not job_is_simple(job):
            skipped += 1
            continue
        schedule = job.get("schedule") or {}
        expr = schedule.get("expr") or (schedule.get("display") or "")
        oncal = cron_to_oncalendar(expr) if schedule.get("kind") == "cron" \
            else instance_interval(schedule)
        if not oncal:
            print(f"[bridge] skip {name}: unsupported schedule '{expr}'", file=sys.stderr)
            skipped += 1
            continue

        unit = _PREFIX + name
        service_path = _UNITS / f"{unit}.service"
        timer_path = _UNITS / f"{unit}.timer"

        service_text, timer_text = systemd_unit_texts(
            name, runner, job.get('script'), job.get('deliver') or 'origin', oncal)
        if args.dry_run:
            print(f"== {unit} ==")
            print(service_path)
            print(service_text)
            print(timer_path)
            print(timer_text)
            written += 1
            continue

        _UNITS.mkdir(parents=True, exist_ok=True)
        service_path.write_text(service_text)
        timer_path.write_text(timer_text)
        written += 1

    print(f"[bridge] generated {written} unit set(s) in {_UNITS}; {skipped} skipped")
    if not args.dry_run and written:
        print("[bridge] next: systemctl --user daemon-reload; then enable per-job timers")
    return 0


def _main_launchd(args, jobs_file: Path, launchd_dir: Path) -> int:
    """launchd mode: write com.fleet-bridge-<name>.plist for every simple
    no_agent job with a translatable schedule. Eligibility mirrors the systemd
    path (job_is_simple); a job paused for a reason (job.enabled == False)
    gets Disabled=true in its plist — present but NOT bridge-owned, so the
    one-owner rule holds and installers/doctor still expect it in Hermes."""
    if not jobs_file.exists():
        print(f"[bridge] no jobs file at {jobs_file}", file=sys.stderr)
        return 1
    data = json.loads(jobs_file.read_text())
    jobs = data if isinstance(data, list) else data.get("jobs", [])

    runner = runner_path()
    interpreter = _resolve_fleet_python()

    written = 0
    skipped = 0
    for job in jobs:
        name = job.get("name")
        if args.only and name != args.only:
            continue
        if not job_is_simple(job):
            skipped += 1
            continue
        # A PAUSED job (enabled=false) is skipped entirely — no plist at all.
        # It keeps its Hermes row (paused) and the doctor's migration-gap
        # logic explicitly exempts it: "a *paused* job with no unit is simply
        # not running and needs no bridge unit." Writing a Disabled=true plist
        # here only creates UNDECLARED-plist noise for host-local crons not in
        # the manifest (measured 2026-11-30 on the launchd migration).
        if not job.get("enabled", True):
            print(f"[bridge] launchd skip {name}: paused (enabled=false) — "
                  f"no plist, stays in Hermes", file=sys.stderr)
            skipped += 1
            continue

        schedule = job.get("schedule") or {}
        expr = schedule.get("expr") or (schedule.get("display") or "")
        if schedule.get("kind") == "cron":
            sched = cron_to_launchd(expr)
        else:
            sched = instance_to_launchd(schedule)
        if sched is None:
            print(f"[bridge] launchd skip {name}: unsupported schedule '{expr}'",
                  file=sys.stderr)
            skipped += 1
            continue

        plist_name = f"{_LAUNCHD_PREFIX}{name}.plist"
        plist_path = launchd_dir / plist_name
        if isinstance(sched, tuple) and sched[0] == "interval":
            data_bytes = build_launchd_plist(
                name=name, script=job.get("script"), deliver=job.get("deliver") or "",
                interpreter=interpreter, runner=str(runner),
                interval=sched[1], disabled=False)
        else:
            data_bytes = build_launchd_plist(
                name=name, script=job.get("script"), deliver=job.get("deliver") or "",
                interpreter=interpreter, runner=str(runner),
                calendar=sched, disabled=False)

        if args.dry_run:
            print(f"== {_LAUNCHD_PREFIX}{name} ==")
            print(plist_path)
            print(data_bytes.decode("utf-8"))
            written += 1
            continue

        launchd_dir.mkdir(parents=True, exist_ok=True)
        plist_path.write_bytes(data_bytes)
        written += 1

    print(f"[bridge] launchd generated {written} plist(s) in {launchd_dir}; {skipped} skipped")
    if not args.dry_run and written:
        print("[bridge] next: launchctl bootstrap gui/$UID per plist (or launchctl load); "
              "then remove the Hermes entries (one owner rule)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
