"""Eval mode end to end (docs/design/eval-mode.md, section 4): a real server child over stdio, a real
governed workspace repo, and a LOCAL stub reviewer on 127.0.0.1 (no model, no spend). Each test closes a
change with a diff large enough to engage the review, then reads the result back through the real
`eval_mode.py summarize`, the same view the arena takes.
"""
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from test_eval_mode_server import (FAKE_KEY, REPO, Srv, base_env, em, git, throwaway_git_env,
                                   wait_ready, world)  # noqa: F401

CLEAN = {"verdict": "CLEAN", "findings": []}
HIGH = {"verdict": "FINDINGS", "findings": [{
    "finding_id": "ADV-STUB-1", "severity": "high", "technique": "unverified-claim",
    "target": "feature.py", "evidence": "value_3 = 3", "recommendation": "stub finding"}]}


class Stub:
    """Chat-completions stub that returns a verdict for every file in the request."""

    def __init__(self, reply):
        self.reply, self.auth, self.batches, self.ranges = reply, [], [], []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.auth.append(self.headers.get("Authorization"))
                prompt = request["messages"][-1]["content"]
                try:
                    material = json.loads(prompt.rpartition("\n=== REVIEWED MATERIAL ===\n")[2])
                except ValueError:
                    outer.ranges.append(prompt)
                    reply = HIGH
                else:
                    batch = [{"path": file["path"], "blob_sha": file["blob_sha"]} for file in material["files"]]
                    outer.batches.append(batch)
                    reply = {"files": [{**file, **outer.reply} for file in batch]}
                body = json.dumps({"choices": [{"message": {"content": json.dumps(reply)},
                                                "finish_reason": "stop"}],
                                   "usage": {"prompt_tokens": 100, "completion_tokens": 10}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d/v1" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, args=(0.01,), daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def _commit_feature(ws):
    (ws / "feature.py").write_text("".join("value_%d = %d\n" % (i, i) for i in range(80)))
    git(ws, "add", "feature.py")
    git(ws, "commit", "-qm", "feature")


def _give_origin(w):
    """A local bare `origin`: the review gate judges the PUSH range (origin/main..HEAD), so a workspace
    with no remote has no range and a wide change closes unreviewed (design doc section 7)."""
    bare = w["tmp"] / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True,
                   env=throwaway_git_env(w["ws"]))
    # origin/main must be past the ROOT commit: a base equal to the root is treated as "no push range".
    (w["ws"] / "base.txt").write_text("base\n")
    git(w["ws"], "add", "base.txt")
    git(w["ws"], "commit", "-qm", "base")
    git(w["ws"], "branch", "-M", "main")
    git(w["ws"], "remote", "add", "origin", str(bare))
    git(w["ws"], "push", "-q", "origin", "main")


def _run_cell(w, backend, stub=None):
    _give_origin(w)
    env = base_env(w, backend)
    key = None
    if backend == "llm":
        env["ADVERSARIAL_REVIEW_BASE_URL"] = stub.url
        key = FAKE_KEY
    s = Srv(env, key=key)
    try:
        wait_ready(w["root"])
        s.start()
        began = s.tool("begin_change", task_id="t1", description="add feature", repo_path=str(w["ws"]))
        assert began.startswith("🔒 Governance session started"), began
        # A commit in the same second as the cycle start counts as predating it (second-resolution
        # `rev-list --before`), which would make the diff invisible; real work is never that fast.
        time.sleep(1.2)
        _commit_feature(w["ws"])
        closed = s.tool("end_change", task_id="t1", note="added feature.py; 80 lines of constants",
                        completeness=8, quality=8, progress=8)
    finally:
        rc = s.close()
    assert rc == 0
    return closed


def _summary(w):
    out = subprocess.run([os.sys.executable, "-I", str(REPO / "ops/scripts/fleet_lib/eval_mode.py"),
                          "summarize", str(w["root"])], capture_output=True, text=True,
                         env={"PATH": "/usr/bin:/bin", "HOME": str(w["root"])})
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_llm_backend_reviews_through_the_stub_and_closes_clean(world):
    stub = Stub(CLEAN)
    try:
        closed = _run_cell(world, "llm", stub)
    finally:
        stub.stop()
    assert closed.startswith("🔓 Governance session"), closed
    assert stub.auth == ["Bearer " + FAKE_KEY]
    sha = subprocess.check_output(["git", "rev-parse", "HEAD:feature.py"], cwd=world["ws"],
                                  env=throwaway_git_env(world["ws"]), text=True).strip()
    assert stub.batches == [[{"path": "feature.py", "blob_sha": sha}]]
    s = _summary(world)
    assert s["cycles"]["closed"] == 1 and s["reviews"]["count"] == 1
    assert s["reviews"]["verdicts"] == {"CLEAN": 1} and s["reviews"]["skipped"] == 0
    # 80 lines is wide, so it was judged per blob: counted as a real review, not "closed without verdict"
    assert s["reviews"]["blob_level"] == 1 and s["closed_without_verdict"] == 0
    assert s["review_calls"]["count"] >= 1
    assert s["calls"]["by_tool"]["end_change"] == 1 and s["calls"]["refused_by_tool"] == {}
    assert FAKE_KEY not in (world["root"] / "logs" / "calls.jsonl").read_text()


def test_off_backend_never_calls_the_reviewer_and_records_a_skip(world):
    stub = Stub(CLEAN)                       # nothing points at it: a hit would be a leak
    try:
        closed = _run_cell(world, "off")
    finally:
        stub.stop()
    assert closed.startswith("🔓 Governance session"), closed
    assert stub.auth == [] and stub.batches == []
    s = _summary(world)
    assert s["cycles"]["closed"] == 1 and s["reviews"]["count"] == 0
    assert s["reviews"]["skipped"] == 1 and s["closed_without_verdict"] == 1
    assert s["review_calls"]["count"] == 0
    # the scoring half of the gate ran unchanged: the cycle has scores
    assert s["cycles"]["mean"]["composite"] is not None


def test_a_blocking_finding_refuses_the_close_and_is_counted(world):
    stub = Stub(HIGH)
    try:
        refused = _run_cell(world, "llm", stub)
    finally:
        stub.stop()
    assert not refused.startswith("🔓 Governance session"), refused
    assert stub.auth == ["Bearer " + FAKE_KEY]
    s = _summary(world)
    assert s["cycles"]["closed"] == 0
    assert s["close_refusals"].get("FINDINGS") == 1
    assert s["calls"]["refused_by_tool"].get("end_change") == 1
    assert set(s["reviews"]["verdicts"]) == {"FINDINGS"}      # the range row and its blob row


def test_close_after_exact_bulk_rereview_does_not_call_the_range_reviewer(world):
    _give_origin(world)
    stub = Stub(HIGH)
    env = {**base_env(world, "llm"), "ADVERSARIAL_REVIEW_BASE_URL": stub.url}
    server = Srv(env, key=FAKE_KEY)
    ws = world["ws"]
    path = ws / "mcp-servers" / "loop-gov-mcp.py"
    try:
        wait_ready(world["root"])
        server.start()
        began = server.tool("begin_change", task_id="t1", description="add reviewed feature", repo_path=str(ws))
        assert began.startswith("🔒 Governance session started"), began
        time.sleep(1.2)
        path.parent.mkdir(exist_ok=True)
        path.write_text("".join(f"value_{i} = {i}\n" for i in range(80)))
        git(ws, "add", str(path.relative_to(ws)))
        git(ws, "commit", "-qm", "wide feature")
        scores = {"completeness": 8, "quality": 8, "progress": 8}
        refused = server.tool("end_change", task_id="t1", note="initial version", **scores)
        assert "ADV-STUB-1" in refused, refused

        path.write_text("VALUE = 1\n")
        git(ws, "add", str(path.relative_to(ws)))
        git(ws, "commit", "--amend", "-qm", "narrow fix")
        stub.reply = CLEAN
        read_key, write_key = os.pipe()
        try:
            os.write(write_key, FAKE_KEY.encode())
            os.close(write_key)
            reviewed = subprocess.run(
                [sys.executable, str(REPO / "ops/scripts/loop-gov.py"), "rereview_change",
                 json.dumps({"task_id": "t1", "note": "fixed exact finding"})],
                env={**env, "FLEET_EVAL_KEY_FD": str(read_key)}, pass_fds=(read_key,),
                cwd=ws, capture_output=True, text=True, timeout=60)
        finally:
            os.close(read_key)
        assert reviewed.returncode == 0 and "passed bulk re-review" in reviewed.stdout, (
            reviewed.stdout + reviewed.stderr)
        assert len(stub.batches) == 2 and not stub.ranges

        closed = server.tool("end_change", task_id="t1", note="close after exact re-review", **scores)
        # The fixture has no full receipt for this always-review path. Reaching
        # the separate acceptance gate proves the ordinary close reused review.
        assert "no test receipt covers this range" in closed, closed
        assert len(stub.batches) == 2 and not stub.ranges
    finally:
        server.close()
        stub.stop()


def test_off_is_refused_outside_eval_mode():
    """Known-bad: without FLEET_EVAL_ROOT the `off` backend must stay an unknown-backend refusal."""
    code = (
        "import importlib.util,sys,os\n"
        "os.environ['ADVERSARIAL_REVIEW_BACKEND']='off'\n"
        "os.environ.pop('FLEET_EVAL_ROOT',None)\n"
        "spec=importlib.util.spec_from_file_location('lg', %r)\n"
        "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "assert m._EVAL is None\n"
        "try:\n"
        "    m._call_reviewer('p')\n"
        "except RuntimeError as e:\n"
        "    print('REFUSED', e)\n"
        "else:\n"
        "    print('ACCEPTED')\n" % str(REPO / "mcp-servers" / "loop-gov-mcp.py"))
    env = {k: v for k, v in os.environ.items() if k != "FLEET_EVAL_ROOT"}
    out = subprocess.run([os.sys.executable, "-c", code], capture_output=True, text=True, env=env,
                         cwd=str(REPO))
    assert "REFUSED" in out.stdout and "unknown ADVERSARIAL_REVIEW_BACKEND" in out.stdout, \
        out.stdout + out.stderr


def test_summarize_refuses_an_unreadable_database_instead_of_reading_empty(world):
    """Known-bad for ADV-16668-1: a corrupt DB used to read as an empty one."""
    (world["root"] / "data" / "loop-governance.db").write_bytes(b"this is not a sqlite database" * 50)
    out = subprocess.run([os.sys.executable, "-I", str(REPO / "ops/scripts/fleet_lib/eval_mode.py"),
                          "summarize", str(world["root"])], capture_output=True, text=True,
                         env={"PATH": "/usr/bin:/bin", "HOME": str(world["root"])})
    # exit 2 with the one-line refusal, never a traceback (sqlite3.DatabaseError is the parent class)
    assert out.returncode == 2 and "database unreadable" in out.stderr, out.stdout + out.stderr
    assert "Traceback" not in out.stderr and out.stdout == ""


def test_redactor_scrubs_the_key_from_exception_text():
    import logging
    rec = None
    try:
        raise RuntimeError("boom " + FAKE_KEY)
    except RuntimeError:
        import sys
        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())
    em.Redactor(FAKE_KEY).filter(rec)
    assert FAKE_KEY not in logging.Formatter().format(rec)


def test_fleet_commit_reports_unknown_dirty_state_as_null(monkeypatch):
    real = em._git

    def fake(tree, *a):
        return (1, "") if a and a[0] == "status" else real(tree, *a)
    monkeypatch.setattr(em, "_git", fake)
    commit, dirty = em._fleet_commit()
    assert len(commit) == 40 and dirty is None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc and prctl only")
def test_linux_server_is_not_dumpable_and_proc_environ_has_no_key(world):
    """PR_SET_DUMPABLE=0 (eval_mode.set_not_dumpable): a same-uid process cannot read the llm server's
    /proc/<pid>/mem, and the key is in neither its environment nor its cmdline."""
    s = Srv(base_env(world, "llm"), key=FAKE_KEY)
    try:
        s.start()
        wait_ready(world["root"])
        pid = s.p.pid
        assert "\nTracerPid:\t0" in Path("/proc/%d/status" % pid).read_text()
        if os.geteuid() != 0:                      # root reads /proc regardless of dumpable
            with pytest.raises(PermissionError):
                Path("/proc/%d/mem" % pid).open("rb")
            with pytest.raises(PermissionError):
                Path("/proc/%d/environ" % pid).read_bytes()
        assert FAKE_KEY.encode() not in Path("/proc/%d/cmdline" % pid).read_bytes()
    finally:
        s.close()
