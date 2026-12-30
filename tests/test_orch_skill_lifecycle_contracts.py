#!/usr/bin/env python3
"""Contract test for the two invariants verify-orch-skill-lifecycle.sh relies on.

The push-time adversarial review flagged (ADV-13796-1, ADV-13796-2) that the
checker asserts two things about OTHER components without a committed test:

  1. the doctor emits >=100 non-empty lines AND at least one per-check verdict
     line, so a crashed/truncated run can be told from a real one;
  2. reconcile-stranded-skills.py prints `stranded: <int>` on its verdict line,
     so the checker can judge the COUNT rather than the verdict word.

Both are asserted against this repo's real components, not a stand-in. They run on an
empty home and on fixture skill trees, so the host's own state cannot decide the result.

Exit code: 0 = both contracts hold; non-zero names which one broke.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MANAGE = REPO / "ops" / "scripts" / "manage"
CHECKER = MANAGE / "verify-orch-skill-lifecycle.sh"

# The checker's own constants, restated here as the CONTRACT: if either side moves,
# this test fails and names it, instead of the checker silently degrading to
# "COULD NOT VERIFY" on every run.
MIN_DOCTOR_LINES = 100
VERDICT_LINE = re.compile(r"^[ \t]*[\u2705\u274c\u26a0\ufe0f\u2796]")
STRANDED_LINE = re.compile(r"stranded: ([0-9]+)")
# A real run is far above the checker's bar (about 1,000 lines on an empty home). The
# claim is "well above the bar", not a pinned count that would rot.
REAL_RUN_FLOOR = 200


def fail(msg: str) -> None:
    print(f"FAIL: {msg}")
    sys.exit(1)


def stranded_count(n: int) -> str:
    """The count the reconciler prints for trees with n stranded files."""
    sys.path.insert(0, str(REPO / "tests"))
    from test_reconcile_stranded_skills import make_trees, run
    r = run(*make_trees(stranded_new=[f"devops/s{i}/SKILL.md" for i in range(n)]))
    m = STRANDED_LINE.search(r.stdout)
    if not m:
        fail("reconcile-stranded-skills.py printed no 'stranded: <int>' — the "
             "checker's parser cannot judge the count and would report COULD "
             f"NOT VERIFY on every run (rc={r.returncode}): {(r.stdout + r.stderr)[-400:]}")
    print(f"reconciler: rc={r.returncode} stranded={m.group(1)} for {n} stranded file(s)")
    return m.group(1)


def main() -> int:
    doctor = MANAGE / "fleet-doctor.py"
    for p in (doctor, MANAGE / "reconcile-stranded-skills.py", CHECKER):
        if not p.is_file():
            fail(f"missing component {p} — the checker's dependency is gone")

    checker = CHECKER.read_text()
    for wanted in (f"MIN_DOCTOR_LINES={MIN_DOCTOR_LINES}\n", "grep -oE 'stranded: [0-9]+'"):
        if wanted not in checker:
            fail(f"{CHECKER.name} no longer contains {wanted!r}: update this contract with it")

    # ---- contract 1: doctor run-evidence --------------------------------
    env = {k: v for k, v in os.environ.items() if k not in ("FLEET_DEPLOY_HOME", "HERMES_HOME")}
    env["HOME"] = tempfile.mkdtemp(prefix="doctor-home-")
    proc = subprocess.run(
        [sys.executable, str(doctor), "--quiet"],
        cwd=str(REPO), env=env, capture_output=True, text=True, timeout=100,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    verdicts = [ln for ln in lines if VERDICT_LINE.match(ln)]
    print(f"doctor: rc={proc.returncode} nonempty_lines={len(lines)} "
          f"verdict_lines={len(verdicts)}")
    if len(lines) < MIN_DOCTOR_LINES:
        fail(f"doctor emitted {len(lines)} lines, below the checker's "
             f"{MIN_DOCTOR_LINES}-line run-evidence bar: {proc.stderr[-400:]}")
    if not verdicts:
        fail("doctor emitted no per-check verdict line, so the checker cannot "
             "tell a real run from a crash")
    if len(lines) < REAL_RUN_FLOOR:
        fail(f"doctor emitted only {len(lines)} lines (expected >= {REAL_RUN_FLOOR}) — "
             "a real run is no longer well above the checker's bar")

    # ---- contract 2: reconciler count line ------------------------------
    for n in (0, 2):
        got = stranded_count(n)
        if got != str(n):
            fail(f"the reconciler reported stranded: {got} for {n} stranded file(s)")

    print("PASS: both contracts hold")
    return 0


def test_the_checkers_contracts_hold(script_sandbox):
    assert main() == 0


if __name__ == "__main__":
    sys.exit(main())
