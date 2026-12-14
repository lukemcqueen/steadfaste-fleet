"""Jev lane routing P1 (docs/plans/jev-lane-routing-measure-first.md): the recorder and
the doctor check that every lane subagent ran on the model its agent file declares."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_MANAGE = _REPO / "ops" / "scripts" / "manage"
if str(_MANAGE) not in sys.path:
    sys.path.insert(0, str(_MANAGE))

from fleet_doctor import lane_outcomes as lo  # noqa: E402
from fleet_doctor.results import Results  # noqa: E402

DECLARED = {"jev-lane-small": "haiku", "jev-lane-medium": "sonnet",
            "jev-lane-high": "opus", "jev-lane-escalate": "opus"}


def _agents(tmp_path):
    d = tmp_path / "agents"
    d.mkdir()
    for name, model in DECLARED.items():
        (d / f"{name}.md").write_text(f"---\nname: {name}\nmodel: {model}\neffort: low\n---\nbody\n")
    return d


def _run(tmp_path, agent_id, agent_type, ran, named=False, desc="secret task text",
         session="s1", in_tok=10, out_tok=5):
    """One subagent run laid out the way Claude Code writes it."""
    sub = tmp_path / "projects" / "proj" / session / "subagents"
    sub.mkdir(parents=True, exist_ok=True)
    meta = {"agentType": agent_type, "description": desc, "model": ran, "finished": True}
    if not named:
        meta["modelNotNamed"] = True
    (sub / f"agent-{agent_id}.meta.json").write_text(json.dumps(meta))
    rows = [{"type": "user", "timestamp": "2026-12-14T01:00:00Z", "message": {}},
            # the same streamed message twice: it must be counted once
            {"type": "assistant", "timestamp": "2026-12-14T01:00:05Z",
             "message": {"id": "m1", "model": ran,
                         "usage": {"input_tokens": in_tok, "output_tokens": out_tok}}},
            {"type": "assistant", "timestamp": "2026-12-14T01:00:09Z",
             "message": {"id": "m1", "model": ran,
                         "usage": {"input_tokens": in_tok, "output_tokens": out_tok}}}]
    (sub / f"agent-{agent_id}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def _check(tmp_path, fresh=True):
    res = Results()
    lo.check_lane_models(res, projects=tmp_path / "projects", agents=tmp_path / "agents",
                         store=tmp_path / "fresh-store.jsonl" if fresh else tmp_path / "s.jsonl")
    return {c["name"]: c for c in res.checks}


def test_collect_reads_model_tokens_and_hashes_the_task(tmp_path):
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-small", "claude-haiku-5-5", in_tok=7, out_tok=3)
    (row,) = lo.collect(tmp_path / "projects", tmp_path / "agents")
    assert (row["lane"], row["declared_model"], row["ran_models"]) == ("small", "haiku", ["claude-haiku-5-5"])
    assert (row["input_tokens"], row["output_tokens"]) == (7, 3)       # duplicate message counted once
    assert "secret task text" not in json.dumps(row) and len(row["task_hash"]) == 12


def test_non_lane_subagents_are_ignored(tmp_path):
    _agents(tmp_path)
    _run(tmp_path, "g1", "general-purpose", "claude-opus-5-5")
    assert lo.collect(tmp_path / "projects", tmp_path / "agents") == []


def test_check_passes_when_every_lane_ran_on_its_declared_model(tmp_path):
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-small", "claude-haiku-5-5")
    _run(tmp_path, "a2", "jev-lane-escalate", "claude-opus-5-5")
    c = _check(tmp_path)[lo.CHECK_NAME]
    assert c["status"] == "PASS" and "2 of 2" in c["detail"]


def test_check_catches_a_flattened_lane(tmp_path):
    """Negative control: this is the failure the check exists for."""
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-small", "claude-sonnet-5-5")      # haiku lane run on sonnet
    c = _check(tmp_path)[lo.CHECK_NAME]
    assert c["status"] == "WARN" and "declared haiku, ran claude-sonnet-5-5" in c["detail"]


def test_a_model_the_caller_chose_is_not_held_against_the_lane(tmp_path):
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-escalate", "claude-fable-5-2", named=True)
    c = _check(tmp_path)[lo.CHECK_NAME]
    assert c["status"] == "WARN" and "none could be judged" in c["detail"]   # never PASS on nothing


def test_no_runs_is_reported_not_passed_silently(tmp_path):
    _agents(tmp_path)
    (tmp_path / "projects").mkdir()
    assert _check(tmp_path)[lo.CHECK_NAME]["status"] == "INFO"


def test_silent_without_a_claude_projects_dir(tmp_path):
    assert _check(tmp_path) == {}


def test_old_runs_fall_outside_the_window(tmp_path):
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-small", "claude-sonnet-5-5")
    meta = next((tmp_path / "projects").rglob("*.meta.json"))
    old = time.time() - 40 * 86400
    import os
    os.utime(meta, (old, old))
    assert _check(tmp_path)[lo.CHECK_NAME]["status"] == "INFO"


def test_record_is_idempotent_and_safe_under_concurrency(tmp_path):
    _agents(tmp_path)
    for i in range(4):
        _run(tmp_path, f"a{i}", "jev-lane-medium", "claude-sonnet-5-5")
    rows = lo.collect(tmp_path / "projects", tmp_path / "agents")
    store = tmp_path / "state" / "lane-outcomes.jsonl"
    added = []
    threads = [threading.Thread(target=lambda: added.append(lo.record(rows, store))) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    lines = store.read_text().splitlines()
    assert sum(added) == 4 and len(lines) == 4                        # six racers, four rows
    assert len({json.loads(l)["agent_id"] for l in lines}) == 4
    assert lo.record(rows, store) == 0


def test_the_recorder_script_runs_and_summarises(tmp_path):
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-high", "claude-opus-5-5")
    cmd = [sys.executable, str(_MANAGE / "lane-outcomes.py"), "--projects", str(tmp_path / "projects"),
           "--agents", str(tmp_path / "agents"), "--store", str(tmp_path / "s.jsonl")]
    out = subprocess.run(cmd + ["--summary"], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and "high" in out.stdout and "flattened: 0 of 1" in out.stdout
    assert not (tmp_path / "s.jsonl").exists()                        # --summary writes nothing
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert "1 new recorded" in out.stdout and (tmp_path / "s.jsonl").exists()


def test_the_check_is_registered_in_both_doctor_lists():
    src = (_MANAGE / "fleet_doctor" / "cli.py").read_text()
    assert src.count("check_lane_models,") == 2 and "import check_lane_models" in src


def test_a_lane_file_with_a_full_model_id_is_still_judged(tmp_path):
    """ADV-14250-1: `model: claude-haiku-5-5` is valid in an agent file; it must not make
    every run look flattened."""
    agents = _agents(tmp_path)
    (agents / "jev-lane-small.md").write_text("---\nname: x\nmodel: claude-haiku-5-5\n---\n")
    _run(tmp_path, "a1", "jev-lane-small", "claude-haiku-5-5")
    assert _check(tmp_path)[lo.CHECK_NAME]["status"] == "PASS"
    _run(tmp_path, "a2", "jev-lane-small", "claude-opus-5-5")        # still catches a real mismatch
    assert _check(tmp_path)[lo.CHECK_NAME]["status"] == "WARN"


def test_an_unjudgeable_declaration_is_skipped_not_flagged(tmp_path):
    agents = _agents(tmp_path)
    (agents / "jev-lane-small.md").write_text("---\nname: x\nmodel: inherit\n---\n")
    _run(tmp_path, "a1", "jev-lane-small", "claude-opus-5-5")
    assert _check(tmp_path)[lo.CHECK_NAME]["status"] == "WARN"       # 0 judged: said, not passed


def test_a_run_with_no_recorded_model_is_not_called_flattened(tmp_path):
    """ADV-14250-2: a partial layout must not read as 'declared haiku, ran <nothing>'."""
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-small", "")
    for f in (tmp_path / "projects").rglob("agent-a1.jsonl"):
        f.write_text("")                                            # no assistant rows either
    assert lo.flattened(lo.collect(tmp_path / "projects", tmp_path / "agents")) == []


def test_both_files_are_in_the_deploy_map():
    """A module imported by the deployed doctor but absent from the deploy map reaches no
    host (the 'Deploy sync' doctor failure that blocked the first push of this change)."""
    src = (_REPO / "ops" / "scripts" / "fleet-update.sh").read_text()
    assert '"ops/scripts/manage/fleet_doctor/lane_outcomes.py"' in src
    assert '"ops/scripts/manage/lane-outcomes.py"' in src


def test_a_renamed_layout_field_is_reported_not_passed(tmp_path):
    """ADV-14250-1: if Claude Code stops writing modelNotNamed, no run can be judged."""
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-small", "claude-haiku-5-5")
    for m in (tmp_path / "projects").rglob("*.meta.json"):
        d = json.loads(m.read_text())
        d.pop("modelNotNamed", None)
        m.write_text(json.dumps(d))
    assert _check(tmp_path)[lo.CHECK_NAME]["status"] == "WARN"


def test_a_meta_with_no_model_field_is_not_a_pass(tmp_path):
    """ADV-14258-1: modelNotNamed + a declared lane but no `model` verifies nothing."""
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-small", "claude-haiku-5-5")
    for m in (tmp_path / "projects").rglob("*.meta.json"):
        d = json.loads(m.read_text())
        d.pop("model", None)
        m.write_text(json.dumps(d))
    assert _check(tmp_path)[lo.CHECK_NAME]["status"] == "WARN"


def test_a_store_the_cron_stopped_feeding_is_reported(tmp_path):
    """The recorder is only useful while something runs it: unrecorded runs plus a store
    untouched for two days means the cron is not firing."""
    import os, time
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-small", "claude-haiku-5-5")
    assert "Jev lane recorder" in _check(tmp_path)            # no store at all: reported
    store = tmp_path / "fresh-store.jsonl"
    rows = lo.collect(tmp_path / "projects", tmp_path / "agents", since=0)
    lo.record(rows, store)
    assert "Jev lane recorder" not in _check(tmp_path)        # recorded: quiet
    _run(tmp_path, "a2", "jev-lane-small", "claude-haiku-5-5")
    assert "Jev lane recorder" not in _check(tmp_path)        # new run but store fresh: quiet
    old = time.time() - 3 * 86400
    os.utime(store, (old, old))
    assert "Jev lane recorder" in _check(tmp_path)            # new run and stale store: reported


def test_the_cron_is_in_the_manifest():
    src = (_REPO / "ops" / "install" / "cron-manifest.yaml").read_text()
    assert "name: agent-lane-outcomes" in src and "script: lane-outcomes.py" in src


def test_a_damaged_store_is_read_not_crashed_on(tmp_path):
    """ADV-14285-1: non-object JSON lines and an unreadable store must not raise."""
    store = tmp_path / "s.jsonl"
    store.write_text('[]\n1\n"x"\nnot json\n{"agent_id": "a1"}\n')
    assert lo.known_ids(store) == {"a1"}
    store.chmod(0)
    try:
        assert lo.known_ids(store) == set()
        assert lo.record([{"agent_id": "z"}], tmp_path / "other.jsonl") == 1   # recorder still works
    finally:
        store.chmod(0o644)


def test_a_cron_that_found_nothing_new_still_counts_as_running(tmp_path):
    """ADV-14285-1 (second review): mtime must be a heartbeat. Store older than two days, all
    old runs recorded, the cron fires with nothing new, then one new run appears: no WARN."""
    import os, time
    _agents(tmp_path)
    _run(tmp_path, "a1", "jev-lane-small", "claude-haiku-5-5")
    store = tmp_path / "fresh-store.jsonl"
    lo.record(lo.collect(tmp_path / "projects", tmp_path / "agents", since=0), store)
    old = time.time() - 3 * 86400
    os.utime(store, (old, old))
    lo.record(lo.collect(tmp_path / "projects", tmp_path / "agents", since=0), store)   # nothing new
    _run(tmp_path, "a2", "jev-lane-small", "claude-haiku-5-5")
    assert "Jev lane recorder" not in _check(tmp_path)
