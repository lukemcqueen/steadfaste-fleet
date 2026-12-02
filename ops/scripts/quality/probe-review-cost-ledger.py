#!/usr/bin/env python3
"""Prove the review-cost ledger columns end to end, on a COPY of the live DB.

Why a script: a pasted transcript in a docs file cannot be re-executed by a
later reader. This drives the REAL recorder (`_record_review_call` in
loop-gov-mcp.py) against a throwaway copy of the host's loop-governance.db and
prints every value it needs to be checked against by hand.

    python3 ops/scripts/quality/probe-review-cost-ledger.py [--db <path>]

Exit 0 = the two cost columns exist, a row written by the recorder carries a
non-NULL cost for a priced model and NULL for an unpriced one, and the
arithmetic reproduces. Exit 1 = any of that failed (the reasons are printed).
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]  # ops/scripts/quality/<this file>
MCP = REPO / "mcp-servers" / "loop-gov-mcp.py"

USAGE = {
    "prompt_tokens": 40_000,
    "prompt_tokens_details": {"cache_read_tokens": 10_000},
    "completion_tokens": 800,
    "completion_tokens_details": {"reasoning_tokens": 6_000},
}


def _load_module(path: Path, alias: str):
    spec = importlib.util.spec_from_file_location(alias, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(Path.home() / ".steadfaste-fleet"
                                        / "data" / "loop-governance.db"))
    ap.add_argument("--model", default="")
    args = ap.parse_args()

    failures: list[str] = []

    workdir = Path(tempfile.mkdtemp(prefix="ledger-probe-"))
    target = workdir / "loop-governance.db"
    src = Path(args.db)
    if src.exists():
        shutil.copy(src, target)
        print(f"DB         : copy of {src} ({src.stat().st_size} bytes)")
    else:
        print(f"DB         : {src} absent — probing a fresh database")

    sys.path.insert(0, str(REPO / "ops" / "scripts"))  # fleet_lib is imported by path
    gov = _load_module(MCP, "probe_ledger_gov")
    gov.LOOP_DB = target

    try:
        from fleet_lib import models as M
    except ImportError as e:
        print(f"FAILED: cannot import fleet_lib.models from {REPO / 'ops' / 'scripts'} "
              f"(the same sys.path the recorders bootstrap with): {e}", file=sys.stderr)
        return 1

    model = args.model or M.REVIEWER_MODEL_DEFAULT
    print(f"CANONICAL  : {M.REVIEWER_MODEL_DEFAULT}")
    print(f"RESOLVED   : {M.get_reviewer_model()}")
    print(f"MODEL      : {model}")

    gov._record_review_call("probe", model, USAGE, reviewer_id="probe")
    # Unpriced models must record NULL cost AND NULL snapshot through the REAL
    # recorder — a helper returning None is not the same as the row being NULL.
    gov._record_review_call("probe", "nobody/unpriced-model", USAGE, reviewer_id="probe")

    con = sqlite3.connect(target)
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(review_calls)")]
        print(f"COLS       : {cols}")
        missing = {"estimated_cost_usd", "price_snapshot"} - set(cols)
        if missing:
            failures.append(f"missing column(s): {sorted(missing)}")

        row = con.execute(
            "SELECT reviewer_model, prompt_tokens, completion_tokens, reasoning_tokens,"
            " estimated_cost_usd, price_snapshot FROM review_calls"
            " WHERE source='probe' ORDER BY ts DESC").fetchone()
        print(f"PROBE ROW  : {row}")
        if row is None:
            failures.append("the real recorder wrote no probe row")
        else:
            cost, snap = row[4], row[5]
            if cost is None:
                failures.append("priced model recorded NULL cost")
            if not snap:
                failures.append("price_snapshot empty for a priced model")
            if cost is not None:
                # Re-derive through the PUBLIC API the recorder itself calls — not
                # private internals, so a signature change cannot fake the match.
                expect = M.estimate_review_cost(model, USAGE)
                print(f"ARITHMETIC : recorded={cost} recomputed={expect}"
                      f" ({'match' if abs(expect - cost) < 1e-9 else 'MISMATCH'})")
                if abs(expect - cost) >= 1e-9:
                    failures.append(f"arithmetic mismatch: {cost} vs {expect}")

        unpriced = con.execute(
            "SELECT estimated_cost_usd, price_snapshot FROM review_calls"
            " WHERE source='probe' AND reviewer_model='nobody/unpriced-model'").fetchone()
        print(f"UNPRICED   : {unpriced} (row must be (None, ''), never 0)")
        if unpriced is None or unpriced[0] is not None or unpriced[1] != "":
            failures.append(f"unpriced model row not NULL: {unpriced}")

        total = con.execute("SELECT COUNT(*), COUNT(estimated_cost_usd)"
                            " FROM review_calls").fetchone()
        print(f"ROWS       : total={total[0]} priced={total[1]}")
    finally:
        con.close()

    if failures:
        print("\nFAILED:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\nOK: cost columns present, row written, arithmetic reproduces.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
