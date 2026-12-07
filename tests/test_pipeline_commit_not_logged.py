"""A sanctioned pipeline commit is not logged as a hook skip and is not refused at push.

Chains the live pieces (ADV-11598-71): pre-commit-score writes .pre-commit-ran BEFORE its
pipeline sanction can end the run; post-commit-audit, finding that sentinel, logs nothing; the
pre-push no-verify gate then passes the commit. A full pre-commit-score run needs the deployed
enforcer, a governance lock and the scoring DB, so the ordering is asserted on the live text.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PRE_COMMIT = (REPO / "ops/scripts/pre-commit-score").read_text().splitlines()
POST_COMMIT = REPO / "ops/scripts/post-commit-audit"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_pre_push_no_verify_gate as PP  # noqa: E402  (live pre-push gate harness)


def _line(pred):
    return next(i for i, line in enumerate(PRE_COMMIT) if pred(line))


def test_sentinel_written_before_pipeline_sanction_and_never_removed():
    touch = _line(lambda l: l.strip() == 'touch "$SENTINEL"')
    marker = _line(lambda l: l.startswith("_PIPE_MARKER="))
    assert touch < marker
    assert not any("rm" in l and "SENTINEL" in l for l in PRE_COMMIT)


def test_pipeline_commit_is_not_logged_and_push_passes(tmp_path):
    ctx = PP.make_env(tmp_path)
    state = ctx["home"] / ".steadfaste-fleet/state"
    # the pipeline commit = ctx["tip"]; its pre-commit run left the sentinel
    git_dir = ctx["repo"] / ".git"
    (git_dir / ".pre-commit-ran").write_text("")
    p = subprocess.run(["bash", str(POST_COMMIT)], cwd=ctx["repo"], env=ctx["env"],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert not (state / "no-verify-commits.txt").exists()
    assert not (state / "no-verify-log.json").exists()
    assert not (git_dir / ".pre-commit-ran").exists()  # consumed
    res = PP.run_gate(ctx)
    assert res.returncode == 0, (res.stdout, res.stderr)
    # control: without the sentinel the same commit IS logged and the push IS refused
    p = subprocess.run(["bash", str(POST_COMMIT)], cwd=ctx["repo"], env=ctx["env"],
                       capture_output=True, text=True)
    assert ctx["tip"] in (state / "no-verify-commits.txt").read_text()
    res = PP.run_gate(ctx)
    assert res.returncode == 1, (res.stdout, res.stderr)
