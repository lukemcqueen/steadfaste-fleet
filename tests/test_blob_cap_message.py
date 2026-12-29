#!/usr/bin/env python3
"""The blob-refusal budget sentence must state the cap a pass REALLY applies.

WHY. end_change refused 116 of 315 calls with "the per-close budget is 15 blobs", but one pass
judges CLOSE_BLOBS_PER_WINDOW (4), so an agent reading "15" expected one more call and got up
to four. The sentence now states the real per-pass cap and the honest number of closes left.

PINNED: it names CLOSE_BLOBS_PER_WINDOW; it states ceil(uncovered / cap) closes left; the old
"15 blobs" claim never appears; zero/negative uncovered still renders without dividing by zero.
Known-bad: the old wording is asserted to FAIL these checks (proves the test can fail).

Run: python3 tests/test_blob_cap_message.py
"""
import importlib.util
import math
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SERVER = Path(os.environ.get("SERVER_UNDER_TEST") or (REPO / "mcp-servers" / "loop-gov-mcp.py"))


def _mod():
    spec = importlib.util.spec_from_file_location("loop_gov_capmsg_under_test", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check(text, uncovered, cap, window_s):
    errs = []
    if f"{cap} blob" not in text:
        errs.append(f"does not state the per-pass cap {cap}")
    want = max(1, math.ceil(uncovered / cap)) if uncovered > 0 else 0
    if uncovered > 0 and f"about {want} more close" not in text:
        errs.append(f"does not state {want} more close(s)")
    if f"{int(window_s)}s" not in text:
        errs.append("does not state the window")
    if "15 blobs" in text:
        errs.append("still claims 15 blobs per close")
    return errs


def main():
    m = _mod()
    cap, win = m.CLOSE_BLOBS_PER_WINDOW, m.BLOB_REVIEW_BUDGET_S
    assert hasattr(m, "_blob_budget_sentence"), "helper _blob_budget_sentence missing"
    failures = []
    for n in (1, cap - 1, cap, cap + 1, 15, 16, 0, -3):
        errs = check(m._blob_budget_sentence(n), n, cap, win)
        if errs:
            failures.append((n, errs))
    # known-bad: the pre-change wording must be rejected by the same checker
    old = ("(the per-close budget is 15 blobs / 240s).")
    assert check(old, 9, cap, win), "known-bad wording was NOT rejected: the test cannot fail"
    if failures:
        for f in failures:
            print("FAIL", f)
        sys.exit(1)
    print(f"ok: budget sentence states cap={cap}, window={int(win)}s for 8 edge cases; known-bad rejected")


def test_every_check_passes():
    from script_checks import assert_script_passes
    assert_script_passes(__file__)


if __name__ == "__main__":
    main()
