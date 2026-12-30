#!/usr/bin/env python3
"""The soul-refinement extraction script must stay re-runnable.

    python3 tests/test_extract_human_messages.py     # exit 0 = pass

The 2026-10-07 soul-refinement report makes a load-bearing claim — "54 user
rows, 30 human, 3 sessions" — sourced from docs/reviews/extract-human-messages.py.
A report whose evidence script silently stops working is worse than no report:
the number looks authoritative and can't be reproduced. This runs the script on
a small sessions store it builds in a temp HOME, where every count is known, so
it needs no host's own store and can never dump real messages.
"""
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "docs" / "reviews" / "extract-human-messages.py"
DAY = "2026-10-07"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)


def at(hour, day=DAY):
    return int(datetime.datetime.fromisoformat(f"{day}T{hour:02d}:00:00").timestamp())


# (session, role, content, timestamp, active)
ROWS = [
    ("sess-one", "user", "please fix the report", at(9), 1),
    ("sess-one", "user", "and then ship it", at(10), 1),
    ("sess-two", "user", "what is left?", at(11), 1),
    # user rows no human typed: counted as user_rows, not as human_rows
    ("sess-cron", "user", "[IMPORTANT: scheduled run]", at(12), 1),
    ("sess-cron", "user", "[Cron delivery] done", at(13), 1),
    ("sess-cron", "user", "[INTERNAL NOTIFICATION] restarted", at(14), 1),
    # not counted at all
    ("sess-off", "user", "a deactivated message", at(15), 0),
    ("sess-one", "assistant", "on it", at(9), 1),
    ("sess-old", "user", "said the day before", at(23, "2026-10-06"), 1),
    ("sess-new", "user", "said the day after", at(0, "2026-10-08"), 1),
]


def make_store(home):
    db = home / ".hermes" / "state.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
                "content TEXT, timestamp INTEGER, active INTEGER)")
    con.executemany("INSERT INTO messages (session_id, role, content, timestamp, active) "
                    "VALUES (?,?,?,?,?)", ROWS)
    con.commit()
    con.close()
    return db


def main():
    check(SCRIPT.exists(), f"missing extraction script: {SCRIPT}")
    if failures:
        return report()

    text = SCRIPT.read_text()
    check("mode=ro" in text, "script must open the sessions store read-only (mode=ro)")
    check("query_only=1" in text, "script must set PRAGMA query_only=1")

    with tempfile.TemporaryDirectory() as tmp:
        home, out_dir = Path(tmp) / "home", Path(tmp) / "out"
        db = make_store(home)
        before = db.read_bytes()
        env = dict(os.environ, HOME=str(home), USER_MSGS_OUT_DIR=str(out_dir))
        proc = subprocess.run([sys.executable, str(SCRIPT), DAY],
                              capture_output=True, text=True, timeout=60, env=env)
        check(proc.returncode == 0, f"script exited {proc.returncode}: {proc.stderr[:400]}")
        check(f"day={DAY} user_rows=6 human_rows=3\n" in proc.stdout,
              f"wrong counts: {proc.stdout[:200]!r}")
        check("sessions_with_human=2\n" in proc.stdout,
              f"wrong session count: {proc.stdout[:200]!r}")
        check("please fix the report" in proc.stdout, "a human message must be listed")
        check("scheduled run" not in proc.stdout, "cron scaffolding must not be listed")

        out = out_dir / "user_msgs.json"
        check(out.exists(), "script must write user_msgs.json into USER_MSGS_OUT_DIR")
        if out.exists():
            check([r["content"] for r in json.loads(out.read_text())]
                  == [r[2] for r in ROWS[:6]], "the dump must hold the day's six user rows")
        check(db.read_bytes() == before, "the sessions store must not change")
    # The dump carries the operator's own message text and the repo is public.
    check(not (SCRIPT.parent / "user_msgs.json").exists(),
          "the repo copy must never be written beside the script again")
    return report()


def report():
    if failures:
        print("FAIL:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("PASS: extraction script is re-runnable and read-only")
    return 0


def test_the_extraction_script_reruns_and_counts_right(script_sandbox):
    failures.clear()
    assert main() == 0, "see the FAIL lines in the captured output"


if __name__ == "__main__":
    raise SystemExit(main())
