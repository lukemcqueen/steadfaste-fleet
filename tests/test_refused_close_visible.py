#!/usr/bin/env python3
"""A refused close is visible at the moment work is stacked under it.

Luke (2026-10-02): "will your lock issue be a continual issue?" and then "fix this".

The fault this fixes: a refused close leaves the lock HELD with nothing saying so.
The next change then gets stacked under it in silence, and the reviewer later reads
a task description that no longer matches the diff — the one case the close-out skill
calls unclosable by a worker. That is what happened to cycle 10445, and the same
door is open for every agent.

Two halves, both asserted here:

  A. The GATE records the refusal on the lock (`close_refused`: cycle, verdict,
     blocking count, finding ids) when the review returns critical/high findings, and
     clears the marker when the review is CLEAN. A worker cannot forge the marker —
     only the gate writes it.
  B. The pre-commit ADVISORY fires exactly when a matching lock carries that marker,
     and stays silent otherwise. It always exits 0: it warns, it never blocks. (A
     blocking version could deadlock an agent whose close is legitimately stuck,
     which is a worse failure than the one it prevents.)
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("loop_gov_mcp_refused", REPO / "mcp-servers" / "loop-gov-mcp.py")
mcp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcp)

# Tests must NOT write into the PRODUCTION governance log: the gate's logger appends
# to ~/.steadfaste-fleet/logs/loop-governance.log, so running these tests injected
# fabricated "cycle 1" / "cycle 999" lines into the audit trail (found 2026-10-02 by
# reading the log back). The audit log must only ever contain real cycles, so the
# gate logger is silenced here and the refused-close test asserts the file does not
# grow during a run.
import logging as _logging  # noqa: E402

_gate_log = _logging.getLogger("loop-governance")
# Level alone is the silencing — the gate's FileHandler stays ATTACHED on purpose:
# test_tests_do_not_pollute_the_production_log re-enables the level to prove the
# handler really targets the real production log (a control that clearing handlers
# here would make impossible).
_gate_log.setLevel(_logging.CRITICAL + 1)
_gate_log.propagate = False

ADVISORY = REPO / "ops" / "scripts" / "governance-refused-close-advisory.sh"
SLUG = "steadfaste-fleet"
_F: list[str] = []


def _check(name: str, cond: bool, detail: str = "") -> None:
    print(("  PASS  " if cond else "  FAIL  ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        _F.append(name)


FINDINGS_JSON = json.dumps({
    "verdict": "FINDINGS",
    "findings": [{
        "finding_id": "ADV-999-1", "severity": "high", "technique": "unverified-claim",
        # NB: the evidence must QUOTE text that is really in the material, or Layer 1
        # refutation correctly drops the finding and nothing blocks (that is the
        # refutation layer doing its job, not a bug — learned the first run).
        "target": "note", "evidence": "a note", "recommendation": "commit a test",
    }],
})
CLEAN_JSON = json.dumps({"verdict": "CLEAN", "findings": []})


def _make_repo(home: Path) -> Path:
    """A governed repo under a temp HOME, with a COMPLEX uncommitted change."""
    repo = home / SLUG
    (repo / "mcp-servers").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", "."], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "README.md").write_text("base\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    # an always-review path + >50 lines, left uncommitted (uncommitted work counts)
    # an always-review path + >50 lines, left uncommitted (uncommitted work counts). The SIZE is
    # what makes the gate run a review at all — a trivial diff is skipped before any reviewer is
    # called — while the SPLIT threshold is raised explicitly where the gate is invoked below, so
    # the two no longer have to be balanced against each other by line count.
    (repo / "mcp-servers" / "big.py").write_text("\n".join(f"x{i} = {i}" for i in range(60)) + "\n")
    # the reviewer prompt template must be present or the gate refuses before it
    # ever reviews (that refusal is itself now marked — see TEMPLATE_MISSING).
    tmpl = repo / getattr(mcp, "REVIEW_TEMPLATE_REL", "docs/templates/adversarial-reviewer-prompt.md")
    tmpl.parent.mkdir(parents=True, exist_ok=True)
    tmpl.write_text("You are an independent adversarial reviewer.\n\n"
                    + mcp.REVIEW_MARKER + "\n")
    return repo


def _block_text(block) -> str:
    """The refusal message — names WHICH path refused, so a failure is diagnosable."""
    try:
        return block.content[0].text
    except Exception:
        return str(block)


def test_refused_close_visible() -> None:
    # ── B. the advisory script (real subprocess, no mocks) ──
    print("B. the pre-commit advisory fires on a refused-close lock, and only then")
    with tempfile.TemporaryDirectory() as td:
        state = Path(td)
        lock = state / ".governance-test.json"

        # B1: no lock at all
        out = subprocess.run(["bash", str(ADVISORY), SLUG],
                             capture_output=True, text=True,
                             env={**os.environ, "GOVERNANCE_STATE_DIR": str(state)})
        _check("silent with no lock", "ADVISORY" not in out.stdout and out.returncode == 0)

        # B2: lock for this repo WITHOUT the marker
        lock.write_text(json.dumps({"repo_slug": SLUG, "task_id": "t"}))
        out = subprocess.run(["bash", str(ADVISORY), SLUG], capture_output=True, text=True,
                             env={**os.environ, "GOVERNANCE_STATE_DIR": str(state)})
        _check("silent without the marker", "ADVISORY" not in out.stdout and out.returncode == 0)

        # B3: lock for a DIFFERENT repo, carrying the marker → silent here
        lock.write_text(json.dumps({"repo_slug": "other-repo", "close_refused": {"cycle_id": 5}}))
        out = subprocess.run(["bash", str(ADVISORY), SLUG], capture_output=True, text=True,
                             env={**os.environ, "GOVERNANCE_STATE_DIR": str(state)})
        _check("silent for another repo's lock", "ADVISORY" not in out.stdout)

        # B4: this repo's lock WITH the marker → the advisory, naming the cycle
        lock.write_text(json.dumps({
            "repo_slug": SLUG, "task_id": "t",
            "close_refused": {"at": "2026-10-02T05:43:21Z", "cycle_id": 10445,
                              "verdict": "FINDINGS", "blocking": 4,
                              "finding_ids": ["ADV-10445-1", "ADV-10445-2"]}}))
        out = subprocess.run(["bash", str(ADVISORY), SLUG], capture_output=True, text=True,
                             env={**os.environ, "GOVERNANCE_STATE_DIR": str(state)})
        _check("warns on a refused close", "ADVISORY" in out.stdout, out.stdout[:200])
        _check("names the refused cycle", "10445" in out.stdout)
        _check("names the blocking findings", "ADV-10445-1" in out.stdout)
        _check("offers rereview_change as the exit", "rereview_change" in out.stdout)
        # The message must name an exit that EXISTS. "Ask an orchestrator to clear
        # the cycle" named one that does not: no MCP tool and no script clears a
        # LIVE owner's cycle — the only reapers are the TTL purge and the 24h
        # auto-resolve, neither of which is an agent action. The real self-service
        # exit is the terminal transition, which releases the lock file (and, the
        # cycle being already scored, leaves no lockless PENDING leak behind).
        _check("names no orchestrator as the exit", "orchestrator" not in out.stdout, out.stdout[:400])
        _check("names the self-service release", "advance_task_state" in out.stdout, out.stdout[:400])
        _check("names the terminal state to use", "cancelled" in out.stdout, out.stdout[:400])
        _check("never blocks (exit 0)", out.returncode == 0, f"rc={out.returncode}")

    # ── A. the gate records and clears the marker (real gate code path) ──
    print("A. the gate marks the lock on a refusal and clears it on CLEAN")
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        repo = _make_repo(home)
        setattr(mcp, "HOME", home)

        lock_state: dict = {"repo_slug": SLUG, "task_id": "refused-close-visible",
                            "session_id": "sess-test", "description": "test change"}
        writes: list[dict] = []
        setattr(mcp, "_read_lock", lambda args=None: dict(lock_state))
        setattr(mcp, "_write_lock", lambda st, args=None: writes.append(dict(st)))
        setattr(mcp, "_record_review", lambda *a, **k: None)  # covered elsewhere
        # Layers 1 & 2 (deterministic refutation + fast-model triage) have their own
        # suites, and Layer 2 would call the LIVE judge configured in the cortex env —
        # which can legitimately lower a synthetic finding. Neutralise both here so
        # this test isolates the WIRING: a critical/high verdict must reach the refusal path
        # and mark the lock.
        setattr(mcp, "_refute_findings", lambda findings, material: [])
        setattr(mcp, "_triage_findings", lambda findings, material, **k: findings)

        lock = {"repo_slug": SLUG, "task_id": "refused-close-visible", "session_id": "sess-test",
                "description": "test change",
                "started_at": datetime.now(timezone.utc).isoformat()}
        cycle = {"id": 999, "outcome_note": "a note"}

        setattr(mcp, "_call_reviewer",
                lambda prompt, author=None, cx=None, **kw: FINDINGS_JSON)
        # Exercise the WHOLE-RANGE path this test documents. Above CLOSE_SPLIT_OWN_LINES (50) the
        # gate re-routes to per-blob coverage and marks REVIEW_INCOMPLETE before the reviewer is
        # called at all, so a fixture whose size drifts past 50 stops testing the refusal this file
        # is named for — it was silently doing exactly that. The split path is a DIFFERENT
        # mechanism and has its own test; raising the threshold HERE states the intent instead of
        # coupling it to a line count that the fixture's own template file can tip over.
        _split_orig = mcp.CLOSE_SPLIT_OWN_LINES
        mcp.CLOSE_SPLIT_OWN_LINES = 10 ** 9
        block = mcp._adversarial_review_gate(lock, cycle)
        _check("a FINDINGS review blocks the close", block is not None)
        marker = (writes[-1] if writes else {}).get("close_refused")
        _check("the lock records close_refused", bool(marker),
               f"writes={writes} block={_block_text(block)[:160] if block else ''}")
        if marker:
            _check("marker names the cycle", marker.get("cycle_id") == 999, str(marker))
            _check("marker names the verdict", str(marker.get("verdict")).upper() == "FINDINGS")
            _check("marker counts blocking findings", marker.get("blocking") == 1, str(marker))
            _check("marker carries the finding ids", "ADV-999-1" in (marker.get("finding_ids") or []))

        writes.clear()
        # pre-seed the marker so CLEARING is genuinely exercised (clearing with no
        # marker correctly writes nothing — that is not a test of anything).
        lock_state["close_refused"] = {"at": "x", "cycle_id": 999, "verdict": "FINDINGS"}
        setattr(mcp, "_call_reviewer",
                lambda prompt, author=None, cx=None, **kw: CLEAN_JSON)
        block2 = mcp._adversarial_review_gate(lock, cycle, force=True)
        _check("a CLEAN review does not block", block2 is None)
        _check("the marker is CLEARED on CLEAN",
               bool(writes) and "close_refused" not in writes[-1], f"writes={writes}")

        # A refused close is a refused close: an UNREACHABLE reviewer holds the lock
        # exactly like a critical/high verdict, so it must be visible too (this path had no
        # marker until this test found it).
        writes.clear()

        def _unreachable(prompt, author=None, cx=None, **kw):
            raise RuntimeError("reviewer unreachable (test)")

        setattr(mcp, "_call_reviewer", _unreachable)
        block3 = mcp._adversarial_review_gate(lock, cycle, force=True)
        _check("an unreachable reviewer does not silently pass the gate", block3 is not None
               or str((writes[-1] if writes else {}).get("close_refused", {})
                      .get("verdict", "")).upper() == "REVIEWER_UNAVAILABLE",
               "the re-route returns None so the bounded per-blob pass can run, so the OUTAGE has "
               "to be visible on the marker instead — otherwise a downed reviewer is "
               "indistinguishable from a wide diff")
        m3 = (writes[-1] if writes else {}).get("close_refused")
        _check("the outage is recorded on the lock too",
               bool(m3) and str(m3.get("verdict")) == "REVIEWER_UNAVAILABLE", f"marker={m3}")

    assert not _F, f"{len(_F)} refused-close check(s) failed: {', '.join(_F)}"


def test_codex_range_timeout_moves_the_next_close_to_exact_bulk_review(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True)
    (repo / "second.py").write_text("VALUE = 2\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "two reviewable paths"], cwd=repo, check=True)
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(mcp, "HOME", tmp_path)
    monkeypatch.setattr(mcp, "GOVERNANCE_STATE_DIR", state)
    monkeypatch.setattr(mcp, "LOOP_DB", tmp_path / "loop-governance.db")
    monkeypatch.setattr(mcp, "_SCHEMA_DONE", set())
    monkeypatch.setattr(mcp, "CLOSE_SPLIT_OWN_LINES", 10**9)
    mcp._db().close()
    cycle = {"id": 975, "outcome_note": "timeout regression"}
    lock = {"repo_path": str(repo), "repo_slug": SLUG, "session_id": "test-sid", "task_id": "test"}
    requests = []

    def reviewer(prompt, **_):
        if "## Bulk review mode" not in prompt:
            requests.append("range")
            raise mcp.CodexReviewTimeout("deadline expired")
        files = json.loads(prompt.partition(f"\n{mcp.REVIEW_MARKER}\n")[2])["files"]
        requests.append("bulk")
        return json.dumps({"files": [{"path": f["path"], "blob_sha": f["blob_sha"],
                                     "verdict": "CLEAN", "findings": []} for f in files]})

    monkeypatch.setattr(mcp, "_call_reviewer", reviewer)
    assert mcp._adversarial_review_gate(lock, cycle, session_repo=repo) is None
    assert lock["close_refused"]["verdict"] == "RANGE_REVIEW_TIMEOUT"
    assert mcp._requires_bulk_review(cycle["id"], None, lock["close_refused"])
    assert mcp._adversarial_review_gate(lock, cycle, session_repo=repo) is None
    block = mcp._review_bulk_gate(lock, cycle, require_full=True, budget_s=240)
    assert block is None, _block_text(block)
    assert requests == ["range", "bulk"]
    assert {"mcp-servers/big.py", "second.py"} <= set(cycle["_bulk_rows"])
    assert mcp._adversarial_review_gate(lock, cycle, force=True, session_repo=repo) is None
    assert requests == ["range", "bulk", "range"]


@pytest.mark.parametrize("changed_ref,when", [
    (ref, when) for ref in ("HEAD", "refs/remotes/origin/main")
    for when in ("before-preparation", "after-preparation", "peer-completes-cache")
] + [("git-failure", "after-preparation"), ("git-failure", "peer-completes-cache")])
@pytest.mark.parametrize("backend", ["codex", "llm"])
def test_bulk_review_does_not_dispatch_when_tested_tip_or_base_moves(tmp_path, monkeypatch,
                                                                   changed_ref, when, backend):
    monkeypatch.setattr(mcp, "HOME", tmp_path)
    monkeypatch.setattr(mcp, "GOVERNANCE_STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(mcp, "LOOP_DB", tmp_path / "loop-governance.db")
    monkeypatch.setattr(mcp, "_SCHEMA_DONE", set())
    monkeypatch.setattr(mcp, "_reviewer_backend", lambda: backend)
    monkeypatch.setattr(mcp, "_reviewer_label", lambda _: "fixture")
    mcp._db().close()
    repo = _make_repo(tmp_path)
    requests = []

    def reviewer(prompt, *_, **_kwargs):
        requests.append(prompt)
        files = json.loads(prompt.partition(f"\n{mcp.REVIEW_MARKER}\n")[2])["files"]
        return json.dumps({"files": [{"path": f["path"], "blob_sha": f["blob_sha"],
                                     "verdict": "CLEAN", "findings": []} for f in files]})

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    monkeypatch.setattr(mcp, "_call_codex_close", reviewer)
    monkeypatch.setattr(mcp, "_call_reviewer", reviewer)
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("add", "-A")
    git("commit", "-qm", "review baseline")
    next_base = git("rev-parse", "HEAD")
    (repo / "revision.py").write_text("VALUE = 1\n")
    git("add", "revision.py")
    git("commit", "-qm", "tested tip")
    lock = {"repo_path": str(repo), "repo_slug": SLUG, "session_id": "test-sid", "task_id": "test"}
    cycle = {"id": 976, "_review_caller_repo": repo}
    # This fixture has no configured tests. Reuse that valid admission only
    # for the range it covered, even if a peer changes one of the refs.
    admission = mcp._focused_review_gate(lock, cycle)
    assert admission is None

    def move_ref():
        if changed_ref == "git-failure":
            real_run = mcp.subprocess.run

            def fail_merge_base(command, *args, **kwargs):
                if "merge-base" in command and "refs/remotes/origin/main" in command:
                    return subprocess.CompletedProcess(command, 128, "", "cannot read commit object")
                return real_run(command, *args, **kwargs)

            monkeypatch.setattr(mcp.subprocess, "run", fail_merge_base)
        elif changed_ref == "HEAD":
            (repo / "revision.py").write_text("VALUE = 2\n")
            git("add", "revision.py")
            git("commit", "-qm", "new untested tip")
        else:
            git("update-ref", changed_ref, next_base)

    if when == "before-preparation":
        move_ref()
    else:
        real_snapshot = mcp._bulk_snapshot

        def snapshot_then_move(*args, **kwargs):
            snapshot = real_snapshot(*args, **kwargs)
            if when == "peer-completes-cache":
                keys = snapshot[0]
                model = mcp.codex_reviewer_label(depth="deep") if backend == "codex" else "peer"
                conn = mcp._db()
                try:
                    conn.executemany(
                        "INSERT INTO bulk_path_reviews (repo_key, path, blob_sha, diff_hash,"
                        " rules_rev, verdict, findings_json, reviewer_model, ts, batch_context, write_id)"
                        " VALUES (?, ?, ?, ?, ?, 'CLEAN', '[]', ?, '', ?, ?)",
                        [(*key, model, json.dumps({path: key[2:4]}), f"peer-{path}")
                         for path, key in keys.items()])
                    conn.commit()
                finally:
                    conn.close()
                if changed_ref == "git-failure":
                    snapshot = real_snapshot(*args, **kwargs)
                    assert set(snapshot[1]) == set(keys) and not snapshot[2]
            move_ref()
            return snapshot

        monkeypatch.setattr(mcp, "_bulk_snapshot", snapshot_then_move)
    block = mcp._review_bulk_gate(lock, cycle, require_full=True, budget_s=240,
                                  rereview=when == "peer-completes-cache")
    assert not requests, "the review sent material for a range that had changed"
    assert "tested review" in _block_text(block), _block_text(block)
    assert "_bulk_coverage" not in cycle


@pytest.mark.parametrize("case", [
    "HEAD", "refs/remotes/origin/main", "budget-remains", "budget-exhausted", "budget-preparation",
    "base-timeout", "base-error", "missing-ref", "unrelated-ref",
])
def test_range_review_respects_the_admitted_refs_and_deadline(tmp_path, monkeypatch, case):
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(mcp, "GOVERNANCE_STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(mcp, "LOOP_DB", tmp_path / "loop-governance.db")
    monkeypatch.setattr(mcp, "_SCHEMA_DONE", set())
    mcp._db().close()
    recorded = []
    monkeypatch.setattr(mcp, "_record_review", lambda *args, **kwargs: recorded.append(args))
    monkeypatch.setattr(mcp, "_clear_close_refused", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mcp, "_reviewer_label", lambda _: "fixture")
    monkeypatch.setattr(mcp, "_review_skip_needed", lambda _: (False, "C"))
    monkeypatch.setattr(mcp, "_repos_with_own_window_work", lambda *args, **kwargs: [])
    monkeypatch.setattr(mcp, "CLOSE_SPLIT_OWN_LINES", 10**9)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    opening = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", opening)
    git("add", "-A")
    git("commit", "-qm", "candidate")
    (repo / "second.py").write_text("VALUE = 2\n")
    git("add", "second.py")
    git("commit", "-qm", "tested tip")
    lock = {"repo_path": str(repo), "repo_slug": SLUG, "session_id": "fixture", "task_id": "fixture",
            "started_at": "2000-01-01T00:00:00Z", "head_at_start": opening}
    cycle = {"id": 977}
    budget_test = case.startswith("budget")
    git_waits = []
    if case in {"missing-ref", "unrelated-ref"}:
        if case == "missing-ref":
            git("update-ref", "-d", "refs/remotes/origin/main")
        else:
            unrelated = git("commit-tree", "HEAD^{tree}", "-m", "unrelated history")
            git("update-ref", "refs/remotes/origin/main", unrelated)
        block = mcp._focused_review_gate(lock, cycle)
        assert "origin/main has no usable review base" in _block_text(block)
        assert "_focused_review_range" not in cycle and not recorded
        return
    if case.startswith("base-"):
        real_run = mcp.subprocess.run

        def fail_merge_base(command, *args, **kwargs):
            if "merge-base" in command and any(arg.endswith("origin/main") for arg in command):
                if case == "base-timeout":
                    raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                return subprocess.CompletedProcess(command, 128, "", "cannot read commit object")
            return real_run(command, *args, **kwargs)

        monkeypatch.setattr(mcp.subprocess, "run", fail_merge_base)
        monkeypatch.setattr(mcp, "_call_reviewer", lambda *a, **k: pytest.fail("unverified base"))
        block = mcp._focused_review_gate(lock, cycle)
        assert "cannot start code review" in _block_text(block).lower()
        assert "_focused_review_range" not in cycle and not recorded
        return
    if budget_test:
        clock = [100.0]
        monkeypatch.setattr(mcp.time, "monotonic", lambda: clock[0])
        real_run = mcp.subprocess.run
        cycle["_review_deadline"] = 110.0

        def preflight(*args, **kwargs):
            command = args[0]
            if "review-gate" in command:
                clock[0] += 10 if case == "budget-exhausted" else 8
                return subprocess.CompletedProcess(command, 0)
            if case == "budget-preparation" and "log" in command and "--format=%H" in command:
                git_waits.append(kwargs["timeout"])
                clock[0] += kwargs["timeout"]
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return real_run(*args, **kwargs)

        monkeypatch.setattr(mcp.subprocess, "run", preflight)
    assert mcp._focused_review_gate(lock, cycle) is None
    calls = []

    def reviewer(*args, **kwargs):
        calls.append(kwargs.get("timeout"))
        if case == "HEAD":
            git("commit", "--allow-empty", "-qm", "new untested tip")
        elif case == "refs/remotes/origin/main":
            git("update-ref", case, "HEAD^")
        return CLEAN_JSON

    monkeypatch.setattr(mcp, "_call_reviewer", reviewer)
    block = mcp._adversarial_review_gate(lock, cycle, force=True)
    if case == "budget-remains":
        assert calls == [2.0]
        assert block is None and recorded
        return
    if case in {"budget-exhausted", "budget-preparation"}:
        assert not calls and not recorded
        if case == "budget-preparation":
            assert git_waits == [2.0]
        assert "review window" in _block_text(block)
        return
    assert len(calls) == 1
    assert "tested review range changed" in _block_text(block).lower()
    assert not recorded
    reason = mcp._write_review_receipt(state=lock, focused_range=cycle["_focused_review_range"])
    assert reason and "tested review range changed" in reason.lower()
    assert not list(mcp.GOVERNANCE_STATE_DIR.glob(".reviewed-*.json"))


@pytest.mark.parametrize("late_change", ["deadline", "dirty", "caller"])
def test_focused_only_receipt_rechecks_checkout_before_publication(tmp_path, monkeypatch, late_change):
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(mcp, "GOVERNANCE_STATE_DIR", tmp_path / "receipts")
    monkeypatch.setattr(mcp, "_receipt_blobs", lambda *a, **k: {})

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    base = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", base)
    git("add", "-A")
    git("commit", "-qm", "tested change")
    head = git("rev-parse", "HEAD")
    clock = [100.0]
    caller = [repo]
    monkeypatch.setattr(mcp, "_session_repo_path", lambda *_: caller[0])
    monkeypatch.setattr(mcp.time, "monotonic", lambda: clock[0])
    write_text = Path.write_text

    def slow_write(path, payload, *args, **kwargs):
        written = write_text(path, payload, *args, **kwargs)
        if path.parent == mcp.GOVERNANCE_STATE_DIR:
            if late_change == "deadline":
                clock[0] = 102.0
            elif late_change == "dirty":
                write_text(repo / "unreviewed.txt", "uncommitted edit")
            else:
                caller[0] = tmp_path
        return written

    monkeypatch.setattr(Path, "write_text", slow_write)
    lock = {"repo_path": str(repo), "repo_slug": SLUG}
    reason = mcp._write_review_receipt(state=lock, focused_range=(base, head), deadline=101.0)
    expected = {"deadline": "window was exhausted", "dirty": "uncommitted changes",
                "caller": "different checkout"}
    assert reason and expected[late_change] in reason
    assert not list(mcp.GOVERNANCE_STATE_DIR.iterdir())


def test_interleaved_receipt_writers_publish_only_their_own_payload(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    state = tmp_path / "receipts"
    monkeypatch.setattr(mcp, "GOVERNANCE_STATE_DIR", state)
    monkeypatch.setattr(mcp, "_receipt_blobs", lambda *a, **k: {})

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    base = git("rev-parse", "HEAD")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", base)
    (repo / "change.txt").write_text("reviewed file")
    git("add", "-A")
    git("commit", "-qm", "reviewed change")
    head = git("rev-parse", "HEAD")
    lock = {"repo_path": str(repo), "repo_slug": SLUG}
    checkout = {"repo_path": str(repo)}
    replace = Path.replace
    published = []
    entered = False

    def interleave(path, target):
        nonlocal entered
        if path.parent == state and not entered:
            entered = True
            assert mcp._write_review_receipt(2, checkout, state=lock, focused_range=(base, head)) is None
        result = replace(path, target)
        if path.parent == state:
            published.append(json.loads(target.read_text())["cycle_id"])
        return result

    monkeypatch.setattr(Path, "replace", interleave)
    assert mcp._write_review_receipt(1, checkout, state=lock, focused_range=(base, head)) is None
    assert published == [2, 1]
    assert [path.suffix for path in state.iterdir()] == [".json"]


@pytest.mark.parametrize(("remote", "branch"), [("origin", "master"), ("upstream", "trunk")])
def test_review_and_receipt_share_non_main_published_base(tmp_path, monkeypatch, remote, branch):
    repo = _make_repo(tmp_path)
    state = tmp_path / "state"
    monkeypatch.setattr(mcp, "GOVERNANCE_STATE_DIR", state)
    monkeypatch.setattr(mcp, "_receipt_blobs", lambda *args, **kwargs: {})
    monkeypatch.setenv("FLEET_PUSH_REMOTE", remote)
    monkeypatch.setenv("STEADFASTE_STATE_DIR", str(state))

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    base = git("rev-parse", "HEAD")
    if remote != "origin":
        git("remote", "rename", "origin", remote)
    git("update-ref", f"refs/remotes/{remote}/{branch}", base)
    git("symbolic-ref", f"refs/remotes/{remote}/HEAD", f"refs/remotes/{remote}/{branch}")
    git("add", "-A")
    git("commit", "-qm", "candidate")
    tip = git("rev-parse", "HEAD")
    lock = {"repo_path": str(repo), "repo_slug": SLUG}
    args = {"repo_path": str(repo)}
    cycle = {}
    assert mcp._focused_review_gate(lock, cycle) is None
    assert cycle["_focused_review_range"] == (base, tip)
    assert mcp._write_review_receipt(1, args, state=lock,
                                     focused_range=cycle["_focused_review_range"]) is None
    receipt, = state.glob(".reviewed-*.json")
    assert json.loads(receipt.read_text())["base_sha"] == base


def test_review_base_rejects_stale_advertised_branch_without_crediting_receipt(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-qb", "master", str(remote)], check=True)
    state = tmp_path / "receipts"
    monkeypatch.setattr(mcp, "GOVERNANCE_STATE_DIR", state)

    def git(*args, directory=repo):
        return subprocess.check_output(["git", *args], cwd=directory, text=True).strip()

    base = git("rev-parse", "HEAD")
    git("remote", "set-url", "origin", str(remote))
    git("push", "-q", "origin", "HEAD:refs/heads/master")
    git("fetch", "-q", "origin")
    assert git("rev-parse", "refs/remotes/origin/master") == base
    git("add", "-A")
    git("commit", "-qm", "remote advance")
    advanced = git("rev-parse", "HEAD")
    git("push", "-q", "origin", "HEAD:refs/heads/temporary")
    git("update-ref", "refs/heads/master", advanced, directory=remote)
    lock = {"repo_path": str(repo), "repo_slug": SLUG}
    cycle = {}
    result = mcp._focused_review_gate(lock, cycle)
    assert "origin/master is missing or stale" in _block_text(result)
    assert "_focused_review_range" not in cycle
    assert not list(state.glob(".reviewed-*.json"))
    git("fetch", "-q", "origin")
    assert mcp._push_base(repo, prefer_main=True) == advanced


def test_review_base_uses_the_advertised_sha_when_tracking_changes(tmp_path):
    repo = _make_repo(tmp_path)
    from fleet_lib.review_patch import published_review_base

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    base = git("rev-parse", "HEAD")
    git("add", "-A")
    git("commit", "-qm", "candidate")
    tip = git("rev-parse", "HEAD")
    tracking = "refs/remotes/origin/main"
    git("update-ref", tracking, base)

    def interleave(*args, **kwargs):
        if args == ("remote", "get-url", "origin"):
            return "fixture-remote"
        if args[:3] == ("ls-remote", "--symref", "origin"):
            return f"{base}\trefs/heads/main"
        if args == ("rev-parse", "--verify", "--quiet", tracking + "^{commit}"):
            verified = git(*args)
            git("update-ref", tracking, tip)
            return verified
        return git(*args)

    assert published_review_base("origin", tip, interleave) == base
    assert git("rev-parse", tracking) == tip


@pytest.mark.parametrize("rewrite_opening", [False, True], ids=["narrow-window", "rewritten-opening"])
@pytest.mark.parametrize("late_edit", [False, True])
def test_prior_unpushed_commits_require_exact_push_range_coverage(tmp_path, monkeypatch, rewrite_opening, late_edit):
    if rewrite_opening:
        monkeypatch.setenv("GIT_COMMITTER_DATE", "2024-01-01T00:00:00Z")
    repo = _make_repo(tmp_path)
    monkeypatch.setattr(mcp, "LOOP_DB", tmp_path / "loop-governance.db")
    monkeypatch.setattr(mcp, "_SCHEMA_DONE", set())
    monkeypatch.setattr(mcp, "GOVERNANCE_STATE_DIR", tmp_path / "receipts")
    monkeypatch.setattr(mcp, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mcp, "_reviewer_label", lambda _: "fixture")
    monkeypatch.setattr(mcp, "_review_skip_needed", lambda _: (True, "A0"))
    mcp._db().close()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    (repo / "mcp-servers/big.py").unlink()
    push_base = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", push_base)
    abandoned_opening = None
    if rewrite_opening:
        git("commit", "--allow-empty", "-qm", "opening commit before history rewrite")
        abandoned_opening = git("rev-parse", "HEAD")
        git("reset", "--hard", push_base)
    (repo / "old.txt").write_text("an earlier unpushed change\n")
    git("add", "-A")
    if not rewrite_opening:
        monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-01T00:00:00Z")
    git("commit", "-qm", "earlier work")
    window_base = git("rev-parse", "HEAD")
    (repo / "new.txt").write_text("the current cycle change\n")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2024-01-01T00:00:00Z")
    git("add", "new.txt")
    git("commit", "-qm", "current work")
    head = git("rev-parse", "HEAD")
    lock = {"repo_path": str(repo), "repo_slug": SLUG, "session_id": "fixture",
            "task_id": "fixture", "started_at": "2022-01-01T00:00:00Z",
            "head_at_start": abandoned_opening}
    cycle = {"id": 978, "_review_caller_repo": repo}
    monkeypatch.setattr(mcp, "_session_repo_path", lambda *_: repo)
    assert mcp._review_window_base(repo, lock) == ("HEAD" if rewrite_opening else window_base)
    assert window_base != push_base
    assert mcp._focused_review_gate(lock, cycle) is None
    received = []
    marker = {}

    def refuse(cycle_id, verdict, _findings, _lock):
        marker.update(cycle_id=cycle_id, verdict=verdict)

    def reviewer(prompt, **_kwargs):
        files = json.loads(prompt.partition(f"\n{mcp.REVIEW_MARKER}\n")[2])["files"]
        received.append({f["path"]: f["blob_sha"] for f in files})
        return json.dumps({"files": [{"path": f["path"], "blob_sha": f["blob_sha"],
                                     "verdict": "CLEAN", "findings": []} for f in files]})

    monkeypatch.setattr(mcp, "_call_reviewer", reviewer)
    monkeypatch.setattr(mcp, "_mark_close_refused", refuse)
    assert mcp._adversarial_review_gate(lock, cycle, session_repo=repo) is None
    assert marker.get("verdict") == "REVIEW_INCOMPLETE"
    assert not list(mcp.GOVERNANCE_STATE_DIR.glob(".reviewed-*.json"))
    assert mcp._review_bulk_gate(lock, cycle, require_full=mcp._requires_bulk_review(978, None, marker),
                                budget_s=240) is None
    assert len(received) == 1 and {"old.txt", "new.txt"} <= received[0].keys()
    if late_edit:
        render = mcp._bulk_file

        def edit_while_rendering(*args, **kwargs):
            result = render(*args, **kwargs)
            (repo / "new.txt").write_text("uncommitted edit during receipt revalidation\n")
            return result

        monkeypatch.setattr(mcp, "_bulk_file", edit_while_rendering)
    reason = mcp._write_review_receipt(state=lock, bulk_coverage=cycle["_bulk_coverage"],
                                       focused_range=(push_base, head))
    if late_edit:
        assert reason and "uncommitted changes" in reason
        assert not list(mcp.GOVERNANCE_STATE_DIR.glob(".reviewed-*.json"))
        return
    assert reason is None
    receipt, = mcp.GOVERNANCE_STATE_DIR.glob(".reviewed-*.json")
    assert json.loads(receipt.read_text())["reviewed_blobs"] == received[0]


def test_tests_do_not_pollute_the_production_log() -> None:
    """Running the gate under test must not append to the governance audit log.

    Premise, checked rather than assumed (adversarial finding ADV-10463-1 asked this
    point directly): loop-gov-mcp.py builds its RotatingFileHandler AT IMPORT TIME
    over (FLEET_DEPLOY_HOME or Path.home()/".steadfaste-fleet")/logs/loop-governance.log.
    Patching mcp.HOME afterwards redirects where the gate looks for the REPO, not where
    it logs — so the production log is the correct file to assert on.

    But a premise is not a test. DIRECTION 1 proves the handler really does reach the
    production log: with the logger's level restored, the gate writes to it even while
    mcp.HOME is patched to a temp dir. Only then does DIRECTION 2 mean anything: with
    the silencing on, the same run appends nothing. If the reviewer's concern were
    true, DIRECTION 1 would fail and this test would fail with it.
    """
    log_path = (Path(os.environ.get("FLEET_DEPLOY_HOME") or (Path.home() / ".steadfaste-fleet"))
                / "logs" / "loop-governance.log")

    def _run_gate() -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _make_repo(home)
            setattr(mcp, "HOME", home)      # repo lookup only — see docstring
            lock_state: dict = {"repo_slug": SLUG, "task_id": "t", "session_id": "s"}
            setattr(mcp, "_read_lock", lambda args=None: dict(lock_state))
            setattr(mcp, "_write_lock", lambda st, args=None: None)
            setattr(mcp, "_record_review", lambda *a, **k: None)
            setattr(mcp, "_refute_findings", lambda findings, material: [])
            setattr(mcp, "_triage_findings", lambda findings, material, **k: findings)
            setattr(mcp, "_call_reviewer",
                    lambda prompt, author=None, cx=None, **kw: FINDINGS_JSON)
            lock = {"repo_slug": SLUG, "task_id": "t", "session_id": "s", "description": "d",
                    "started_at": datetime.now(timezone.utc).isoformat()}
            mcp._adversarial_review_gate(lock, {"id": 999, "outcome_note": "a note"})

    # DIRECTION 1 — control, and it writes NOTHING (writing to prove a file is not
    # written to would be self-defeating):
    #   (a) the gate's logger really has a handler BOUND to the production log;
    #   (b) with the level restored, this code path really does emit records.
    # Together they prove DIRECTION 2 is not vacuous. If patching mcp.HOME redirected
    # the gate's logging, (a) would fail — that is ADV-10463-1's concern, settled by
    # measurement rather than by argument.
    file_handler = None
    for h in list(_gate_log.handlers):
        base = getattr(h, "baseFilename", "")
        if base and Path(base).resolve() == log_path.resolve():
            file_handler = h
            break
    assert file_handler is not None, (
        f"CONTROL FAILED: no handler on the gate logger is bound to {log_path} "
        f"(handlers={[getattr(h, 'baseFilename', str(h)) for h in _gate_log.handlers]}) — "
        "then an assertion that the file does not grow while silenced would be vacuous"
    )

    seen: list[str] = []

    class _Counter(_logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    _gate_log.removeHandler(file_handler)          # detach so the control writes no file
    counter = _Counter()
    _gate_log.addHandler(counter)
    _gate_log.setLevel(_logging.DEBUG)
    try:
        _run_gate()
    finally:
        _gate_log.removeHandler(counter)
        _gate_log.addHandler(file_handler)         # re-attach for DIRECTION 2
        _gate_log.setLevel(_logging.CRITICAL + 1)
    assert seen, ("CONTROL FAILED: the gate emitted no records even unsilenced, so there "
                  "is nothing for the silencing to suppress")
    print(f"  PASS  control: handler bound to the real log; {len(seen)} record(s) emitted "
          f"when unsilenced (none written to the file)")

    # DIRECTION 2 — the guarantee: silenced, the same run injects NO fabricated cycle.
    #
    # Measured by CONTENT, not by byte size. A size-equality assertion is racy: another
    # process (a cron, a deploy, another agent) may legitimately append to the audit trail
    # during this window, and on 2026-10-02 that turned a concurrent write into a failure
    # of THIS test — a false report about the thing it claims to measure. What matters is
    # that no FABRICATED cycle (the ids/strings these tests use) reaches the log.
    before2 = log_path.stat().st_size
    _run_gate()
    after2 = log_path.stat().st_size
    appended = b""
    if after2 > before2:
        with open(log_path, "rb") as fh:
            fh.seek(before2)
            appended = fh.read()
    text = appended.decode(errors="ignore")
    markers = ("cycle 999", "cycle 1 ", "cycle 1\n", "sess-test",
               "refused-close-visible", "reviewer unreachable (test)", "test change")
    hit = [m for m in markers if m in text]
    assert not hit, (
        f"this test injected fabricated cycle(s) into the production governance log "
        f"({log_path}): {hit} found in the {after2 - before2} bytes appended — silence the "
        f"gate logger; the audit trail must only hold real cycles"
    )
    if after2 > before2:
        print(f"  PASS  silenced: 0 fabricated lines (another process appended "
              f"{after2 - before2} bytes meanwhile, none of them test traffic)")
    else:
        print(f"  PASS  silenced, the same run appended 0 bytes ({after2} bytes unchanged)")


if __name__ == "__main__":
    test_refused_close_visible()
    test_tests_do_not_pollute_the_production_log()
    print("\n✅ refused-close visibility checks passed")
    sys.exit(0)
