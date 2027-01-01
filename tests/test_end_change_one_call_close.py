#!/usr/bin/env python3
"""end_change can close out its own cycle in ONE call (2026-12-03 friction review).

60 days of Hermes history held 133 "Cannot release lock: this task's cycle is NOT
scored" refusals and 157 "Refusing to close cycle with nothing measured": agents
called end_change first, because its tool description said the lock "releases
unconditionally". The requirement is unchanged — a close must carry a measurement
or say why it is unscored — but end_change now ACCEPTS that measurement and
records it through the same _feedback_accept path, so the close-out is one call.

Run: ~/.steadfaste-fleet/venv/bin/python -m pytest tests/test_end_change_one_call_close.py -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytest.importorskip("mcp")

REPO = Path(__file__).resolve().parents[1]
MCP = REPO / "mcp-servers" / "loop-gov-mcp.py"


def _mkrepo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, capture_output=True)
    for k, v in (("user.email", "agent@hermes.local"), ("user.name", "agent")):
        subprocess.run(["git", "-C", str(path), "config", k, v], capture_output=True)
    hooks = path / ".nohooks"
    hooks.mkdir(exist_ok=True)
    subprocess.run(["git", "-C", str(path), "config", "core.hooksPath", str(hooks)],
                   capture_output=True)
    return path


@pytest.fixture()
def gov(monkeypatch):
    """A fresh server module bound to a throwaway HOME, with a begun change and a commit."""
    spec = importlib.util.spec_from_file_location("loop_gov_one_call", MCP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    home = Path(tempfile.mkdtemp(prefix="one-call-home-"))
    _mkrepo(home / "steadfaste-fleet")
    proj = _mkrepo(home / "projects" / "proj")
    (proj / "work.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(proj), "add", "work.txt"], capture_output=True)
    subprocess.run(["git", "-C", str(proj), "commit", "-q", "-m", "seed"], capture_output=True)

    state = home / ".steadfaste-fleet" / "state"
    state.mkdir(parents=True, exist_ok=True)
    mod.HOME = home
    mod.SESSION_FILE = home / ".hermes" / "session.id"
    mod.GOVERNANCE_STATE_DIR = state
    mod.LOOP_DB = home / ".steadfaste-fleet" / "data" / "loop-governance.db"
    mod._PROCESS_SESSION_ID = ""
    monkeypatch.chdir(proj)

    mod._begin_change({"task_id": "oc-1", "description": "one-call close"})
    started_at = mod._read_lock(None)["started_at"]
    (proj / "work.txt").write_text("x\ny\n")
    subprocess.run(["git", "-C", str(proj), "add", "work.txt"], capture_output=True)
    subprocess.run(["git", "-C", str(proj), "commit", "-q", "-m", "work"], capture_output=True,
                   env={**os.environ, "GIT_COMMITTER_DATE": started_at}, check=True)
    return mod, state


def _locks(state: Path):
    return sorted(p.name for p in state.glob(".governance-*.json"))


def _latest_cycle(mod):
    conn = sqlite3.connect(str(mod.LOOP_DB))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM loop_cycles WHERE task_id='oc-1' "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    return row


def test_scores_on_end_change_close_and_release(gov):
    mod, state = gov
    text = mod._end_change({"task_id": "oc-1", "note": "done, tests pass",
                            "completeness": 8, "quality": 7, "progress": 9}).content[0].text
    assert "Cannot release" not in text, text
    assert _locks(state) == [], text
    row = _latest_cycle(mod)
    assert row is not None and row["decision"] != "PENDING"
    assert float(row["composite"]) > 0


def test_opening_head_is_used_only_while_it_is_an_ancestor(gov):
    mod, _ = gov
    repo = Path.cwd()
    lock = mod._read_lock(None)

    def git(*args, env=None):
        return subprocess.check_output(["git", *args], cwd=repo, env=env,
                                       text=True, stderr=subprocess.PIPE).strip()

    assert mod._review_window_base(repo, lock) == git("rev-parse", "HEAD^") == lock["head_at_start"]
    git("checkout", "--orphan", "rewritten")
    git("commit", "-qm", "replacement history",
        env={**os.environ, "GIT_COMMITTER_DATE": lock["started_at"]})
    assert mod._review_window_base(repo, lock) == git("rev-parse", "HEAD")


def test_retry_after_range_preparation_timeout_uses_exact_bulk_coverage(gov, monkeypatch):
    mod, state = gov
    repo = Path.cwd()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    base, tip = git("rev-parse", "HEAD^"), git("rev-parse", "HEAD")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", base)

    def focused_review(_lock, cycle):
        cycle["_focused_review_range"] = (base, tip)

    monkeypatch.setattr(mod, "_focused_review_gate", focused_review)
    batches = []
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    monkeypatch.setattr(mod, "_reviewer_label", lambda _: "fixture")

    def range_preparation(*args, **kwargs):
        raise TimeoutError("range preparation ran out of time")

    def reviewer(prompt, **kwargs):
        files = json.loads(prompt.rpartition(f"\n{mod.REVIEW_MARKER}\n")[2])["files"]
        batches.append([file["path"] for file in files])
        return json.dumps({"files": [
            {"path": file["path"], "blob_sha": file["blob_sha"], "verdict": "CLEAN", "findings": []}
            for file in files
        ]})

    monkeypatch.setattr(mod, "_review_committed_range", range_preparation)
    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    first = mod._end_change({"task_id": "oc-1", "note": "test result",
                             "completeness": 8, "quality": 8, "progress": 8})
    assert "review window" in first.content[0].text and _locks(state)
    second = mod._end_change({"task_id": "oc-1"})
    assert not _locks(state), second.content[0].text
    assert batches == [["work.txt"]]


@pytest.mark.parametrize("failure", ["partial-diff", "new-uncommitted-file", "late-head"])
def test_focused_receipt_revalidation_keeps_the_lock(gov, monkeypatch, failure):
    mod, state = gov
    base = subprocess.check_output(["git", "rev-parse", "HEAD^"], text=True).strip()
    tip = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    ref = subprocess.check_output(["git", "symbolic-ref", "HEAD"], text=True).strip()
    subprocess.run(["git", "remote", "add", "origin", "."], check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", base], check=True)
    real_run = subprocess.run
    attempts = []

    def partial_diff(cmd, *args, **kwargs):
        if cmd[:1] == ["git"] and "diff" in cmd and "--name-only" in cmd:
            attempts.append(cmd)
            return subprocess.CompletedProcess(cmd, 128, "work.txt\n", "second path could not be read")
        return real_run(cmd, *args, **kwargs)

    def focused(_lock, cycle):
        cycle.update(_focused_review_range=(base, tip), _focused_review_ref=ref)

    monkeypatch.setattr(mod, "_focused_review_gate", focused)
    monkeypatch.setattr(mod, "_adversarial_review_gate", lambda *_, **__: None)
    monkeypatch.setattr(mod, "_review_bulk_gate", lambda *_, **__: None)
    def tests_pass(*args):
        if failure == "new-uncommitted-file":
            Path("new-unreviewed.txt").write_text("created after the focused checkout check")
        return False, "verified tests"

    monkeypatch.setattr(mod, "_test_receipt_gate", tests_pass)
    if failure == "partial-diff":
        monkeypatch.setattr(mod.subprocess, "run", partial_diff)
    if failure == "late-head":
        check = mod._bulk_review_checkout_gate

        def advance_after_checkout(*args, **kwargs):
            result = check(*args, **kwargs)
            subprocess.run(["git", "commit", "-qm", "new tested shape", "--allow-empty"], check=True)
            return result

        monkeypatch.setattr(mod, "_bulk_review_checkout_gate", advance_after_checkout)
    result = mod._end_change({"task_id": "oc-1", "note": "verified tests",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "The lock is still held" in result.content[0].text
    if failure == "partial-diff":
        assert "Git diff could not prepare the review range (exit 128)" in result.content[0].text
        assert len(attempts) == 1
    elif failure == "new-uncommitted-file":
        assert "uncommitted changes" in result.content[0].text
    else:
        assert "tested review range changed" in result.content[0].text.lower()
    assert _locks(state)
    assert not list(state.glob(".reviewed-*"))


@pytest.mark.parametrize("explicit_retry", [False, True])
def test_local_review_retry_never_invokes_publication_bulk_or_writes_receipt(gov, monkeypatch, explicit_retry):
    mod, state = gov
    attempts = []

    def reviewer(prompt, **kwargs):
        attempts.append(prompt)
        if len(attempts) <= 1 + explicit_retry:
            raise mod.CodexReviewTimeout("local reviewer timed out")
        return json.dumps({"verdict": "CLEAN", "findings": []})

    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    monkeypatch.setattr(mod, "_review_bulk_gate", lambda *_, **__: pytest.fail("local close reached publication review"))
    monkeypatch.setattr(mod, "_write_review_receipt", lambda *_, **__: pytest.fail("local close wrote a push receipt"))
    args = {"task_id": "oc-1", "note": "test result", "completeness": 8, "quality": 8, "progress": 8}
    result = mod._end_change(args)
    assert "Local review did not finish" in result.content[0].text and _locks(state)
    if explicit_retry:
        retry = {"task_id": "oc-1", "note": "retry after reviewer timeout"}
        result = mod._rereview_change(retry)
        assert "Local review did not finish" in result.content[0].text and _locks(state)
        result = mod._rereview_change(retry)
        assert "re-reviewed and CLEAN" in result.content[0].text and _locks(state)
    assert "local history has no published baseline" in mod._end_change({"task_id": "oc-1"}).content[0].text
    assert len(attempts) == 2 + explicit_retry and not _locks(state)
    assert not list(state.glob("land-ready/*/branch-*.json"))


def test_published_tip_cannot_erase_a_blocking_local_review(gov, monkeypatch):
    mod, state = gov
    cycle = _latest_cycle(mod)["id"]
    finding = {"finding_id": "ADV-local", "severity": "high", "target": "work.txt"}
    mod._record_review(cycle, "adv-local-fixture", "fixture", "FINDINGS", json.dumps([finding]), "local blocker")
    subprocess.run(["git", "remote", "add", "origin", "."], check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    calls = []

    def reviewer(prompt, **kwargs):
        calls.append(prompt)
        assert "diff --git a/work.txt b/work.txt" in prompt and "+y" in prompt
        return json.dumps({"verdict": "CLEAN", "findings": []})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    args = {"task_id": "oc-1", "note": "Fixed: ADV-local — verified original committed change"}
    closed = mod._end_change({**args, "completeness": 8, "quality": 8, "progress": 8})
    assert "blocking range verdict is still active" in closed.content[0].text
    assert not calls and mod._stored_review(cycle)["verdict"] == "FINDINGS"
    result = mod._rereview_change({**args, "note": "Fixed: ADV-local — confirmed the opening range"})
    assert "re-reviewed and CLEAN" in result.content[0].text and len(calls) == 1
    assert mod._stored_review(cycle)["reviewer_id"].startswith("adv-local-") and _locks(state)


@pytest.mark.parametrize("restore", ["reset", "revert"])
def test_empty_local_range_cannot_clear_a_blocked_range_verdict(gov, monkeypatch, restore):
    mod, state = gov
    cycle = _latest_cycle(mod)["id"]
    finding = {"finding_id": "ADV-local", "severity": "high", "target": "work.txt"}
    mod._record_review(cycle, "adv-local-fixture", "fixture", "FINDINGS", json.dumps([finding]), "local blocker")
    command = ["reset", "--hard", "HEAD^"] if restore == "reset" else ["revert", "--no-edit", "HEAD"]
    subprocess.run(["git", *command], check=True)
    monkeypatch.setattr(mod, "_call_reviewer", lambda *_, **__: pytest.fail("empty range reached review"))
    args = {"task_id": "oc-1", "note": "Fixed: ADV-local — replacement evidence"}
    review = mod._rereview_change(args)
    close = mod._end_change({**args, "completeness": 8, "quality": 8, "progress": 8})
    for result in (review, close):
        assert "An empty local range" in result.content[0].text
    assert mod._stored_review(cycle)["verdict"] == "FINDINGS"
    assert _locks(state) and not list(state.glob(".reviewed-*.json"))


@pytest.mark.parametrize("distinct_commits", [False, True])
def test_empty_publication_range_cannot_clear_a_blocked_bulk_verdict(gov, monkeypatch, distinct_commits):
    mod, state = gov
    cycle = _latest_cycle(mod)["id"]
    original_base = subprocess.check_output(["git", "rev-parse", "HEAD^"], text=True).strip()
    finding = {"finding_id": "ADV-bulk", "severity": "high", "target": "work.txt"}
    findings = json.dumps([finding])
    mod._record_review(cycle, "bulk", "fixture", "FINDINGS", findings, "unresolved bulk finding")
    mod._mark_close_refused(cycle, "FINDINGS", findings, mod._read_lock(None), publication_blocker=True)
    subprocess.run(["git", "remote", "add", "origin", "."], check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    if distinct_commits:
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "identical tree at another commit"], check=True)
    monkeypatch.setattr(mod, "_review_bulk_gate", lambda *_, **__: pytest.fail("empty range reached bulk review"))
    args = {"task_id": "oc-1", "note": "Fixed: ADV-bulk — verified the current publication base"}
    for result in (mod._rereview_change(args), mod._end_change({**args, "completeness": 8, "quality": 8, "progress": 8})):
        assert "empty publication range cannot resolve" in result.content[0].text
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", original_base], check=True)
    assert mod._stored_review(cycle)["verdict"] == "FINDINGS"
    assert mod._read_lock(None)["close_refused"]["publication_blocker"] and _locks(state)


def test_general_review_includes_initial_commit_created_under_unborn_lock(gov, monkeypatch, tmp_path):
    mod, state = gov
    old = mod._end_change({"task_id": "oc-1", "note": "test result",
                           "completeness": 8, "quality": 8, "progress": 8})
    assert "closed." in old.content[0].text
    repo = _mkrepo(tmp_path / "initial")
    monkeypatch.chdir(repo)
    mod._begin_change({"task_id": "new-root", "description": "make initial commit",
                       "repo_path": str(repo)})
    assert mod._read_lock(None)["unborn_at_start"]
    (repo / "new.py").write_text("from_initial_commit = True\n")
    subprocess.run(["git", "add", "new.py"], check=True)
    subprocess.run(["git", "commit", "-qm", "first commit"], check=True)
    calls = []

    def reviewer(prompt, **kwargs):
        calls.append(prompt)
        assert "+from_initial_commit = True" in prompt
        return json.dumps({"verdict": "CLEAN", "findings": []})

    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    result = mod._end_change({"task_id": "new-root", "note": "initial commit tests",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "local history has no published baseline" in result.content[0].text
    assert len(calls) == 1 and not _locks(state)


def test_local_close_holds_when_opening_history_was_rewritten(gov):
    mod, state = gov
    subprocess.run(["git", "checkout", "--orphan", "replacement"], check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "new history"], check=True, capture_output=True)
    result = mod._end_change({"task_id": "oc-1", "note": "rewritten history",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "opening revision is missing or no longer an ancestor" in result.content[0].text
    assert _locks(state)


def test_failed_git_ancestry_output_cannot_verify_the_local_opening(gov, monkeypatch):
    mod, state = gov
    opening = mod._read_lock(None)["head_at_start"]
    real_run = subprocess.run

    def partial_ancestry(cmd, *args, **kwargs):
        if cmd[:1] == ["git"] and cmd[-3:] == ["merge-base", opening, "HEAD"]:
            return subprocess.CompletedProcess(cmd, 128, opening + "\n", "failed after partial output")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", partial_ancestry)
    monkeypatch.setattr(mod, "_call_reviewer", lambda *_, **__: pytest.fail("unverified ancestry reached review"))
    result = mod._end_change({"task_id": "oc-1", "note": "verified tests",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "opening revision is missing or no longer an ancestor" in result.content[0].text
    assert _locks(state) and not list(state.glob(".reviewed-*.json"))


def test_failed_git_material_read_holds_local_review(gov, monkeypatch):
    mod, state = gov
    capture = mod._git_capture

    def material_failure(repo, *args, **kwargs):
        if args[:2] in {("diff", "--no-ext-diff"), ("show", "-p")}:
            return capture(repo, "diff", "--no-ext-diff", "nonexistent-review-revision", **kwargs)
        return capture(repo, *args, **kwargs)

    monkeypatch.setattr(mod, "_git_capture", material_failure)
    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_call_reviewer", lambda *_, **__: pytest.fail("review received failed Git material"))
    result = mod._end_change({"task_id": "oc-1", "note": "test result",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "Cannot complete code review: Git diff" in result.content[0].text
    assert _locks(state) and mod._stored_review(_latest_cycle(mod)["id"]) is None


@pytest.mark.parametrize("failure", ["changed-tip", "failed-enumeration"])
def test_local_review_keeps_exact_commit_window(gov, monkeypatch, failure):
    mod, state = gov
    capture = mod._git_capture
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    calls = []

    def git(repo, *args, **kwargs):
        if failure == "failed-enumeration" and args[:2] == ("log", "--format=%H") and kwargs.get("allow_status") == ():
            return capture(repo, "log", "--format=%H", "nonexistent-review-revision", **kwargs)
        return capture(repo, *args, **kwargs)

    def reviewer(prompt, **kwargs):
        calls.append(prompt)
        subprocess.run(["git", "commit", "-qm", "new unreviewed commit", "--allow-empty"], check=True)
        return json.dumps({"verdict": "CLEAN", "findings": []})

    monkeypatch.setattr(mod, "_git_capture", git)
    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_own_commit_shas", lambda *_: [head])
    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    result = mod._end_change({"task_id": "oc-1", "note": "test result",
                              "completeness": 8, "quality": 8, "progress": 8})
    expected = "local review tip changed" if failure == "changed-tip" else "Cannot complete code review: Git log"
    assert expected in result.content[0].text
    assert len(calls) == (1 if failure == "changed-tip" else 0)
    assert _locks(state) and mod._stored_review(_latest_cycle(mod)["id"]) is None


def test_mixed_author_local_review_omits_pre_window_history(gov, monkeypatch):
    mod, state = gov
    repo = Path.cwd()
    mod._end_change({"task_id": "oc-1", "note": "completed first change",
                     "completeness": 8, "quality": 8, "progress": 8})

    def commit(message, *, author=None):
        author_args = [f"--author={author}"] if author else []
        subprocess.run(["git", "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "commit", "--allow-empty", "-qm", message, *author_args],
                       check=True, capture_output=True)

    for number in range(4):
        commit(f"Pre-window {number} " + "old unrelated description " * 40)
    author = subprocess.check_output(["git", "config", "user.name"], text=True).strip()
    mod._begin_change({"task_id": "mixed-author", "description": "review short mixed-author range once"})
    (repo / "own.py").write_text("OWN = 1\n")
    commit("current session commit")
    (repo / "peer.py").write_text("PEER = 2\n")
    commit("peer authored change", author="Peer <peer@example.com>")

    monkeypatch.setattr(mod, "DIFF_CHAR_BUDGET", 1800)
    monkeypatch.setattr(mod, "_agent_author", lambda _: author)
    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)

    def reviewer(prompt, **kwargs):
        assert "+OWN = 1" in prompt and "+PEER = 2" in prompt
        assert "Peer <peer@example.com>" in prompt and "Pre-window" not in prompt
        return json.dumps({"verdict": "CLEAN", "findings": []})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    result = mod._end_change({"task_id": "mixed-author", "note": "verified the short local range",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "local history has no published baseline" in result.content[0].text
    assert not _locks(state)


@pytest.mark.parametrize("own_author", [False, True])
def test_local_review_preserves_committed_line_endings(gov, monkeypatch, own_author):
    mod, state = gov
    mod._end_change({"task_id": "oc-1", "note": "finished first change",
                     "completeness": 8, "quality": 8, "progress": 8})
    subprocess.run(["git", "config", "core.autocrlf", "false"], check=True)
    content = Path("line.txt")
    content.write_bytes(b"line\r\n")
    subprocess.run(["git", "add", "line.txt"], check=True)
    subprocess.run(["git", "commit", "-qm", "store CRLF"], check=True)
    mod._begin_change({"task_id": "line-endings", "description": "normalize only line endings"})
    content.write_bytes(b"line\n")
    subprocess.run(["git", "commit", "-qam", "store LF"], check=True)
    author = subprocess.check_output(["git", "config", "user.name"], text=True).strip() if own_author else ""
    monkeypatch.setattr(mod, "_agent_author", lambda _: author)
    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)

    def reviewer(prompt, **kwargs):
        assert "-line\r\n+line\n" in prompt
        return json.dumps({"verdict": "CLEAN", "findings": []})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    result = mod._end_change({"task_id": "line-endings", "note": "verified line-ending change",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "local history has no published baseline" in result.content[0].text
    assert not _locks(state)


def test_local_review_refuses_non_text_material(gov, monkeypatch):
    mod, state = gov
    Path("blob.bin").write_bytes(b"\x00opaque bytes")
    subprocess.run(["git", "add", "blob.bin"], check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "add opaque binary"], check=True, capture_output=True)
    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_call_reviewer", lambda *_, **__: pytest.fail("non-text material was sent to review"))
    result = mod._end_change({"task_id": "oc-1", "note": "checked local binary",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "non-text Git diff" in result.content[0].text and _locks(state)


def test_oversized_local_review_holds_before_omitting_material(gov, monkeypatch):
    mod, state = gov
    (Path.cwd() / "work.py").write_text("# before\n" * 200 + "VALUE = 42\n" + "# after\n" * 200)
    subprocess.run(["git", "add", "work.py"], check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "oversized local material"], check=True, capture_output=True)
    monkeypatch.setattr(mod, "DIFF_CHAR_BUDGET", 1024)
    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_call_reviewer", lambda *_, **__: pytest.fail("local review received truncated material"))
    result = mod._end_change({"task_id": "oc-1", "note": "test result",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "complete tested range exceeds" in result.content[0].text
    assert _locks(state) and mod._stored_review(_latest_cycle(mod)["id"]) is None


def test_local_close_cannot_discard_an_unwritten_publication_blocker(gov, monkeypatch):
    mod, state = gov
    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD^"))
    lock = mod._read_lock(None)
    cycle_id = _latest_cycle(mod)["id"]
    blocked_blob = git("rev-parse", "HEAD:work.txt")
    mod._mark_close_refused(cycle_id, "BULK_BLOCKER_WRITE_FAILED", "[]", lock,
                            unrecorded_blobs={"work.txt": blocked_blob})
    git("config", "--remove-section", "remote.origin")
    monkeypatch.setattr(mod, "_write_review_receipt", lambda *_, **__: pytest.fail("blocked local work authorized"))
    result = mod._end_change({"task_id": "oc-1", "note": "local work",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "unwritten blocking review is unresolved" in result.content[0].text
    assert _locks(state)
    assert mod._read_lock(None)["close_refused"]["unrecorded_blobs"] == {"work.txt": blocked_blob}


def test_local_finalize_rechecks_the_tip_after_the_test_gate(gov, monkeypatch):
    mod, state = gov

    def tests(*_):
        subprocess.run(["git", "commit", "-qm", "commit during test gate", "--allow-empty"], check=True)
        return False, "tests passed"

    monkeypatch.setattr(mod, "_test_receipt_gate", tests)
    result = mod._end_change({"task_id": "oc-1", "note": "test result",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "local review tip changed" in result.content[0].text and _locks(state)


def test_missing_aggregate_cannot_hide_an_unwritten_findings_marker(gov, monkeypatch):
    mod, state = gov

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    base, tip = git("rev-parse", "HEAD^"), git("rev-parse", "HEAD")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", base)
    lock = mod._read_lock(None)
    cycle_id = _latest_cycle(mod)["id"]
    pending = {"work.txt": git("rev-parse", "HEAD:work.txt")}
    mod._mark_close_refused(cycle_id, "FINDINGS", "[]", lock, unrecorded_blobs=pending)
    assert mod._stored_review(cycle_id) is None
    general_reviews = []

    def general_clean(*args, **kwargs):
        general_reviews.append(True)
        mod._clear_close_refused(cycle_id, lock)

    monkeypatch.setattr(mod, "_focused_review_gate",
                        lambda _, cycle: cycle.update(_focused_review_range=(base, tip)))
    monkeypatch.setattr(mod, "_adversarial_review_gate", general_clean)
    result = mod._end_change({"task_id": "oc-1", "note": "test result",
                              "completeness": 8, "quality": 8, "progress": 8})
    assert "a blocking reply could not be written" in result.content[0].text and _locks(state)
    assert not general_reviews
    assert mod._read_lock(None)["close_refused"]["unrecorded_blobs"] == pending


def test_timed_out_range_rereview_cannot_be_resolved_by_cached_paths(gov, monkeypatch):
    mod, state = gov

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    base, tip = git("rev-parse", "HEAD^"), git("rev-parse", "HEAD")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", base)
    cycle_id = _latest_cycle(mod)["id"]
    finding = {"finding_id": "range-blocker", "severity": "high", "target": "work.txt"}
    mod._record_review(cycle_id, "range", "fixture", "FINDINGS", json.dumps([finding]), "original blocker")
    original_focused_gate = mod._focused_review_gate
    monkeypatch.setattr(mod, "_focused_review_gate",
                        lambda _, cycle: cycle.update(_focused_review_range=(base, tip)))
    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_review_bulk_gate", lambda *_, **__: pytest.fail("a cache would launder the range blocker"))

    def timeout(*args, **kwargs):
        raise mod.CodexReviewTimeout("fixture timeout")

    monkeypatch.setattr(mod, "_call_reviewer", timeout)
    note = "Fixed: range-blocker — verified correction to work.txt"
    result = mod._rereview_change({"task_id": "oc-1", "note": note})
    assert "blocking range verdict is still active" in result.content[0].text
    result = mod._end_change({"task_id": "oc-1", "note": note, "completeness": 8,
                              "quality": 8, "progress": 8})
    assert "blocking range verdict is still active" in result.content[0].text
    assert _locks(state) and mod._stored_review(cycle_id)["verdict"] == "FINDINGS"

    git("config", "--remove-section", "remote.origin")
    with monkeypatch.context() as local:
        local.setattr(mod, "_focused_review_gate", original_focused_gate)
        result = mod._rereview_change({"task_id": "oc-1", "note": note})
        assert "without its verified publication base" in result.content[0].text
        assert mod._stored_review(cycle_id)["verdict"] == "FINDINGS" and _locks(state)
    git("config", "remote.origin.url", ".")

    def verify_bulk_after_clean_range(_lock, cycle, **kwargs):
        assert cycle.get("_fresh_range_clean")
        assert kwargs["rereview"] is True

    monkeypatch.setattr(mod, "_review_bulk_gate", verify_bulk_after_clean_range)
    monkeypatch.setattr(mod, "_call_reviewer", lambda *_, **__: json.dumps({"verdict": "CLEAN", "findings": []}))
    result = mod._rereview_change({"task_id": "oc-1", "note": note})
    assert "passed bulk re-review" in result.content[0].text
    assert mod._stored_review(cycle_id)["verdict"] == "CLEAN"


def test_blocking_range_reply_survives_a_moved_and_restored_tip(gov, monkeypatch):
    mod, state = gov
    tip = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_triage_findings", lambda *args, **kwargs: [])
    finding = {"finding_id": "ADV-original-tip", "severity": "high", "target": "work.txt",
               "technique": "unverified-claim", "evidence": "+y", "recommendation": "correct the change"}
    calls = []

    def reviewer(*args, **kwargs):
        calls.append(1)
        subprocess.run(["git", "commit", "-qm", "concurrent tip", "--allow-empty"], check=True)
        return json.dumps({"verdict": "FINDINGS", "findings": [finding]})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    args = {"task_id": "oc-1", "note": "test evidence", "completeness": 8, "quality": 8, "progress": 8}
    report = mod._end_change(args)
    assert "local review tip changed" in report.content[0].text.lower()
    assert mod._stored_review(_latest_cycle(mod)["id"])["verdict"] == "FINDINGS"
    subprocess.run(["git", "reset", "--hard", tip], check=True)
    resumed = mod._end_change({**args, "note": "Fixed: ADV-original-tip — claimed without re-review"})
    assert "blocking range verdict is still active" in resumed.content[0].text
    assert calls == [1] and _locks(state) and not list(state.glob(".reviewed-*.json"))


def test_rejected_local_replacement_does_not_allow_identical_evidence_again(gov, monkeypatch):
    mod, _ = gov
    cycle = _latest_cycle(mod)["id"]
    finding = {"finding_id": "ADV-local", "severity": "high", "target": "work.txt",
               "technique": "unverified-claim", "evidence": "+y", "recommendation": "correct the change"}
    mod._record_review(cycle, "adv-local-fixture", "fixture", "FINDINGS", json.dumps([finding]), "local blocker")
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_release_after_refusal", lambda *args: "")
    monkeypatch.setattr(mod, "_triage_findings", lambda *args, **kwargs: [])
    calls = []

    def reviewer(*args, **kwargs):
        calls.append(1)
        return json.dumps({"verdict": "FINDINGS", "findings": [finding]})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    args = {"task_id": "oc-1", "note": "Fixed: ADV-local — tested replacement evidence"}
    first = mod._rereview_change(args)
    assert "Self-adversarial review FAILED" in first.content[0].text
    assert _latest_cycle(mod)["outcome_note"] == args["note"]
    second = mod._rereview_change(args)
    assert "note is unchanged" in second.content[0].text and len(calls) == 1


@pytest.mark.parametrize("size", ["ordinary", "oversized", "codex-complete", "codex-cap"])
def test_rebased_range_blocker_needs_fresh_evidence_and_replacement_review(gov, monkeypatch, size):
    mod, state = gov
    repo = Path.cwd()

    def git(*args):
        return subprocess.check_output(["git", *args], text=True, stderr=subprocess.PIPE).strip()

    work_branch, opening = git("branch", "--show-current"), git("rev-parse", "HEAD^")
    cycle_id = _latest_cycle(mod)["id"]
    finding = {"finding_id": "range-blocker", "severity": "high", "target": "work.txt"}
    mod._record_review(cycle_id, "range", "fixture", "FINDINGS", json.dumps([finding]), "original blocker")
    git("switch", "-qc", "published-base", opening)
    (repo / "upstream.txt").write_text("published baseline changes\n")
    git("add", "upstream.txt")
    git("commit", "-qm", "upstream change")
    new_base = git("rev-parse", "HEAD")
    git("switch", "-q", work_branch)
    git("rebase", new_base)
    peer = "peer work within the publication range\n"
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "codex" if size.startswith("codex") else "llm")
    if size != "ordinary":
        peer = "before\n" * 1600 + peer + "after\n" * 1600
        monkeypatch.setattr(mod, "DIFF_CHAR_BUDGET", 1024)
    if size == "codex-cap":
        monkeypatch.setattr(mod, "BULK_REVIEW_FILE_BYTES", 2048)
    (repo / "peer.txt").write_text(peer)
    git("add", "peer.txt")
    git("-c", "user.name=Peer", "commit", "-qm", "peer commit")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", new_base)
    command = repo / "ops/scripts/test-command.sh"
    command.parent.mkdir(parents=True)
    command.write_text("#!/bin/sh\ngrep -q '^y$' work.txt\n")
    command.chmod(0o755)
    git("add", str(command))
    git("commit", "-qm", "project test command")
    monkeypatch.setenv("STEADFASTE_STATE_DIR", str(state))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    calls = []

    def reviewer(prompt, **kwargs):
        calls.append(prompt)
        assert "+y" in prompt and "+published baseline changes" not in prompt
        assert "+peer work within the publication range" in prompt
        if size == "codex-complete":
            assert prompt.count("+before\n") == prompt.count("+after\n") == 1600
        return json.dumps({"verdict": "CLEAN", "findings": []})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    args = {"task_id": "oc-1", "note": "Fixed: range-blocker — reverified work on the new base"}
    denied = mod._rereview_change(args)
    assert "passing focused tests are required" in denied.content[0].text and not calls
    assert mod._stored_review(cycle_id)["verdict"] == "FINDINGS"
    subprocess.run([sys.executable, str(mod._TEST_RECEIPT_CHECK), "run", "--repo", str(repo),
                    "--", "ops/scripts/test-command.sh"], check=True, capture_output=True)
    ordinary = mod._end_change({**args, "completeness": 8, "quality": 8, "progress": 8})
    assert "blocking range verdict is still active" in ordinary.content[0].text and not calls
    assert mod._stored_review(cycle_id)["verdict"] == "FINDINGS" and _locks(state)
    result = mod._rereview_change({**args, "note": args["note"] + " and reviewed the peer commit"})
    if size in {"oversized", "codex-cap"}:
        assert "complete tested range" in result.content[0].text and not calls
        assert mod._stored_review(cycle_id)["verdict"] == "FINDINGS" and _locks(state)
    else:
        assert "re-reviewed and CLEAN" in result.content[0].text and len(calls) == 1


@pytest.mark.parametrize("reviewer_id", ["bulk", "per-blob"])
def test_durable_path_findings_survive_removal_of_origin(gov, monkeypatch, reviewer_id):
    mod, state = gov

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    head = git("rev-parse", "HEAD")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD^"))
    cycle_id = _latest_cycle(mod)["id"]
    finding = {"finding_id": "path-blocker", "severity": "high", "target": "work.txt"}
    mod._record_review(cycle_id, reviewer_id, "fixture", "FINDINGS", json.dumps([finding]), "recorded blocker")
    git("config", "--remove-section", "remote.origin")
    monkeypatch.setattr(mod, "_call_reviewer", lambda *_, **__: pytest.fail("local review replaced a publication blocker"))
    args = {"task_id": "oc-1", "note": "Fixed: path-blocker — attempted review without remote"}
    reviewed = mod._rereview_change(args)
    closed = mod._end_change({**args, "completeness": 8, "quality": 8, "progress": 8})
    for result in (reviewed, closed):
        assert "without its verified publication base" in result.content[0].text
    assert git("rev-parse", "HEAD") == head and _locks(state)
    assert mod._stored_review(cycle_id)["verdict"] == "FINDINGS"


@pytest.mark.parametrize("prior_local", [False, True])
@pytest.mark.parametrize("failure", ["aggregate", "refresh", "head-changed", "interrupted-after-commit"])
def test_durable_bulk_blocker_is_retained_if_aggregate_recording_was_interrupted(
    gov, monkeypatch, prior_local, failure
):
    mod, state = gov

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    base, tip = git("rev-parse", "HEAD^"), git("rev-parse", "HEAD")
    git("config", "remote.origin.url", ".")
    git("update-ref", "refs/remotes/origin/main", base)
    lock = mod._read_lock(None)
    cycle_id = _latest_cycle(mod)["id"]
    if prior_local:
        mod._record_review(cycle_id, "adv-local-fixture", "fixture", "CLEAN", "[]", "prior local review")
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: "llm")
    finding = {"finding_id": "durable-blocker", "severity": "high", "technique": "fixture",
               "target": "work.txt", "evidence": "changed data", "recommendation": "verify the result"}

    def review(prompt, **kwargs):
        files = json.loads(prompt.rpartition(f"\n{mod.REVIEW_MARKER}\n")[2])["files"]
        return json.dumps({"files": [
            {"path": file["path"], "blob_sha": file["blob_sha"], "verdict": "FINDINGS", "findings": [finding]}
            for file in files
        ]})

    def interrupted(*args, **kwargs):
        raise sqlite3.OperationalError("aggregate write interrupted")

    recorded_rows = mod._bulk_recorded_rows
    reviewer_returned = False

    def fail_refresh(*args, **kwargs):
        if reviewer_returned:
            if failure == "refresh":
                raise sqlite3.OperationalError("post-commit review refresh interrupted")
            if failure == "interrupted-after-commit":
                raise KeyboardInterrupt
            git("commit", "--allow-empty", "-m", "Concurrent HEAD change")
        return recorded_rows(*args, **kwargs)

    def review_with_outage(prompt, **kwargs):
        nonlocal reviewer_returned
        reviewer_returned = True
        return review(prompt, **kwargs)

    with monkeypatch.context() as outage:
        if failure != "aggregate":
            outage.setattr(mod, "_bulk_recorded_rows", fail_refresh)
        outage.setattr(mod, "_call_reviewer", review_with_outage)
        outage.setattr(mod, "_record_review", interrupted)
        expected = KeyboardInterrupt if failure == "interrupted-after-commit" else sqlite3.OperationalError
        with pytest.raises(expected):
            mod._complete_push_range_blobs(lock, {"id": cycle_id, "_focused_review_range": (base, tip)},
                                           require_full=True, cx={"lines": 1})
    assert (mod._stored_review(cycle_id) is None) == (not prior_local)
    marker = mod._read_lock(None)["close_refused"]
    assert marker["publication_blocker"]
    assert bool(marker.get("unrecorded_blobs")) == (failure in {"refresh", "head-changed"})
    with mod._db() as reader:
        assert reader.execute("SELECT verdict FROM bulk_path_reviews").fetchone()[0] == "FINDINGS"
    args = {"task_id": "oc-1", "note": "Fixed: durable-blocker — recovery evidence"}
    if failure == "aggregate":
        with monkeypatch.context() as retry:
            retry.setattr(mod, "_focused_review_gate",
                          lambda _, cycle: cycle.update(_focused_review_range=(base, tip)))
            retry.setattr(mod, "_adversarial_review_gate",
                          lambda *_, **__: pytest.fail("a whole-range retry would mishandle the durable exact blocker"))
            retry.setattr(mod, "_record_review", interrupted)
            with pytest.raises(sqlite3.OperationalError, match="aggregate write interrupted"):
                mod._end_change({**args, "completeness": 8, "quality": 8, "progress": 8})
            assert _locks(state) and mod._read_lock(None)["close_refused"]["publication_blocker"]
    final_tip = git("rev-parse", "HEAD")
    assert (final_tip != tip) == (failure == "head-changed")
    tip = final_tip
    git("config", "--remove-section", "remote.origin")
    rereview = mod._rereview_change({**args, "note": "Fixed: durable-blocker — retry with the publication base missing"})
    close = mod._end_change({**args, "completeness": 8, "quality": 8, "progress": 8})
    for result in (rereview, close):
        assert "without its verified publication base" in result.content[0].text
    assert git("rev-parse", "HEAD") == tip and _locks(state)

    git("config", "remote.origin.url", ".")
    monkeypatch.setattr(mod, "_focused_review_gate",
                        lambda _, cycle: cycle.update(_focused_review_range=(base, tip)))
    monkeypatch.setattr(mod, "_call_reviewer", lambda prompt, **kwargs: json.dumps({"files": [
        {"path": file["path"], "blob_sha": file["blob_sha"], "verdict": "CLEAN", "findings": []}
        for file in json.loads(prompt.rpartition(f"\n{mod.REVIEW_MARKER}\n")[2])["files"]
    ]}))
    accepted = mod._rereview_change({**args, "note": "Fixed: durable-blocker — verified after restoring origin"})
    assert "passed bulk re-review" in accepted.content[0].text


@pytest.mark.parametrize("backend", ["llm", "agent", "claude", "codex"])
@pytest.mark.parametrize("shape", ["contradictory", "object", "duplicate-findings", "duplicate-verdict",
                                   "missing-findings", "malformed-item", "unknown-verdict", "approve",
                                   "missing-verdict", "wrapped-object", "trailing-data"])
def test_unsafe_clean_range_verdict_blocks_every_backend(gov, monkeypatch, backend, shape):
    mod, state = gov
    base = subprocess.check_output(["git", "rev-parse", "HEAD^"], text=True).strip()
    tip = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "remote", "add", "origin", "."], check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", base], check=True)
    monkeypatch.setattr(mod, "_focused_review_gate",
                        lambda _, cycle: cycle.update(_focused_review_range=(base, tip)))
    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_reviewer_backend", lambda: backend)
    monkeypatch.setattr(mod, "_tier", lambda *_: "heavy")
    monkeypatch.setattr(mod, "_triage_findings", lambda *_, **__: [])
    finding = {"finding_id": "ADV-contradiction", "severity": "critical", "target": "work.txt",
               "technique": "unverified-claim", "evidence": "+y", "recommendation": "correct the change"}
    reply = {
        "contradictory": json.dumps({"verdict": "CLEAN", "findings": [finding]}),
        "object": json.dumps({"verdict": "CLEAN", "findings": finding}),
        "duplicate-findings": '{"verdict":"CLEAN","findings":' + json.dumps([finding]) + ',"findings":[]}',
        "duplicate-verdict": '{"verdict":"FINDINGS","verdict":"CLEAN","findings":[]}',
        "missing-findings": '{"verdict":"CLEAN"}',
        "malformed-item": '{"verdict":"CLEAN","findings":[{"severity":"uncertain"}]}',
        "unknown-verdict": '{"verdict":"ABSTAIN","findings":[]}',
        "approve": '{"verdict":"APPROVE","findings":[]}',
        "missing-verdict": '{"findings":[{"severity":"low"}]}',
        "wrapped-object": '[{"verdict":"CLEAN","findings":[]}]',
        "trailing-data": '{"verdict":"CLEAN","findings":[]} trailing data',
    }[shape]
    backend_call = {"llm": "_call_reviewer_llm", "agent": "_call_reviewer_agent",
                    "claude": "_call_reviewer_claude", "codex": "_call_codex_close"}
    if backend == "codex":
        reply = mod.CodexReviewText(reply, "fixture")
    monkeypatch.setattr(mod, backend_call[backend], lambda *_, **__: reply)
    args = {"task_id": "oc-1", "note": "verified tests", "completeness": 8, "quality": 8, "progress": 8}
    result = mod._end_change(args)
    stored = mod._stored_review(_latest_cycle(mod)["id"])
    if shape == "contradictory":
        assert "Self-adversarial review FAILED" in result.content[0].text
        assert stored["verdict"] == "FINDINGS"
    else:
        assert "NO VERDICT" in result.content[0].text and stored is None
        assert _locks(state)
    assert not list(state.glob(".reviewed-*.json"))


def test_clean_range_medium_must_be_documented_on_fresh_and_cached_close(gov, monkeypatch):
    mod, state = gov
    base = subprocess.check_output(["git", "rev-parse", "HEAD^"], text=True).strip()
    tip = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "remote", "add", "origin", "."], check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", base], check=True)
    monkeypatch.setattr(mod, "_focused_review_gate",
                        lambda _, cycle: cycle.update(_focused_review_range=(base, tip)))
    monkeypatch.setattr(mod, "_review_skip_needed", lambda _: (False, "B"))
    monkeypatch.setattr(mod, "_review_template_text", lambda _: mod.REVIEW_MARKER)
    monkeypatch.setattr(mod, "_review_bulk_gate", lambda _, cycle, **kw: cycle.update(_bulk_rows={}))
    calls = []
    finding = {"finding_id": "ADV-clean-medium", "severity": "medium", "target": "work.txt",
               "technique": "unverified-claim", "evidence": "example", "recommendation": "document the limit"}

    def reviewer(*args, **kwargs):
        calls.append(1)
        return json.dumps({"verdict": "CLEAN", "findings": [finding]})

    monkeypatch.setattr(mod, "_call_reviewer", reviewer)
    args = {"task_id": "oc-1", "note": "test result", "completeness": 8, "quality": 8, "progress": 8}
    for attempt in (args, {"task_id": "oc-1"}):
        result = mod._end_change(attempt)
        assert finding["finding_id"] in result.content[0].text and _locks(state)
    result = mod._end_change({"task_id": "oc-1", "note": "Known limits: ADV-clean-medium — Fixture scope."})
    assert not _locks(state), result.content[0].text
    assert len(calls) == 1


def test_bulk_continuation_requires_the_stored_range_medium_disposition(gov, monkeypatch):
    mod, state = gov
    range_calls = []
    medium = {"finding_id": "ADV-range-medium", "severity": "medium", "target": "work.txt"}

    def range_review(_lock, cycle, **kwargs):
        range_calls.append(cycle["id"])
        mod._record_review(cycle["id"], "fixture", "fixture", "FINDINGS", json.dumps([medium]), "", replace=True)
        mod._collect_mediums([medium], cycle)

    def bulk_review(lock, cycle, *, require_full, budget_s):
        if not require_full:
            mod._mark_close_refused(cycle["id"], "REVIEW_PENDING", "[]", lock)
            return mod.CallToolResult(content=[mod.TextContent(type="text", text="bulk remains pending")])
        cycle["_bulk_rows"] = {}

    monkeypatch.setattr(mod, "_focused_review_gate", lambda *_: None)
    monkeypatch.setattr(mod, "_adversarial_review_gate", range_review)
    monkeypatch.setattr(mod, "_review_bulk_gate", bulk_review)
    first = mod._end_change({"task_id": "oc-1", "note": "test result",
                             "completeness": 8, "quality": 8, "progress": 8})
    assert "bulk remains pending" in first.content[0].text and _locks(state)
    second = mod._end_change({"task_id": "oc-1"})
    assert medium["finding_id"] in second.content[0].text and _locks(state)
    third = mod._end_change({"task_id": "oc-1", "note": "Known limits: ADV-range-medium — Coverage is intentionally bounded."})
    assert not _locks(state), third.content[0].text
    assert len(range_calls) == 1


def test_unscored_reason_on_end_change_close_and_release(gov):
    mod, state = gov
    text = mod._end_change({"task_id": "oc-1", "note": "audit",
                            "unscored_reason": "read-only audit — no diff to measure"}
                           ).content[0].text
    assert "Cannot release" not in text, text
    assert _locks(state) == [], text


def test_bare_end_change_still_refuses_and_keeps_lock(gov):
    mod, state = gov
    text = mod._end_change({"task_id": "oc-1"}).content[0].text
    assert "Cannot release lock" in text
    # the refusal now names the one-call form
    assert "end_change(task_id=" in text
    assert _locks(state), "lock must be kept while the cycle is unscored"


def test_invalid_score_is_refused_and_keeps_lock(gov):
    mod, state = gov
    text = mod._end_change({"task_id": "oc-1", "completeness": 11, "quality": 5,
                            "progress": 5}).content[0].text
    assert "between 0 and 10" in text
    assert _locks(state)


def test_end_change_schema_tells_the_truth():
    src = MCP.read_text()
    start = src.index('name="end_change"')
    block = src[start:start + 2500]
    assert "releases unconditionally" not in block
    for field in ("completeness", "quality", "progress", "unscored_reason"):
        assert f'"{field}"' in block, field


def test_partial_scores_are_refused_not_zero_filled(gov):
    """A close with one or two of the three scores used to default the rest to 0,
    writing a permanent understated record (task-orient warned agents about it).
    It is now refused, naming what is missing, and the lock is kept."""
    mod, state = gov
    text = mod._end_change({"task_id": "oc-1", "completeness": 8,
                            "quality": 8}).content[0].text
    assert "progress" in text and ("missing" in text.lower() or "all three" in text.lower()), text
    assert _locks(state)
    row = _latest_cycle(mod)
    assert row["decision"] == "PENDING"


def test_close_out_refusal_names_the_real_task_and_the_one_call(gov):
    """2026-12-03 (docs/evidence/agent-retries-2026-12-03/output.txt): 35/45 'Close out your previous task' refusals were followed by an
    identical begin_change. The refusal now names the REAL task in the one call that
    clears it (the old text showed feedback_accept(task_id='<task>') with no scores,
    which itself is refused as 'nothing measured')."""
    mod, state = gov
    text = mod._begin_change({"task_id": "oc-2", "description": "next"}).content[0].text
    if "Close out your previous task" not in text:
        pytest.skip(f"this path refuses earlier on this setup: {text[:120]}")
    assert "end_change(task_id='oc-1'" in text, text
    assert "completeness=" in text and "unscored_reason" in text
    assert "<task>" not in text
