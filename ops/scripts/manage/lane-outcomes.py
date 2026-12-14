#!/usr/bin/env python3
"""Record Jev lane subagent runs (model, tokens, duration) into a local JSONL.

    python3 lane-outcomes.py                 # record new runs from the last 30 days
    python3 lane-outcomes.py --days 90       # wider window
    python3 lane-outcomes.py --summary       # per-lane counts and tokens, no write

See docs/plans/jev-lane-routing-measure-first.md (P1). Idempotent: a run already in the
store is skipped, so it is safe to run from cron or by hand, even twice at once.
It reads only Claude Code's own project files and writes only the store; on a host
without Claude Code it says so and exits 0.
"""
import argparse
import collections
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from fleet_doctor import lane_outcomes as lo  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--projects", type=Path, default=lo.PROJECTS)
    ap.add_argument("--agents", type=Path, default=lo.AGENTS)
    ap.add_argument("--store", type=Path, default=lo.STORE)
    ap.add_argument("--summary", action="store_true", help="print per-lane totals; write nothing")
    args = ap.parse_args(argv)
    if not args.projects.is_dir():
        print(f"no Claude Code projects directory at {args.projects} — nothing to record")
        return 0
    rows = lo.collect(args.projects, args.agents, since=time.time() - args.days * 86400)
    if args.summary:
        per = collections.defaultdict(lambda: [0, 0, 0])
        for r in rows:
            per[r["lane"]][0] += 1
            per[r["lane"]][1] += r.get("input_tokens", 0) + r.get("cache_creation_input_tokens", 0)
            per[r["lane"]][2] += r.get("output_tokens", 0)
        for lane in sorted(per):
            n, tin, tout = per[lane]
            print(f"{lane:9s} runs={n:4d} in(+cache write)={tin:>12,} out={tout:>10,}")
        print(f"flattened: {len(lo.flattened(rows))} of {len(rows)}")
        return 0
    added = lo.record(rows, args.store)
    print(f"{len(rows)} lane run(s) seen, {added} new recorded in {args.store}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
