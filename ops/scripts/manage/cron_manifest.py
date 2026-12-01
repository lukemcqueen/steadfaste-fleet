#!/usr/bin/env python3
"""cron_manifest.py — Canonical cron manifest reader + drift engine.

Single source of truth for fleet crons: `ops/install/cron-manifest.yaml`.
The installers (install-crons.sh / install-orch-crons.sh / install-dream-crons.sh)
read this module to create/update crons; the doctor uses it to verify live
jobs.json against the manifest across ALL fields (not just name existence).

Scope model:
    universal     — every agent installs and verifies
    orchestrator  — only moses/esther (host-derived, NEVER env)
    opt-in        — only when opt_in_marker file exists (e.g. dream layer)

Per-host values in the manifest use placeholders:
    {{HOME}}          → $HOME (workdir)
    {{HOME_CHANNEL}}  → telegram home channel id (deliver)

Schedule = BASE schedule. The minute is rewritten per-host at install time
(cksum(hostname:cron-name) % 60, Luke directive 2026-08-07) so fleet hosts
don't all fire the same LLM cron at :00. no_agent crons keep exact minutes.

Exit codes (CLI):
    0 = clean (no drift / check passed)
    1 = drift found (--check)
    2 = error
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

# ── Paths ──────────────────────────────────────────────────────────────
FLEET_REPO = Path(os.environ.get("FLEET_REPO", os.path.expanduser("~/steadfaste-fleet")))
MANIFEST_PATH = FLEET_REPO / "ops" / "install" / "cron-manifest.yaml"
JOBS_FILE = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))) / "cron" / "jobs.json"

# Scopes
SCOPE_UNIVERSAL = "universal"
SCOPE_ORCHESTRATOR = "orchestrator"
SCOPE_OPT_IN = "opt-in"


# ── Host identity (orchestrator = hostname + home dir, never env) ─────
# The canonical rule lives once in fleet_lib.identity; this is one of its call
# sites. _hostname() MUST keep returning `hostname -s` — the per-host stagger
# hash (cksum(hostname:cron-name) % 60) depends on that short-name form.
# cron_manifest runs standalone (deployed to scripts/manage/, or from the repo's
# ops/scripts/manage/), so resolve the fleet_lib parent explicitly.
_scripts_dir = Path(__file__).resolve().parent.parent
if str(_scripts_dir) not in sys.path:
    sys.path.insert(0, str(_scripts_dir))
from fleet_lib import identity as _identity


def _hostname() -> str:
    return _identity._short_hostname()


def _is_orchestrator() -> bool:
    """Orchestrator status is host-derived: hostname moses|esther AND matching home dir."""
    return _identity.is_orchestrator()


def _stagger_minute(name: str) -> str:
    """Deterministic per-host minute: cksum(hostname:cron-name) % 60."""
    host = _hostname()
    try:
        r = subprocess.run(["cksum"], input=f"{host}:{name}".encode(), capture_output=True, timeout=5)
        digest = r.stdout.split()[0]
        return str(int(digest) % 60)
    except Exception:
        return "0"


def _expand_placeholders(value: str) -> str:
    """Expand {{HOME}} / {{HOME_CHANNEL}} to live per-host values."""
    if not value:
        return value
    value = value.replace("{{HOME}}", os.path.expanduser("~"))
    home_channel = os.environ.get("TELEGRAM_HOME_CHANNEL", "")
    if not home_channel:
        # The doctor / cron contexts don't always inherit ~/.hermes/.env —
        # source it like the installers do (best-effort, never fatal).
        for env_candidate in (Path(os.path.expanduser("~/.hermes/.env")),
                              Path(os.path.expanduser("~/steadfaste-fleet/.env"))):
            try:
                if not env_candidate.exists():
                    continue
                for raw in env_candidate.read_text().splitlines():
                    line = raw.strip()
                    if line.startswith("TELEGRAM_HOME_CHANNEL="):
                        home_channel = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
                if home_channel:
                    break
            except Exception:
                continue
    value = value.replace("{{HOME_CHANNEL}}", home_channel)
    return value


# ── Manifest loading ───────────────────────────────────────────────────
class ManifestLoadError(RuntimeError):
    """The manifest could not be READ or PARSED.

    Deliberately distinct from "the manifest declares nothing": an interpreter
    without PyYAML, or a malformed document, must never look like a manifest
    with zero crons. That was the silent no-op class (issue #291) where
    ``--repair`` printed ``0 declared, 0 drifted``, exited 0, repaired nothing
    and every line of output read like a healthy no-op.
    """


def load_manifest(path: Optional[Path] = None) -> list[dict]:
    """Load cron definitions from the manifest.

    Returns [] ONLY when the file genuinely does not exist — an honest absence.
    A missing parser dependency or an unparsable/malformed document raises
    ManifestLoadError: those are failures to READ, not a manifest with no crons.
    """
    p = path or MANIFEST_PATH
    if not p.exists():
        return []
    try:
        import yaml
    except Exception as e:
        raise ManifestLoadError(
            f"cannot read manifest {p}: PyYAML is unavailable in this interpreter "
            f"({type(e).__name__}: {e}). Run under an interpreter that has it, e.g. "
            f"<deploy-home>/venv/bin/python — an empty read here would silently "
            f"no-op every repair."
        ) from e
    try:
        doc = yaml.safe_load(p.read_text())
    except Exception as e:
        raise ManifestLoadError(f"cannot parse manifest {p}: {type(e).__name__}: {e}") from e
    if not isinstance(doc, dict) or not isinstance(doc.get("crons"), list):
        raise ManifestLoadError(
            f"manifest {p} has no 'crons' list — refusing to read it as an empty "
            f"manifest (that would make --repair look like a clean no-op)")
    return doc["crons"]


def is_in_scope(cron: dict, is_orch: Optional[bool] = None) -> bool:
    """True when this cron applies to the current host."""
    scope = cron.get("scope", SCOPE_UNIVERSAL)
    if scope == SCOPE_UNIVERSAL:
        return True
    if scope == SCOPE_ORCHESTRATOR:
        return _is_orchestrator() if is_orch is None else is_orch
    if scope == SCOPE_OPT_IN:
        marker = cron.get("opt_in_marker", "")
        if not marker:
            return False
        marker_path = Path(os.path.expanduser("~/.steadfaste-fleet")) / marker
        return marker_path.exists()
    return False


def expected_schedule(cron: dict) -> str:
    """Base schedule with the per-host stagger minute applied for LLM crons."""
    sched = cron.get("schedule", "")
    if cron.get("no_agent"):
        return sched
    # only stagger standard 5-field cron expressions (not 'every 10m' / ISO)
    if re.match(r"^[0-9*/,]+(\s+[^ ]+){4}$", sched):
        parts = sched.split()
        parts[0] = _stagger_minute(cron.get("name", ""))
        return " ".join(parts)
    return sched


def desired_state(cron: dict) -> dict:
    """The live jobs.json fields this cron SHOULD have on this host."""
    return {
        "schedule": expected_schedule(cron),
        "script": cron.get("script", "") or "",
        "prompt": cron.get("prompt", "") or "",
        "skill": cron.get("skill", "") or "",
        "deliver": _expand_placeholders(cron.get("deliver", "origin")),
        "workdir": _expand_placeholders(cron.get("workdir", "")),
        "no_agent": bool(cron.get("no_agent", False)),
        "model": cron.get("model", "") or "",
        "provider": cron.get("provider", "") or "",
    }


def load_live_jobs() -> dict[str, dict]:
    """Load live jobs.json keyed by name."""
    if not JOBS_FILE.exists():
        return {}
    try:
        data = json.loads(JOBS_FILE.read_text())
    except Exception:
        return {}
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    return {j.get("name"): j for j in jobs if isinstance(j, dict) and j.get("name")}


def live_schedule_expr(live: dict) -> str:
    """Normalize live schedule to its display form ('*/10 * * * *' or 'every 10m')."""
    sched = live.get("schedule")
    if isinstance(sched, dict):
        if sched.get("kind") == "interval":
            return sched.get("display", "")
        return sched.get("expr", "") or sched.get("display", "")
    return str(sched or "")


def diff_cron(live: dict, desired: dict) -> list[str]:
    """Return list of field-drift descriptions between live and desired."""
    drift = []
    live_expr = live_schedule_expr(live)
    if live_expr != desired["schedule"]:
        drift.append(f"schedule {live_expr!r} → {desired['schedule']!r}")
    for field in ("script", "prompt", "skill", "deliver", "workdir", "model", "provider"):
        lv = live.get(field) or ""
        dv = desired[field]
        if lv != dv:
            if field == "prompt":
                drift.append(f"prompt differs ({len(lv)} → {len(dv)} chars)")
            else:
                drift.append(f"{field} {lv!r} → {dv!r}")
    # no_agent
    if bool(live.get("no_agent")) != desired["no_agent"]:
        drift.append(f"no_agent {bool(live.get('no_agent'))} → {desired['no_agent']}")
    return drift


def _bridge_owned() -> set:
    """Cron names owned by the standalone fleet cron bridge, not by Hermes.

    The S2a migration hosts eligible simple no_agent jobs on user-scope systemd
    timers (Linux) or launchd agents (macOS, cycle 10482) and REMOVES the
    Hermes entry so exactly one scheduler owns each job. Those jobs are
    therefore legitimately absent from live jobs.json and must not be reported
    as manifest-missing.

    Marker (filesystem only, works from a cron/doctor context with no DBus
    or launchctl session):
      * Linux: systemd's own enable symlink in timers.target.wants/. A
        DISABLED unit — a job paused for a reason — is absent from wants/, so
        that job is still expected live.
      * macOS: a plist present in ~/Library/LaunchAgents/ WITHOUT a Disabled
        key (launchd loads every plist there at login). A Disabled plist is
        paused-for-a-reason and still expected live.
    """
    if sys.platform == "darwin":
        return _bridge_owned_launchd(Path.home() / "Library" / "LaunchAgents")

    wants = Path.home() / ".config" / "systemd" / "user" / "timers.target.wants"
    if not wants.is_dir():
        return set()
    prefix, suffix = "fleet-bridge-", ".timer"
    out: set[str] = set()
    try:
        for p in wants.glob("fleet-bridge-*.timer"):
            n = p.name
            if n.startswith(prefix) and n.endswith(suffix):
                out.add(n[len(prefix):-len(suffix)])
    except OSError:
        return set()
    return out


def _bridge_owned_launchd(agents_dir: Path) -> set:
    """Darwin branch of `_bridge_owned`: names whose plist in `agents_dir`
    (`~/Library/LaunchAgents`) is present WITHOUT a Disabled key.

    launchd loads every plist in that directory at login, so presence means
    the bridge owns the job; `Disabled=true` (a job paused for a reason) means
    present-but-not-owned — still expected in Hermes. Filesystem-only, parsed
    with stdlib plistlib, so it works from a cron/doctor context with no
    launchctl session. Unreadable plists are not counted (cannot prove
    ownership — a corrupt plist is a doctor finding, not a bridge owner)."""
    if not agents_dir.is_dir():
        return set()
    import plistlib
    prefix, suffix = "com.fleet-bridge-", ".plist"
    out: set[str] = set()
    try:
        for p in agents_dir.glob(f"{prefix}*.plist"):
            n = p.name
            if not (n.startswith(prefix) and n.endswith(suffix)):
                continue
            name = n[len(prefix):-len(suffix)]
            try:
                pl = plistlib.loads(p.read_bytes())
            except (OSError, plistlib.InvalidFileException):
                continue
            if pl.get("Disabled") is not True:
                out.add(name)
    except OSError:
        return set()
    return out


def check_drift(verbose: bool = False) -> tuple[list[dict], list[dict], list[str]]:
    """Compare manifest vs live. Returns (drifted, missing, errors)."""
    crons = load_manifest()
    live = load_live_jobs()
    drifted: list[dict] = []
    missing: list[dict] = []
    errors: list[str] = []
    bridged = _bridge_owned()

    manifest_names = set()
    for cron in crons:
        name = cron.get("name", "")
        if not name:
            continue
        if not is_in_scope(cron):
            continue
        manifest_names.add(name)
        if name in bridged:
            # Owned by the fleet cron bridge (systemd timer) and removed from
            # Hermes by design — not expected in live jobs.json.
            continue
        if name not in live:
            missing.append(cron)
            continue
        desired = desired_state(cron)
        diffs = diff_cron(live[name], desired)
        if diffs:
            drifted.append({"name": name, "diffs": diffs, "desired": desired})

    # orphans: live crons with a managed prefix that the manifest doesn't declare
    expected_prefixes = ("agent-", "orch-")
    orphan_names = [
        n for n, j in live.items()
        if any(n.startswith(p) for p in expected_prefixes) and n not in manifest_names
    ]
    return drifted, missing, orphan_names


def installer_coverage() -> list[str]:
    """Crons install-crons.sh declares (create_cron) but cron-manifest.yaml lacks.

    The manifest is the single source of truth; a cron created only by the
    installer (no manifest entry) is invisible to --check/missing and would
    silently survive the cron-reconcile fast gate. Guard: surface any such
    cron so a future installer-only declaration is seen, not silently missed.
    No create_cron name is installer-only today (verified 2026-11-16).
    """
    import re
    installer = (FLEET_REPO or Path.home() / "steadfaste-fleet") / \
        "ops/scripts/install-crons.sh"
    if not installer.exists():
        return []
    names = {m.group(1) for m in
             re.finditer(r'^\s*create_cron "([a-z0-9-]+)"', installer.read_text(), re.M)}
    if not names:
        return []
    manifest_names = {c.get("name", "") for c in load_manifest()}
    return sorted(names - manifest_names)


# ── Repair engine ─────────────────────────────────────────────────────
def _hermes_cmd() -> str:
    """Locate the hermes CLI."""
    import shutil
    return shutil.which("hermes") or "hermes"


def repair_cron(cron: dict, dry_run: bool = False) -> tuple[str, str]:
    """Create or update a live cron to match the manifest. Returns (action, detail)."""
    name = cron.get("name", "")
    # A bridge-owned cron is absent from Hermes BY DESIGN — its systemd timer is
    # the owner and it is not expected in jobs.json. check_drift() already
    # refuses to report such a name as missing; this guard is what makes the
    # REPAIRER agree with the checker. Without it a blanket --repair created
    # every one of them (48 on esther, all bridge-owned, 2026-11-16).
    if name and name in _bridge_owned():
        return ("skipped-bridge",
                f"{name}: owned by the fleet cron bridge (systemd timer) — not in "
                f"Hermes by design; nothing to repair")
    live = load_live_jobs()
    desired = desired_state(cron)
    hermes = _hermes_cmd()

    # Base CLI args shared by create and edit
    def _field_args() -> list[str]:
        args = []
        if desired["script"]:
            args += ["--script", desired["script"]]
        if desired["prompt"]:
            args += ["--prompt", desired["prompt"]]
        if desired["skill"]:
            args += ["--skill", desired["skill"]]
        if desired["deliver"]:
            args += ["--deliver", desired["deliver"]]
        if desired["workdir"]:
            args += ["--workdir", desired["workdir"]]
        if desired["no_agent"]:
            args += ["--no-agent"]
        else:
            args += ["--agent"]
        return args

    if name in live:
        # Edit existing — only pass fields that changed
        job_id = live[name].get("id", "")
        if not job_id:
            return ("error", f"{name}: no job_id in live state")
        diffs = diff_cron(live[name], desired)
        if not diffs:
            return ("skip", f"{name}: no drift")
        # Only pass fields that actually changed; hermes edit is per-field idempotent
        edit_args = [hermes, "cron", "edit", job_id, "--schedule", desired["schedule"]]
        for field, flag in (("script", "--script"), ("prompt", "--prompt"), ("skill", "--skill"),
                            ("deliver", "--deliver"), ("workdir", "--workdir")):
            if (live[name].get(field) or "") != desired[field]:
                # Pass the field even when desired is empty — hermes edit treats
                # an empty string as "clear the field" (e.g. stale prompt on a
                # no_agent script cron). Previously the `and desired[field]`
                # guard skipped empty targets, so repair logged "UPDATED" but
                # never cleared the drift.
                edit_args += [flag, desired[field]]
        if bool(live[name].get("no_agent")) != desired["no_agent"]:
            edit_args += ["--no-agent"] if desired["no_agent"] else ["--agent"]
        if dry_run:
            return ("would-edit", f"{name}: {', '.join(diffs)}")
        try:
            r = subprocess.run(edit_args, capture_output=True, text=True, timeout=60)
        except Exception as e:
            return ("error", f"{name}: {e}")
        if r.returncode != 0:
            return ("error", f"{name}: {r.stderr.strip()[:120]}")
        _pin_model(name, desired["model"], desired["provider"])
        return ("updated", f"{name}: {', '.join(diffs)}")
    else:
        # Create. hermes CLI v0.23.2: `cron create` takes the schedule as the
        # POSITIONAL argument (the --schedule flag was removed from create;
        # `cron edit` keeps --schedule). Schedules like "0 9 * * *" reach
        # subprocess as ONE argv element, so no shell globbing. (gisu 2026-12-01)
        create_args = [hermes, "cron", "create", "--name", name]
        create_args += _field_args()
        create_args += [desired["schedule"]]
        if dry_run:
            return ("would-create", name)
        try:
            r = subprocess.run(create_args, capture_output=True, text=True, timeout=60)
        except Exception as e:
            return ("error", f"{name}: {e}")
        if r.returncode != 0:
            return ("error", f"{name}: {r.stderr.strip()[:120]}")
        _pin_model(name, desired["model"], desired["provider"])
        return ("created", name)


def _pin_model(name: str, model: str, provider: str) -> None:
    """Set model/provider on a live cron via jobs.json patch (CLI has no --model).

    Writes BOTH set and EMPTY values (2026-09-09): empty = explicit unpin
    (defer to the LLM_CRON_* env chain). The old `if not model and not
    provider: return` made unpins a silent no-op while --repair still
    reported 'updated' — manifest re-pin drift could never be cleared.
    """
    if not JOBS_FILE.exists():
        return
    try:
        data = json.loads(JOBS_FILE.read_text())
        jobs = data.get("jobs", []) if isinstance(data, dict) else data
        for job in jobs:
            if isinstance(job, dict) and job.get("name") == name:
                job["model"] = model
                job["provider"] = provider
                break
        else:
            return
        if isinstance(data, dict):
            data["jobs"] = jobs
            JOBS_FILE.write_text(json.dumps(data, indent=2, default=str))
        else:
            JOBS_FILE.write_text(json.dumps(jobs, indent=2, default=str))
    except Exception:
        pass


def repair_all(scope_filter: Optional[str] = None, dry_run: bool = False) -> list[dict]:
    """Repair all in-scope crons. Returns list of {name, action, detail}."""
    results = []
    for cron in load_manifest():
        if not is_in_scope(cron):
            continue
        if scope_filter and cron.get("scope") != scope_filter:
            continue
        action, detail = repair_cron(cron, dry_run=dry_run)
        results.append({"name": cron.get("name"), "action": action, "detail": detail})
    return results


# ── CLI ────────────────────────────────────────────────────────────────
def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Canonical cron manifest reader/drift checker")
    ap.add_argument("--check", action="store_true", help="exit 1 if any drift/missing")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--list-in-scope", action="store_true", help="list crons in scope for this host")
    ap.add_argument("--repair", action="store_true",
                    help="edit drifted crons; create missing ones. Bridge-owned crons "
                         "(systemd timers, absent from Hermes by design) are SKIPPED, "
                         "never created — the same set --check refuses to report.")
    ap.add_argument("--dry-run", action="store_true", help="with --repair: show what would change")
    ap.add_argument("--scope", choices=[SCOPE_UNIVERSAL, SCOPE_ORCHESTRATOR, SCOPE_OPT_IN],
                    help="with --repair: only repair this scope")
    args = ap.parse_args()

    if args.list_in_scope:
        for cron in load_manifest():
            if is_in_scope(cron):
                print(cron.get("name", ""))
        return 0

    if args.repair:
        results = repair_all(scope_filter=args.scope, dry_run=args.dry_run)
        if args.json:
            print(json.dumps(results, indent=2))
        else:
            for r in results:
                if r["action"] in ("updated", "created", "would-edit", "would-create",
                                   "skipped-bridge"):
                    print(f"{r['action'].upper()} {r['detail']}")
                elif r["action"] == "error":
                    print(f"ERROR {r['detail']}")
        return 1 if any(r["action"] == "error" for r in results) else 0

    drifted, missing, orphans = check_drift()
    installer_only = installer_coverage()
    problems = drifted + missing

    if args.json:
        print(json.dumps({
            "drifted": [{**d, "diffs": d["diffs"]} for d in drifted],
            "missing": [m["name"] for m in missing],
            "orphans": orphans,
            "installerNotInManifest": installer_only,
        }, indent=2))
    else:
        for d in drifted:
            print(f"DRIFT {d['name']}:")
            for diff in d["diffs"]:
                print(f"  - {diff}")
        for m in missing:
            print(f"MISSING {m['name']}")
        for o in orphans:
            print(f"ORPHAN {o}")
        for i in installer_only:
            print(f"INSTALLER_NOT_IN_MANIFEST {i}")
        if not problems and not orphans and not installer_only:
            print("OK: all in-scope crons match manifest")

    return 1 if (problems or orphans or installer_only) and args.check else 0


if __name__ == "__main__":
    sys.exit(main())
