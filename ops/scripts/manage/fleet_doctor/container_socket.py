#!/usr/bin/env python3
"""Doctor checks: container-socket isolation (plan B3) and the docker-caller ratchet.

WHAT THE DEFECT IS. On a rootful Docker daemon, any process that can open
/run/docker.sock can start a privileged container that mounts the host root:
the socket is root-equivalent. Agents run as a user in the `docker` group, and
a restriction set on an agent's systemd unit does not bind a fresh unit the
agent asks its own user manager to start. Evidence and plan:
docs/evidence/container-socket-isolation-2026-12-04.md and
docs/plans/container-socket-isolation.md.

TWO CHECKS.
  "Container socket isolation" runs the deployed probe
  (scripts/security/container_socket_probe.py --json). Probe exit 0 -> PASS.
  Exit 1 (a context reached a socket) -> FAIL. Exit 2 (could not determine)
  -> FAIL too: an unmeasured context is never read as clean. A missing probe, a
  timeout, a crash or unparseable output is also FAIL. This check stays FAIL on
  every host until plan B1 lands (gated on the operator's B4 decision); the
  operator may record a disposition for it, but the check never passes itself.

  "Docker caller ratchet" runs the repo's
  ops/scripts/security/docker_callers.py --check. Exit 0 -> PASS; exit 1 (a NEW
  file shells to docker, or an allowlist entry is stale) -> FAIL; exit 2 (the
  inventory could not be measured) or any failure to run -> FAIL.

Both checks are read-only: they never change a group, a unit or a file.

A leaf module (like env_backup_sprawl.py): no relative package imports, and
the runner is injectable so tests can plant every outcome. It depends only on
the Results `.add` interface.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

DEPLOY_HOME = Path(os.environ.get("FLEET_DEPLOY_HOME") or Path.home() / ".steadfaste-fleet")
REPO = Path(os.environ.get("FLEET_REPO_DIR") or Path.home() / "steadfaste-fleet")
PROBE = DEPLOY_HOME / "scripts" / "security" / "container_socket_probe.py"
RATCHET = REPO / "ops" / "scripts" / "security" / "docker_callers.py"
PROBE_TIMEOUT = 180       # two transient units, each bounded at 60s inside the probe
RATCHET_TIMEOUT = 120

SOCKET_CHECK = "Container socket isolation"
RATCHET_CHECK = "Docker caller ratchet"
PLAN = "docs/plans/container-socket-isolation.md"


def _run(argv, timeout):
    """(returncode, stdout, stderr). A timeout or exec failure is returncode None."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return None, "", f"timed out after {timeout}s"
    except OSError as e:
        return None, "", f"{e.__class__.__name__}: {e}"


def _is_linux():
    return sys.platform.startswith("linux")


def check_container_socket(res, runner=_run, probe=None):
    # The probe measures a Linux threat (root docker.sock reached from an agent
    # unit via systemd-run). Elsewhere (macOS dev hosts) it can never run, so
    # failing closed there is a permanent, unfixable FAIL; report not-applicable.
    if not _is_linux():
        res.add(SOCKET_CHECK, "INFO",
                f"not applicable on {sys.platform}: the probe needs Linux + systemd-run")
        return
    probe = Path(probe) if probe is not None else PROBE
    fix = (f"Agents can reach a root-equivalent Docker socket. See {PLAN}: B1 "
           "(remove the agent user from `docker`) needs the operator's B4 account "
           "decision; B2 adds InaccessiblePaths after Phase A deploys.")
    if not probe.is_file():
        res.add(SOCKET_CHECK, "FAIL",
                f"probe not deployed at {probe}; isolation cannot be determined",
                "Run: fleet-update.sh (the probe is registered in the deploy map)")
        return
    rc, out, err = runner([sys.executable, "-I", str(probe), "--json"], PROBE_TIMEOUT)
    if rc is None:
        res.add(SOCKET_CHECK, "FAIL", f"probe did not complete ({err}); cannot determine", fix)
        return
    try:
        rep = json.loads(out)
        if not isinstance(rep, dict):
            raise ValueError("report is not a JSON object")
        code = rep.get("exit_code")
    except ValueError as e:
        res.add(SOCKET_CHECK, "FAIL",
                f"probe output unparseable (rc {rc}: {e.__class__.__name__}); cannot determine", fix)
        return
    # The process exit code and the report must agree; anything else is unknown.
    if code != rc or code not in (0, 1, 2):
        res.add(SOCKET_CHECK, "FAIL",
                f"probe exit {rc} disagrees with report exit_code {code!r}; cannot determine", fix)
        return
    # The report's own fields must agree with its exit code (the probe's
    # contract): 0 = no violations AND nothing undetermined; 1 = at least one
    # violation; 2 = no violation but something undetermined. Missing or
    # mistyped fields, or a combination outside that contract, are FAIL.
    v_list, u_list = rep.get("violations"), rep.get("indeterminate")
    if not (isinstance(v_list, list) and isinstance(u_list, list)
            and all(isinstance(x, str) for x in v_list + u_list)):
        res.add(SOCKET_CHECK, "FAIL",
                "probe report lacks valid `violations`/`indeterminate` string lists; "
                "cannot determine", fix)
        return
    consistent = {0: not v_list and not u_list,
                  1: bool(v_list),
                  2: not v_list and bool(u_list)}[code]
    if not consistent:
        res.add(SOCKET_CHECK, "FAIL",
                f"probe report inconsistent: exit_code {code} with {len(v_list)} violation(s) "
                f"and {len(u_list)} undetermined; cannot determine", fix)
        return
    if code == 0:
        res.add(SOCKET_CHECK, "PASS", "no agent context can reach a container socket")
        return
    viol = ", ".join(v_list) or "none"
    undet = "; ".join(u_list) or "none"
    if code == 1:
        res.add(SOCKET_CHECK, "FAIL", f"reachable: {viol}; undetermined: {undet}", fix)
    else:
        res.add(SOCKET_CHECK, "FAIL", f"cannot determine (fails closed): {undet}", fix)


def check_docker_caller_ratchet(res, runner=_run, ratchet=None):
    ratchet = Path(ratchet) if ratchet is not None else RATCHET
    if not ratchet.is_file():
        res.add(RATCHET_CHECK, "FAIL",
                f"ratchet tool missing at {ratchet}; new docker callers cannot be detected",
                "Run: git -C ~/steadfaste-fleet pull")
        return
    rc, out, err = runner([sys.executable, "-I", str(ratchet), "--check"], RATCHET_TIMEOUT)
    last = (out.strip().splitlines() or [""])[-1]
    if rc == 0:
        res.add(RATCHET_CHECK, "PASS", last or "no new docker callers")
    elif rc == 1:
        lines = [ln for ln in out.splitlines() if ln.startswith(("NEW ", "STALE "))]
        res.add(RATCHET_CHECK, "FAIL", "; ".join(lines[:5]) or last,
                "Agent code must not shell to docker (use the TCP DB helper). Remove a stale "
                "entry from ops/scripts/security/docker-callers.allow; never add one without "
                f"review. See {PLAN}.")
    else:
        why = err.strip() or last or f"exit {rc}"
        res.add(RATCHET_CHECK, "FAIL", f"inventory could not be measured: {why[-200:]}",
                f"See {PLAN} (A4).")
