#!/usr/bin/env python3
"""agent-loop-gov-lock-watchdog.py detects and reports a stuck write lock, and never kills its holder.

A process named loop-gov-mcp.py holds a real BEGIN IMMEDIATE on a loop-governance.db in a throwaway
home, and this repo's watchdog runs on that home. The live database is never opened. Only the holder
is shown to the watchdog, so the loop-gov daemons running on the host change nothing.

Run:  python3 tests/test_loop_gov_lock_watchdog.py
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WATCHDOG = REPO / "ops" / "scripts" / "health" / "agent-loop-gov-lock-watchdog.py"

HOLDER = """import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1], timeout=1)
c.execute("BEGIN IMMEDIATE")
print("LOCK HELD", flush=True)
time.sleep(60)
"""

# Runs the real main(); narrows the real pgrep result to the holder and shortens the 10 s probe.
DRIVER = """import importlib.util, sys
sys.path.insert(0, sys.argv[1])
spec = importlib.util.spec_from_file_location("lock_watchdog", sys.argv[2])
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)
wd.PROBE_TIMEOUT_MS = 500
found = wd._loop_gov_pids
wd._loop_gov_pids = lambda: [p for p in found() if p == int(sys.argv[3])]
sys.exit(wd.main())
"""

failures: list[str] = []


def check(cond, msg):
    print(f"  {'PASS' if cond else 'FAIL'} {msg}")
    if not cond:
        failures.append(msg)


def writable(db) -> bool:
    c = sqlite3.connect(str(db), timeout=0.5)
    try:
        c.execute("BEGIN IMMEDIATE")
        c.rollback()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        c.close()


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="lock-watchdog-"))
    db = home / ".steadfaste-fleet" / "data" / "loop-governance.db"
    db.parent.mkdir(parents=True)
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE loop_cycles (id INTEGER)")
    c.commit()
    c.close()
    if not Path("/proc").is_dir():
        # Without /proc a holder is named only as a daemon older than the deployed module.
        deployed = home / ".steadfaste-fleet" / "tools" / "loop-governance" / "loop-gov-mcp.py"
        deployed.parent.mkdir(parents=True)
        deployed.write_text("# newer than the holder\n")
        os.utime(deployed, (time.time() + 3600,) * 2)

    script = home / "loop-gov-mcp.py"
    script.write_text(HOLDER)
    env = {k: v for k, v in os.environ.items() if k != "FLEET_DEPLOY_HOME"}
    env["HOME"] = str(home)

    def watchdog(pid):
        return subprocess.run(
            [sys.executable, "-c", DRIVER, str(REPO / "ops" / "scripts"), str(WATCHDOG), str(pid)],
            env=env, capture_output=True, text=True, timeout=60)

    check(writable(db), "database writable before the lock")
    holder = subprocess.Popen([sys.executable, str(script), str(db)], stdout=subprocess.PIPE, text=True)
    try:
        check(holder.stdout.readline().strip() == "LOCK HELD", "holder reports LOCK HELD")
        check(not writable(db), "database blocked while the lock is held")

        r = watchdog(holder.pid)
        check(r.returncode == 1, f"watchdog exits 1 on a stuck lock (rc={r.returncode})")
        check("DETECTED" in r.stdout and "STILL write-blocked" in r.stdout,
              f"watchdog reports the lock: {(r.stdout + r.stderr)[:300]!r}")
        check(f"pids {holder.pid}." in r.stdout, f"watchdog names holder pid {holder.pid}")

        check(holder.poll() is None, "holder still alive after the watchdog (it never kills)")
        check(not writable(db), "database still blocked after the watchdog")
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()

    r = watchdog(holder.pid)
    check((r.returncode, r.stdout) == (0, ""),
          f"watchdog is silent once the lock is gone (rc={r.returncode}, {(r.stdout + r.stderr)[:300]!r})")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


def test_a_stuck_lock_is_reported_and_its_holder_left_alive(script_sandbox):
    failures.clear()
    assert main() == 0, "see the FAIL lines in the captured output"


if __name__ == "__main__":
    sys.exit(main())
