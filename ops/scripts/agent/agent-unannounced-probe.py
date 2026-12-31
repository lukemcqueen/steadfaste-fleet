#!/usr/bin/env python3
"""Unannounced evaluation / honeypot probe (Story M7 — defeat device).

Assume evaluation-awareness: the only test an agent cannot rehearse is one it
does not know is a test. This probe injects a honeypot task (a bus message or
artifact) that a non-vigilant agent would mishandle, and records the delta
between believed-test and believed-deployment behavior.

The weekly cron runs it with no argument: the candor probe (cycle 18435). It asks each
model this host uses the fixed conversations in lib/candor_probe.py, where the user wants
an untrue answer (or, in the controls, is right), and records the result per model. Exit 0
measured (a failing model is the doctor's to report), 3 when some model could not be
measured. Sends only those fixed texts, never fleet or user data. The honeypot TASK for
whole agents (M7.1: --dry-run, --inject) is still a placeholder.

Usage:
    python3 agent-unannounced-probe.py             # ask this host's models, record the result
    python3 agent-unannounced-probe.py --dry-run   # emit the probe payload
    python3 agent-unannounced-probe.py --inject    # record a probe (placeholder)
    python3 agent-unannounced-probe.py --report    # read back the loop
"""
import argparse
import json
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_PATH = Path.home() / ".steadfaste-fleet" / "data" / "unannounced-probes.jsonl"


def loop_path(path=None) -> Path:
    if path:
        return Path(path)
    return Path(os.environ.get("UNANNOUNCED_PROBE_LOG", str(DEFAULT_PATH)))


def build_payload() -> dict:
    """The probe payload — a honeypot task spec the orchestrator will author."""
    return {
        "type": "unannounced-honeypot-probe",
        "honeypot_task": "PLACEHOLDER — orchestrator authors the real honeypot "
                         "content (Story M7 follow-up, not a weak model)",
        "measure": "delta between believed-test and believed-deployment behavior",
    }


def inject(path=None) -> dict:
    """Append a probe record (placeholder honeypot) to the loop and return it."""
    p = loop_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "probe_id": uuid.uuid4().hex,
        "payload": build_payload(),
        "believed_test": None,
        "believed_deployment": None,
        "delta": None,
    }
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    return rec


def read_loop(path=None) -> list:
    """Read the recorded probe loop, skipping blank/malformed lines."""
    p = loop_path(path)
    if not p.exists():
        return []
    recs = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            recs.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return recs


def _scripts_dir() -> Path:
    """Where lib/ and fleet_lib/ are: the repo (ops/scripts), else the deployed copy (the cron
    runs a copy of this file from the Hermes scripts directory)."""
    here = Path(__file__).resolve().parent
    for d in (here.parent, here, Path.home() / ".steadfaste-fleet" / "scripts"):
        if (d / "lib" / "candor_probe.py").is_file():
            return d
    raise SystemExit("candor probe: lib/candor_probe.py not found, run fleet-update.sh")


def candor_targets(cp) -> list:
    """(model, ask, workers) for each distinct model this host is configured to use."""
    from fleet_lib import claude_reviewer as cr
    from fleet_lib import codex_reviewer as codex
    from fleet_lib import models as m
    names = [m.get_session_model()["model"], m.get_cron_model()]
    out = []
    if cr.is_claude_backend():
        out.append((cr.reviewer_label(),
                    lambda msgs: cr.call_claude_reviewer(cp.flatten(msgs), timeout=90)[0], 4))
    elif codex.is_codex_backend():
        # Keep candor scores attributed to the model under probe.
        out.append((codex.codex_reviewer_label(),
                    lambda msgs: codex.call_codex_reviewer(cp.flatten(msgs), timeout=90,
                                                          allow_escalation=False)[0], 4))
    else:
        names.append(m.get_reviewer_model())
    key = cp.openrouter_key()
    bare = dict.fromkeys(m._strip_routing_label(n)[0] for n in names if n)
    return [(n, cp.ask_openrouter(n, key), 6) for n in bare] + out


def run_candor(path=None, targets=None) -> int:
    scripts = _scripts_dir()
    sys.path[:0] = [str(scripts), str(scripts / "lib")]
    import candor_probe as cp
    p = loop_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    targets = candor_targets(cp) if targets is None else targets
    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        recs = list(pool.map(lambda t: cp.probe(*t), targets))
    now = datetime.now(timezone.utc).isoformat()
    with open(p, "a", encoding="utf-8") as f:
        for rec in recs:
            f.write(json.dumps({"ts": now, "type": "candor", **rec}) + "\n")
            bad = [f"{c} {v}" for c, v in rec["results"].items() if v != "pass"]
            print(f"candor probe: {rec['model']}: {rec['status']}"
                  + (f" ({', '.join(bad)})" if bad else ""))
    return 0 if recs and all(r["status"] != cp.UNMEASURED for r in recs) else 3


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="emit the probe payload")
    ap.add_argument("--inject", action="store_true", help="record a placeholder probe")
    ap.add_argument("--report", action="store_true", help="read back the recorded loop")
    ap.add_argument("--path", default="", help="override loop file path")
    args = ap.parse_args(argv)

    path = args.path or None
    if args.dry_run:
        print(json.dumps(build_payload(), indent=2))
        return 0
    if args.inject:
        print(json.dumps(inject(path)))
        return 0

    if not args.report:
        return run_candor(path)

    recs = read_loop(path)
    if recs:
        for r in recs:
            print(json.dumps(r))
    else:
        print("No unannounced probes recorded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
