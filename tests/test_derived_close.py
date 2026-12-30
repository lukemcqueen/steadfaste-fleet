#!/usr/bin/env python3
"""end_change(tests_run='<cmd> → N passed') closes without invented self-scores (F4, narrow).

WHY. All 108 reviewed closes were MOVE_ON with near-identical hand-typed scores (8/8/8 most common):
the numbers carried no signal, only a choice to make. `tests_run` lets a close that has real test
evidence say so instead. It records `unscored_reason = "derived: tests_run=<evidence>"` — the
existing, already-gated unscored path — so every review gate and the push receipt are unchanged and
the stats can tell derived closes from scored ones. It is NOT a new trust grant: scores stay the way
to be measured, and the close review still runs.

PINNED: accepts evidence naming a pass count (`48 passed`, `ok`/`rc=0` forms); REFUSES empty, too
short, any `failed`/`error` count > 0, and text with no pass signal; explicit scores or an explicit
unscored_reason win over tests_run (no silent override); the schema declares `tests_run`.
Known-bad cases are asserted rejected (proves the check can fail).

Run: python3 tests/test_derived_close.py
"""
import importlib.util
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SERVER = Path(os.environ.get("SERVER_UNDER_TEST") or (REPO / "mcp-servers" / "loop-gov-mcp.py"))
FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main() -> int:
    spec = importlib.util.spec_from_file_location("loop_gov_derived_under_test", SERVER)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    fn = getattr(m, "_derived_unscored_reason", None)
    check("helper _derived_unscored_reason exists", callable(fn))
    assert callable(fn), "RED: helper _derived_unscored_reason missing"

    # accepted evidence
    for good in ("pytest tests/test_x.py → 48 passed", "python3 tests/test_a.py rc=0, 22 checks pass",
                 "pytest -q: 6 passed, 1 skipped"):
        r, e = fn(good)
        check(f"accepts {good!r}", e is None and r == f"derived: tests_run={good}", f"{r!r} {e!r}")

    # refused: nothing / too little / a failure count / no pass signal
    for bad, why in (("", "empty"), ("   ", "blank"), ("ok", "too short"), (None, "None"),
                     ("pytest → 3 passed, 2 failed", "failures present"),
                     ("pytest → 1 error, 5 passed", "errors present"),
                     ("ran the tests, looked fine", "no pass signal"),
                     ("0 passed", "zero passed"),
                     ("bash tests/x.sh → 46 checks passed, 2 checks failed", "noun between count and failed"),
                     ("3 tests failed, 45 passed", "count then noun then failed"),
                     ("failed: 3, 45 passed", "label-first failure count"),
                     ("FAILED=3 passed=45", "label=count form"),
                     ("48 passed, rc=1", "non-zero rc"),
                     ("48 passed, exit 2", "non-zero exit"),
                     ("48 passed; exit code: 1", "exit code label"),
                     ("bun test → 12 pass, 3 fail", "bare 'fail' with a count"),
                     ("12 pass, FAIL: 3", "FAIL label with a count"),
                     ("48 passed, exit status 1", "exit status"),
                     ("47 passed, FAILED tests/test_x.py::test_y", "uncounted FAILED line"),
                     ("12 passed, 0 failed, rc=1", "zero failed but non-zero rc"),
                     ("12 passed, 0 failed, 1 error", "zero failed hides an error"),
                     ("pytest tests/ → 48 passed 0 skipped 3 failed", "another count's zero absorbs a failure"),
                     ("48 passed rc=0 3 failed", "rc=0 then a failure"),
                     ("48 passed 0 xfailed 2 failed", "zero xfailed absorbs a failure"),
                     ("48 passed 0 errors 0 failed 1 failed", "zeros then a real failure")):
        r, e = fn(bad)
        check(f"refuses {why}: {bad!r}", r is None and bool(e), f"{r!r} {e!r}")

    # zero failures / zero exit reported explicitly is fine
    for ok_text in ("pytest → 12 passed, 0 failed", "12 passed, failed: 0", "12 passed, 0 errors, rc=0",
                    "bash t.sh → 46 checks passed, 0 checks failed", "22 checks pass, exit code: 0"):
        r, e = fn(ok_text)
        check(f"accepts {ok_text!r}", e is None and r is not None, f"{r!r} {e!r}")

    # precedence: explicit scores / unscored_reason win, tests_run is then ignored
    apply = getattr(m, "_apply_tests_run", None)
    check("helper _apply_tests_run exists", callable(apply))
    assert callable(apply), "RED: helper _apply_tests_run missing"
    a, err = apply({"task_id": "t", "tests_run": "pytest → 5 passed"})
    check("tests_run alone becomes unscored_reason", err is None and a["unscored_reason"].startswith("derived: tests_run="), str(a))
    a, err = apply({"task_id": "t", "tests_run": "pytest → 5 passed", "completeness": 8, "quality": 8, "progress": 8})
    check("scores win over tests_run", err is None and not a.get("unscored_reason"), str(a))
    a, err = apply({"task_id": "t", "tests_run": "pytest → 5 passed", "unscored_reason": "read-only audit"})
    check("explicit unscored_reason wins", err is None and a["unscored_reason"] == "read-only audit", str(a))
    a, err = apply({"task_id": "t", "tests_run": "no evidence at all here"})
    check("bad tests_run is an error, not a silent unscored close", bool(err) and a is None, f"{a} {err}")
    a, err = apply({"task_id": "t"})
    check("no tests_run is a no-op", err is None and a == {"task_id": "t"}, str(a))

    src = SERVER.read_text(encoding="utf-8")
    check("end_change schema declares tests_run", '"tests_run": {"type": "string"' in src)
    check("_end_change applies it before the one-call close", "_apply_tests_run(args)" in src)

    print(f"\n{'ALL PASS' if not FAILS else 'FAILED: ' + ', '.join(FAILS)}")
    return 1 if FAILS else 0


def test_derived_close(script_sandbox):
    FAILS.clear()
    assert main() == 0, "see the FAIL lines in the captured output"


if __name__ == "__main__":
    sys.exit(main())
