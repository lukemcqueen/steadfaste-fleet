#!/usr/bin/env python3
"""Jev lane routing, phase P1 (docs/plans/jev-lane-routing-measure-first.md).

Two jobs, one stdlib-only leaf module (no relative imports, so a test or the
`ops/scripts/manage/lane-outcomes.py` recorder can load it on its own):

1. `check_lane_models(res)` — doctor check. Each `jev-lane-*` subagent Claude Code
   launched must have run on the model family its agent file declares (haiku /
   sonnet / opus). `CLAUDE_CODE_SUBAGENT_MODEL=sonnet` is set fleet-wide; the plan's P0
   showed the agent file wins, and this check catches the day that stops being true
   (every lane would then silently run on one model and the routing would be a lie).
   It reads only the small `*.meta.json` Claude Code writes beside each subagent
   transcript, so it is cheap enough for every doctor run.
2. `collect()` / `record()` — the measurement the plan needs: one row per lane
   subagent run (lane, model(s) actually run, tokens, duration), appended to a local
   JSONL. Rows carry a hash of the task description, never its text.

WHERE THE DATA COMES FROM. `<projects>/<project>/<session>/subagents/agent-<id>.meta.json`
(`agentType`, `model`, `description`, `finished`) and the matching `agent-<id>.jsonl`
transcript (assistant messages carry `message.model` and `message.usage`). Both are
Claude Code's own files; if the layout changes the check says "no lane runs found"
rather than passing silently on nothing it can read.

LIMIT (documented, not hidden): a transcript does not say whether the work PASSED its
checks, so first-time pass / retries / escalations are NOT in these rows. That outcome
is what `jev lane replay-build --claude-projects` derives; P2 consumes both.

CONCURRENCY. `record()` appends under an exclusive flock on `<store>.lock` and re-reads
the known agent ids inside the lock, so two recorders running at once never write the
same run twice. A reader of the JSONL may see a row appear between two reads; rows are
never rewritten.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Iterator, Optional

PROJECTS = Path.home() / ".claude" / "projects"
AGENTS = Path.home() / ".claude" / "agents"
STORE = Path.home() / ".steadfaste-fleet" / "state" / "lane-outcomes.jsonl"
LANE_PREFIX = "jev-lane-"
FAMILIES = {"haiku": "claude-haiku", "sonnet": "claude-sonnet", "opus": "claude-opus"}
CHECK_NAME = "Jev lane models"


def declared_model(agent_type: str, agents_dir: Path = AGENTS) -> str:
    """The `model:` in the lane's agent file ("" when the file or the line is missing)."""
    try:
        text = (agents_dir / f"{agent_type}.md").read_text()
    except OSError:
        return ""
    head = text.split("---")[1] if text.startswith("---") and text.count("---") >= 2 else ""
    m = re.search(r"^model:\s*([A-Za-z0-9._-]+)\s*$", head, re.M)
    return family_of(m.group(1)) if m else ""


def family_of(value: str) -> str:
    """haiku / sonnet / opus for an alias or a full id (`claude-haiku-5-5`); "" for anything
    else (`inherit`, a pinned third-party id), which cannot be judged against a family."""
    value = (value or "").lower()
    return next((f for f in FAMILIES if f in value), "")


def in_family(model: str, declared: str) -> bool:
    """True when `model` (an id like claude-sonnet-5-5, or the alias) is the declared family."""
    model, declared = (model or "").lower(), (declared or "").lower()
    prefix = FAMILIES.get(declared)
    return bool(prefix) and (model == declared or model.startswith(prefix))


def _meta_files(projects: Path) -> Iterator[Path]:
    try:
        yield from projects.glob("*/*/subagents/agent-*.meta.json")
    except OSError:
        return


def _load(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _usage(transcript: Path) -> dict:
    """Models run, summed token usage and the time span of one subagent transcript.
    A streamed message can appear more than once; the last copy of each id wins."""
    last: dict = {}
    first_ts = last_ts = ""
    try:
        with transcript.open(errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                ts = str(row.get("timestamp") or "")
                if ts:
                    first_ts = first_ts or ts
                    last_ts = ts
                msg = row.get("message")
                if row.get("type") == "assistant" and isinstance(msg, dict):
                    last[str(msg.get("id") or row.get("uuid") or len(last))] = msg
    except OSError:
        pass
    models, totals = set(), {"input_tokens": 0, "output_tokens": 0,
                             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    for msg in last.values():
        model = str(msg.get("model") or "")
        if model and not model.startswith("<"):
            models.add(model)
        use = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        for key in totals:
            totals[key] += int(use.get(key) or 0)
    return {"ran_models": sorted(models), "first_ts": first_ts, "last_ts": last_ts, **totals}


def collect(projects: Path = PROJECTS, agents: Path = AGENTS, since: float = 0.0,
            with_usage: bool = True) -> list[dict]:
    """One row per lane subagent run seen under `projects`, newer than `since` (epoch)."""
    rows = []
    for meta_path in _meta_files(projects):
        meta = _load(meta_path)
        agent_type = str((meta or {}).get("agentType") or "")
        if not agent_type.startswith(LANE_PREFIX):
            continue
        try:
            if meta_path.stat().st_mtime < since:
                continue
        except OSError:
            continue
        agent_id = meta_path.name[len("agent-"):-len(".meta.json")]
        row = {
            "agent_id": agent_id,
            "session": meta_path.parent.parent.name,
            "lane": agent_type[len(LANE_PREFIX):],
            "declared_model": declared_model(agent_type, agents),
            "meta_model": str(meta.get("model") or ""),
            "finished": bool(meta.get("finished")),
            # True only when Claude Code says the caller did NOT pick a model, i.e. the
            # agent file (or the env default) decided. Absent/False: a caller may have
            # overridden it on purpose, so the run cannot be held against the lane.
            "model_not_named": meta.get("modelNotNamed") is True,
            "task_hash": hashlib.sha256(str(meta.get("description") or "").encode()).hexdigest()[:12],
        }
        if with_usage:
            row.update(_usage(meta_path.with_name(f"agent-{agent_id}.jsonl")))
        rows.append(row)
    return rows


def flattened(rows: list[dict]) -> list[dict]:
    """Runs whose model is NOT the family their agent file declares (the failure to catch)."""
    bad = []
    for row in rows:
        declared = row.get("declared_model") or ""
        if not declared or not row.get("model_not_named"):
            continue            # no agent file to compare, or the caller chose the model
        ran = [m for m in (row.get("ran_models") or [row.get("meta_model") or ""]) if m]
        if not ran:
            continue            # the run recorded no model at all: unverifiable, not flattened
        if not all(in_family(m, declared) for m in ran):
            bad.append(row)
    return bad


def known_ids(store: Path) -> set:
    """agent_ids already stored. A damaged store (non-object line, unreadable file) reads as
    what can be read, never as a crash: the doctor must report, and the recorder must append."""
    known: set = set()
    try:
        text = store.read_text(errors="replace")
    except OSError:
        return known
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("agent_id") is not None:
            known.add(row["agent_id"])
    return known


def record(rows: list[dict], store: Path = STORE) -> int:
    """Append rows whose agent_id is not stored yet; returns how many were new."""
    store.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{store}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        known = known_ids(store)
        fresh = [r for r in rows if r["agent_id"] not in known]
        if fresh:
            with store.open("a") as fh:
                fh.write("".join(json.dumps(r, sort_keys=True) + "\n" for r in fresh))
        else:
            store.touch()       # heartbeat: a run that found nothing new still proves the cron fired
        return len(fresh)


STALE_AFTER = 2 * 86400     # the cron runs every 6h and record() touches the store on every run, new rows or not


def _mtime(store: Path) -> float:
    try:
        return store.stat().st_mtime
    except OSError:
        return 0.0          # missing or unreadable counts as never written


def _unrecorded(rows: list[dict], store: Path) -> int:
    known = known_ids(store)
    return sum(1 for r in rows if r["agent_id"] not in known)


def check_lane_models(res, projects: Optional[Path] = None, agents: Optional[Path] = None,
                      days: int = 14, store: Optional[Path] = None) -> None:
    """Doctor check; silent when this host has no Claude Code projects directory."""
    projects = PROJECTS if projects is None else projects
    agents = AGENTS if agents is None else agents
    store = STORE if store is None else store
    if not projects.is_dir():
        return
    rows = collect(projects, agents, since=time.time() - days * 86400, with_usage=False)
    behind = _unrecorded(rows, store) if rows else 0
    if behind and time.time() - _mtime(store) > STALE_AFTER:
        res.add("Jev lane recorder", "WARN",
                f"{behind} lane run(s) are not in {store} and it has not been written for over "
                "2 days — the agent-lane-outcomes cron is not feeding it",
                fix="Run `python3 ~/.steadfaste-fleet/scripts/lane-outcomes.py`, then check the "
                    "agent-lane-outcomes job exists in the Hermes cron list (cron-manifest.yaml).")
    if not rows:
        res.add(CHECK_NAME, "INFO", f"no jev-lane subagent runs in the last {days} days "
                "(nothing to verify, nothing measured)")
        return
    bad = flattened(rows)
    if bad:
        by = sorted({(r["lane"], r["declared_model"], r["meta_model"]) for r in bad})
        shown = "; ".join(f"{lane}: declared {d}, ran {m}" for lane, d, m in by[:4])
        res.add(CHECK_NAME, "WARN",
                f"{len(bad)} of {len(rows)} lane run(s) in {days}d ran on a model other than "
                f"their agent file declares ({shown}) — lane routing is not doing what it says",
                fix="Check CLAUDE_CODE_SUBAGENT_MODEL and ~/.claude/agents/jev-lane-*.md "
                    "(docs/plans/jev-lane-routing-measure-first.md, P0).")
        return
    lanes = sorted({r["lane"] for r in rows})
    judged = sum(1 for r in rows if r.get("model_not_named") and r.get("declared_model")
                 and (r.get("ran_models") or r.get("meta_model")))
    if not judged:
        # Never PASS on nothing it could read: Claude Code may have renamed `modelNotNamed`,
        # or every lane file declares something unjudgeable (`inherit`).
        res.add(CHECK_NAME, "WARN",
                f"{len(rows)} lane run(s) in {days}d but none could be judged (no run marked "
                "caller-unnamed, or no lane file declares haiku/sonnet/opus) — the check is "
                "verifying nothing",
                fix="Inspect a recent ~/.claude/projects/*/*/subagents/agent-*.meta.json for the "
                    "`modelNotNamed` field and the model: line of ~/.claude/agents/jev-lane-*.md.")
        return
    res.add(CHECK_NAME, "PASS", f"{judged} of {len(rows)} lane run(s) in {days}d judged (the rest "
            f"had a caller-chosen model), every judged one on its declared model "
            f"(lanes seen: {', '.join(lanes)})")
