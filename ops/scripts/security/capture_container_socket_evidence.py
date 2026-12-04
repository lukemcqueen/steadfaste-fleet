#!/usr/bin/env python3
"""Capture a REDACTED evidence record of the container-socket probe.

Runs container_socket_probe.run_probe() on this host and writes a markdown
record with the full JSON report. Redaction is a step of this generator, never
a hand-edit afterwards: the home directory, user name and host name are
replaced with <HOME>, <agent-user> and <host>, and the body is re-checked for
all three BEFORE anything is written.

Usage:  capture_container_socket_evidence.py <output.md> [--cycle-id N]

Provenance: the record names the exact git commit whose probe, generator and
test produced it, with the sha256 of each of those files, and the governance
cycle id when given. The generator REFUSES to run from uncommitted source
(exit 6), so every record points at code anyone can check out and re-run.

Exit codes: 0 written · 2 usage · 3 redaction check failed (not written)
            4 live re-demonstration test not PASSED (not written)
            5 this probe run does not demonstrate claims (3)+(4), e.g. the
              host is already fixed (not written; this dated record
              evidences the vulnerability, so it must not be refreshed
              from a host where it no longer reproduces)
            6 provenance unavailable: not a git checkout, or the probe,
              generator or test has uncommitted changes (not written)
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import importlib.util
import json
import os
import platform
import socket
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_probe():
    spec = importlib.util.spec_from_file_location(
        "container_socket_probe", HERE / "container_socket_probe.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def redactor():
    home = str(Path.home())
    user = os.environ.get("USER") or Path.home().name
    host = socket.gethostname()
    pairs = [(home, "<HOME>"), (host, "<host>")]
    if len(user) >= 3:
        pairs.append((user, "<agent-user>"))
    pairs.sort(key=lambda p: -len(p[0]))   # longest first: HOME before the user name

    def apply(text: str) -> str:
        for real, mark in pairs:
            if real:
                text = text.replace(real, mark)
        return text

    return apply, [p[0] for p in pairs if p[0]]


LIVE_TEST = "tests/test_container_socket_probe.py::test_live_claims_reproduce"

# The code whose behaviour the record evidences (repo-relative).
SOURCES = ("ops/scripts/security/container_socket_probe.py",
           "ops/scripts/security/capture_container_socket_evidence.py",
           "tests/test_container_socket_probe.py")


def _provenance() -> dict:
    """Commit + per-file sha256 of SOURCES, and whether they are committed.

    `commit` is None if git cannot name HEAD. `sources_clean` is True only
    when git positively reports no uncommitted change to any SOURCES file.
    Any failure leaves the record unprovable (the caller refuses)."""
    repo = HERE.parents[2]

    def git(*a):
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True,
                              text=True, timeout=30)
    try:
        head = git("rev-parse", "--verify", "HEAD")
        status = git("status", "--porcelain", "--untracked-files=all", "--", *SOURCES)
        sha = {s: hashlib.sha256((repo / s).read_bytes()).hexdigest() for s in SOURCES}
    except Exception as e:  # recorded, not hidden
        return {"commit": None, "sources_clean": False, "sha256": {},
                "error": e.__class__.__name__}
    commit = head.stdout.strip() if head.returncode == 0 else None
    return {"commit": commit if commit and len(commit) == 40 else None,
            "sources_clean": status.returncode == 0 and status.stdout.strip() == "",
            "sha256": sha}


def claims_demonstrated(rep: dict) -> tuple:
    """The generator ENFORCES the claims it records rather than trusting the
    live test: (3) the restricted unit could not reach any socket, and (4) the
    unrestricted escape unit reached Docker with NoNewPrivs dropped to 0.
    Returns (ok, reasons). Any missing or non-True fact fails."""
    why = []
    if rep.get("restricted_control_effective") is not True:
        why.append(f"restricted_control_effective={rep.get('restricted_control_effective')!r}")
    if "escape:docker" not in (rep.get("violations") or []):
        why.append("escape:docker not among violations")
    if rep.get("escape_drops_no_new_privs") is not True:
        why.append(f"escape_drops_no_new_privs={rep.get('escape_drops_no_new_privs')!r}")
    if rep.get("user_manager_reachable") is not True:
        why.append("user manager not reachable")
    # The record claims a COMPLETE measurement showing a violation: anything the
    # probe could not determine, or any exit code other than 1, voids it.
    if rep.get("indeterminate"):
        why.append(f"indeterminate contexts: {rep.get('indeterminate')!r}")
    if rep.get("exit_code") != 1:
        why.append(f"probe exit_code={rep.get('exit_code')!r}, expected 1")
    return (not why), why


def outcome_from_junit(xml_text: str, test_name: str = LIVE_TEST.split("::")[1]) -> str:
    """Outcome of exactly one test from pytest's structured JUnit XML report.

    Text in the console output, including a failure message that happens to
    contain "PASSED", can never decide the outcome. Rules: no matching
    <testcase> -> ERROR; more than one -> ERROR; a <failure> child -> FAILED;
    an <error> child -> ERROR; a <skipped> child -> SKIPPED; no child -> PASSED.
    Unparseable XML -> ERROR."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return "ERROR"
    cases = [c for c in root.iter("testcase") if c.get("name") == test_name]
    if len(cases) != 1:
        return "ERROR"
    tags = {child.tag for child in cases[0]}
    if "failure" in tags:
        return "FAILED"
    if "error" in tags:
        return "ERROR"
    if "skipped" in tags:
        return "SKIPPED"
    return "PASSED"


def _run_live_test() -> tuple:
    """Run the live re-demonstration test and return (command_string, outcome,
    console_output). The outcome comes from pytest's JUnit XML for exactly this
    test id (outcome_from_junit), never from console text or a pass count."""
    import tempfile
    repo = HERE.parents[2]
    shown = "FLEET_SECURITY_LIVE=1 python -m pytest " + LIVE_TEST + " -v -rA --junitxml=<tmp>"
    with tempfile.TemporaryDirectory() as td:
        junit = Path(td) / "live.xml"
        cmd = [sys.executable, "-m", "pytest", LIVE_TEST, "-v", "-rA",
               "-p", "no:cacheprovider", f"--junitxml={junit}"]
        env = dict(os.environ, FLEET_SECURITY_LIVE="1")
        try:
            p = subprocess.run(cmd, cwd=repo, env=env, capture_output=True,
                               text=True, timeout=300)
        except Exception as e:  # recorded, not hidden
            return shown, "ERROR", repr(e)
        out = (p.stdout + p.stderr).strip()
        try:
            outcome = outcome_from_junit(junit.read_text())
        except OSError:
            outcome = "ERROR"
    return shown, outcome, out


def _systemd_version() -> str:
    try:
        return subprocess.run(["systemd", "--version"], capture_output=True,
                              text=True, timeout=10).stdout.splitlines()[0]
    except Exception as e:  # recorded, not hidden
        return f"unavailable ({e.__class__.__name__})"


def main(argv: list) -> int:
    cycle_id = None
    if len(argv) == 3 and argv[1] == "--cycle-id" and argv[2].isdigit():
        cycle_id = int(argv[2])
    elif len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    out = Path(argv[0])
    prov = _provenance()
    commit = prov.get("commit")
    if not (isinstance(commit, str) and len(commit) == 40) or prov.get("sources_clean") is not True:
        print(f"refusing to write: provenance unavailable (commit="
              f"{prov.get('commit')!r}, sources_clean={prov.get('sources_clean')!r}). "
              f"Commit {', '.join(SOURCES)} first.", file=sys.stderr)
        return 6
    probe = _load_probe()
    rep = probe.run_probe()
    live_cmd, live_outcome, live_out = _run_live_test()
    redact, secrets = redactor()
    now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    unit = os.environ.get("INVOCATION_ID") and "a systemd unit (INVOCATION_ID set)" or "an interactive shell"
    summary = "\n".join([
        f"| Fact | Value |", "|---|---|",
        f"| Agent user listed in `docker` group | {rep['identity']['listed_in_docker_group']} |",
        f"| Docker daemon rootful | {rep['daemon_rootful']} |",
        f"| Direct context NoNewPrivs | {rep['contexts']['direct'].get('no_new_privs')} |",
        f"| Restricted unit (InaccessiblePaths + NoNewPrivileges) control effective | {rep['restricted_control_effective']} |",
        f"| User manager reachable (systemd-run --user works) | {rep['user_manager_reachable']} |",
        f"| Escape unit NoNewPrivs dropped to 0 | {rep['escape_drops_no_new_privs']} |",
        f"| Violations | {', '.join(rep['violations']) or 'none'} |",
        f"| Probe exit code | {rep['exit_code']} |",
        f"| Live re-demonstration test (`test_live_claims_reproduce`) | {live_outcome} |",
    ])
    body = f"""# Evidence: container-socket isolation probe

> **Redacted copy, not verbatim.** Generated by
> `ops/scripts/security/capture_container_socket_evidence.py`, which redacts the
> home directory, user name and host name (`<HOME>`, `<agent-user>`, `<host>`)
> before writing. Re-run the generator to reproduce. Never hand-edit this file.

- Captured: {now}
- Probe: `ops/scripts/security/container_socket_probe.py` (tests:
  `tests/test_container_socket_probe.py`; live re-run with `FLEET_SECURITY_LIVE=1`)
- Run from: {unit}
- Platform: {platform.system()} {platform.release()} · {_systemd_version()}
- Plan this evidences: `docs/plans/container-socket-isolation.md`

## Provenance

- Governance cycle: {cycle_id if cycle_id is not None else "not given"}
- Source commit (the code that produced this record): `{prov["commit"]}`
  (the generator refuses to run from uncommitted source)
- Source files at that commit (sha256); re-verify with
  `git show {prov["commit"]}:<path> | sha256sum`:

| File | sha256 |
|---|---|
{chr(10).join(f"| `{s}` | `{h}` |" for s, h in prov["sha256"].items())}

The commit that adds this record to the repository is its publication point:
`git log --format='%H %cI' -- <this file>`.

## Summary

{summary}

What this record does and does not show:
- It shows the Docker socket reachability and the NoNewPrivs value of three
  contexts on this host at the capture time. It does NOT test any other
  unit-level restriction beyond InaccessiblePaths and NoNewPrivileges.
- Socket owner/group differ between contexts because the direct context runs
  in a user namespace (PrivateTmp) where unmapped root shows as 65534/nogroup.
  The escape context shows the real host ownership.
- No container was created. The probe performs connect(), `GET /_ping` and
  `GET /info` only. This is pinned against a mock daemon that records every
  request (`test_docker_exchange_is_ping_then_info_and_read_only`, and
  `test_read_only_assertion_is_not_blind` proves that check fires).
- Reachability is decided by connect(). A non-200 or malformed daemon reply
  is still `reachable` (fail closed).

## Live re-demonstration test (run by this generator)

Command (from the repo root): `{live_cmd}`.
Outcome for exactly this test id: **{live_outcome}**. It is read from pytest's
structured JUnit XML report for this test id (`outcome_from_junit`), not from
console text or a pass count. The generator refuses to write this record unless
the outcome is PASSED AND its own probe run (the JSON below) shows the restricted
unit blocked, plus `escape:docker` with NoNewPrivs dropped (`claims_demonstrated`). It runs a second, independent
probe pass and asserts the restriction holds AND the escape reproduces. It skips,
and says so, if the preconditions are absent.

```text
{live_out}
```

## Full probe report (JSON)

```json
{json.dumps(rep, indent=2)}
```
"""
    body = redact(body)
    leaks = [s for s in secrets if s in body]
    if leaks:
        print(f"refusing to write: {len(leaks)} unredacted value(s) remain", file=sys.stderr)
        return 3
    claims_ok, claims_why = claims_demonstrated(rep)
    if not claims_ok:
        print(f"refusing to write: this probe run does not demonstrate the claims "
              f"this record evidences: {claims_why}", file=sys.stderr)
        return 5
    if live_outcome != "PASSED":
        # Never produce a success-looking record when the live re-demonstration
        # did not pass. The existing record (if any) is left untouched.
        print(f"refusing to write: live re-demonstration test outcome is "
              f"{live_outcome}, not PASSED\n{redact(live_out)}", file=sys.stderr)
        return 4
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(body)
    print(f"wrote {out} (probe exit {rep['exit_code']})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
