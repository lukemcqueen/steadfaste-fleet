"""Test receipts: a pytest run records what it tested, and a gate reads that instead of running tests.

Every rule of ops/scripts/lib/test-receipt-check.py has a case here that must be REFUSED (the known-bad cases) next
to the one that is accepted, so a validator that says yes to everything fails this file.
"""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "ops/scripts/lib/test-receipt-check.py"
PY = sys.executable
CLEAN = ("STEADFASTE_HEAVY_SLOT_HELD", "STEADFASTE_PROGRESS_ACTIVE", "STEADFASTE_HEAVY_SLOT_OFF",
         "STEADFASTE_HEAVY_PRIORITY", "STEADFASTE_TEST_RECEIPT_OFF", "FLEET_TEST_KIND")

spec = importlib.util.spec_from_file_location("test_receipts_under_test", LIB)
rc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rc)


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="admin@client-domain.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="admin@client-domain.com")
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _write(repo, files):
    for rel, text in files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)


def _commit(repo, msg="c"):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


TEST_A = "import pathlib\nP = 'src/a.py'\n\ndef test_a():\n    assert True\n\ndef test_a2():\n    assert True\n"
TEST_B = "P = 'src/b.py'\n\ndef test_b():\n    assert True\n"


@pytest.fixture
def repo(tmp_path):
    """A git repo named `proj` with the plugin wired in, two source files and a test for each."""
    root = tmp_path / "proj"
    (root / "ops/scripts/lib").mkdir(parents=True)
    for name in ("heavy-slot.py", "test-receipt-check.py", "test-select.py"):
        (root / "ops/scripts/lib" / name).symlink_to(REPO / "ops/scripts/lib" / name)
    _write(root, {"pytest.ini": "[pytest]\naddopts = -p fleet_pytest_progress\ntestpaths = tests\n",
                  "ops/scripts/lib/always-review-paths.txt": "gates/\n",
                  ".gitignore": ".pytest_*\n__pycache__/\n",
                  "src/a.py": "A = 1\n", "src/b.py": "B = 1\n", "docs/x.md": "x\n", "gates/g.py": "G = 1\n",
                  "tests/test_a.py": TEST_A, "tests/test_b.py": TEST_B,
                  "tests/test_gates.py": "P = 'gates/g.py'\n\ndef test_g():\n    assert True\n"})
    _git(root, "init", "-q", "-b", "main")
    _commit(root, "base")
    return root


def _pytest(root, tmp_path, *args, **extra):
    env = {k: v for k, v in os.environ.items() if k not in CLEAN}
    path = os.pathsep.join([str(REPO / "tests/plugins"), str(Path(pytest.__file__).resolve().parent.parent)])
    env.update(PYTHONPATH=path, HOME=str(tmp_path / "home"), STEADFASTE_STATE_DIR=str(tmp_path / "state"),
               STEADFASTE_HEAVY_SLOT_DIR=str(tmp_path / "slots"),
               STEADFASTE_PROGRESS_FILE=str(tmp_path / "p.json"), STEADFASTE_PROGRESS_HISTORY=str(tmp_path / "h.json"),
               **extra)
    r = subprocess.run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args], env=env, capture_output=True,
                       text=True, timeout=110, cwd=root)
    r.out = r.stdout + r.stderr
    return r


def _receipts(tmp_path):
    return [json.loads(f.read_text()) for f in sorted((tmp_path / "state/test-receipts/proj").glob("*.json"))]


def _scan(tmp_path, root, base, tip="HEAD", *flags):
    r = subprocess.run([PY, str(LIB), "--scan", str(tmp_path / "state"), "proj", tip, base, "--repo", str(root), *flags],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


# ── writing ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_run_writes_a_receipt_with_what_it_tested(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n", "src/new.py": "N = 1\n"})
    r = _pytest(repo, tmp_path)
    assert r.returncode == 0 and "[test-receipt]" in r.out, r.out
    (rec,) = _receipts(tmp_path)
    assert rec["kind"] == "full" and rec["valid"] is True and rec["exit_status"] == 0
    assert rec["head"] == _git(repo, "rev-parse", "HEAD") and rec["repo_slug"] == "proj"
    assert rec["dirty"] == {"src/a.py": _git(repo, "hash-object", "src/a.py"),
                            "src/new.py": _git(repo, "hash-object", "src/new.py")}
    assert rec["files_run_fully"] == ["tests/test_a.py", "tests/test_b.py", "tests/test_gates.py"]
    assert rec["counts"] == {"pass": 4, "fail": 0, "skip": 0} and rec["narrowing"] == []


def test_a_narrowed_run_is_targeted_and_counts_only_the_files_it_finished(repo, tmp_path):
    assert _pytest(repo, tmp_path, "-k", "test_a2 or test_b").returncode == 0
    assert _pytest(repo, tmp_path, "tests/test_a.py::test_a").returncode == 0
    assert _pytest(repo, tmp_path, "tests/test_b.py").returncode == 0
    k, node, one = _receipts(tmp_path)
    assert k["kind"] == "targeted" and k["narrowing"] == ["-k"]
    assert k["files_run_fully"] == ["tests/test_b.py"] and "tests/test_a.py" in k["files_partial"]
    assert node["kind"] == "targeted" and node["files_run_fully"] == [] and node["narrowing"] == ["node id"]
    assert one["kind"] == "targeted" and one["files_run_fully"] == ["tests/test_b.py"]


def test_known_bad_saying_full_does_not_make_a_narrowed_run_full(repo, tmp_path):
    assert _pytest(repo, tmp_path, "-k", "test_b", FLEET_TEST_KIND="full").returncode == 0
    (rec,) = _receipts(tmp_path)
    assert rec["kind"] == "targeted" and rec["declared_kind"] == "full"


def test_known_bad_a_file_edited_while_the_tests_ran_makes_the_receipt_invalid(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n",
                  "tests/test_edit.py": "import pathlib\n\ndef test_edit():\n"
                                        "    pathlib.Path('src/a.py').write_text('A = 3\\n')\n"})
    assert _pytest(repo, tmp_path).returncode == 0
    (rec,) = _receipts(tmp_path)
    assert rec["valid"] is False and rec["changed_during_run"] == ["src/a.py"]
    _commit(repo, "edit")
    assert _scan(tmp_path, repo, "HEAD~1").startswith("0 ") and "changed while the tests ran" in _scan(tmp_path, repo, "HEAD~1")


def test_a_failing_run_leaves_a_receipt_that_covers_nothing(repo, tmp_path):
    _write(repo, {"tests/test_b.py": TEST_B + "\ndef test_bad():\n    assert False\n"})
    assert _pytest(repo, tmp_path).returncode == 1
    (rec,) = _receipts(tmp_path)
    assert rec["exit_status"] == 1 and rec["counts"]["fail"] == 1
    _commit(repo, "bad")
    assert "did not pass" in _scan(tmp_path, repo, "HEAD~1")


def test_no_receipt_for_a_collect_only_run_or_when_switched_off(repo, tmp_path):
    assert _pytest(repo, tmp_path, "--collect-only").returncode == 0
    assert _pytest(repo, tmp_path, STEADFASTE_TEST_RECEIPT_OFF="1").returncode == 0
    assert _receipts(tmp_path) == []


def test_worktrees_of_one_repo_share_a_slug(repo, tmp_path):
    wt = tmp_path / "elsewhere"
    _git(repo, "worktree", "add", "-q", str(wt), "-b", "side")
    assert rc.repo_slug(wt) == rc.repo_slug(repo) == "proj"


# ── reading: a targeted receipt ──────────────────────────────────────────────────────────────────────────────────────

def test_a_targeted_run_covers_the_commit_made_from_the_tree_it_tested(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n"})
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 0
    _commit(repo, "a")
    out = _scan(tmp_path, repo, "HEAD~1")
    assert out.startswith("1 ") and out.endswith(".json"), out


def test_known_bad_content_changed_after_the_run_is_not_covered(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n"})
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 0
    _write(repo, {"src/a.py": "A = 3\n"})
    _commit(repo, "a")
    out = _scan(tmp_path, repo, "HEAD~1")
    assert out.startswith("0 ") and "src/a.py is not the content the run tested" in out


def test_known_bad_a_path_the_run_never_saw_is_not_covered(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n"})
    assert _pytest(repo, tmp_path, "tests/test_a.py", "tests/test_b.py").returncode == 0
    _write(repo, {"src/b.py": "B = 2\n"})
    _commit(repo, "a and b")
    assert "src/b.py is not the content the run tested" in _scan(tmp_path, repo, "HEAD~1")


def test_known_bad_the_required_test_file_did_not_run(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n"})
    assert _pytest(repo, tmp_path, "tests/test_b.py").returncode == 0          # the wrong file
    assert _pytest(repo, tmp_path, "tests/test_a.py", "-k", "test_a2").returncode == 0   # the right file, in part
    _commit(repo, "a")
    out = _scan(tmp_path, repo, "HEAD~1")
    assert out.startswith("0 ") and "did not run completely, e.g. tests/test_a.py" in out


def test_a_rebase_that_keeps_the_content_keeps_the_receipt(repo, tmp_path):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"src/a.py": "A = 2\n"})
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 0
    _commit(repo, "a")
    _git(repo, "checkout", "-q", "main")
    _write(repo, {"docs/x.md": "y\n"})
    _commit(repo, "docs")
    _git(repo, "checkout", "-q", "work")
    _git(repo, "rebase", "-q", "main")
    assert _scan(tmp_path, repo, "main").startswith("1 ")


def test_known_bad_another_repos_receipt_or_a_broken_one_is_a_no(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n"})
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 0
    _commit(repo, "a")
    (f,) = (tmp_path / "state/test-receipts/proj").glob("*.json")
    good = json.loads(f.read_text())
    assert rc.covers(good, repo, "HEAD~1", "HEAD")[0] is True
    assert rc.covers(dict(good, repo_slug="other"), repo, "HEAD~1", "HEAD")[0] is False
    assert rc.covers(dict(good, head="0" * 40), repo, "HEAD~1", "HEAD")[0] is False
    assert rc.covers(dict(good, counts={}), repo, "HEAD~1", "HEAD")[0] is False
    assert rc.covers(None, repo, "HEAD~1", "HEAD")[0] is False
    assert rc.covers(good, repo, "no-such-ref", "HEAD")[0] is False
    f.write_text("{not json")
    assert _scan(tmp_path, repo, "HEAD~1") == "0 no test receipt for this repo"


# ── reading: when a full run is needed ───────────────────────────────────────────────────────────────────────────────

def test_known_bad_a_targeted_run_never_covers_a_change_that_needs_the_full_suite(repo, tmp_path):
    _write(repo, {"conftest.py": "# test infrastructure\n"})
    assert _pytest(repo, tmp_path, "tests").returncode == 0                    # every file, but named: targeted
    _commit(repo, "infra")
    out = _scan(tmp_path, repo, "HEAD~1")
    assert out.startswith("0 ") and "a full run is needed" in out
    _write(repo, {"src/a.py": "A = 2\n"})
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 0
    _commit(repo, "a")
    assert _scan(tmp_path, repo, "HEAD~1").startswith("1 ")
    assert "the gate asked for a full run" in _scan(tmp_path, repo, "HEAD~1", "HEAD", "--need-full")


def test_a_full_run_of_the_exact_tree_covers_it(repo, tmp_path):
    _write(repo, {"conftest.py": "# test infrastructure\n"})
    _commit(repo, "infra")
    assert _pytest(repo, tmp_path).returncode == 0
    assert _scan(tmp_path, repo, "HEAD~1").startswith("1 ")
    assert _scan(tmp_path, repo, "HEAD~1", "HEAD", "--need-full").startswith("1 ")


def _full_run_then_base_moves(repo, tmp_path, base_change):
    """Branch `work` changes conftest.py and is fully tested; then main gains `base_change` and work is rebased."""
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"conftest.py": "# test infrastructure\n"})
    _commit(repo, "infra")
    assert _pytest(repo, tmp_path).returncode == 0
    _git(repo, "checkout", "-q", "main")
    _write(repo, base_change)
    _commit(repo, "base moves")
    _git(repo, "checkout", "-q", "work")
    _git(repo, "rebase", "-q", "main")
    return _scan(tmp_path, repo, "main")


def test_a_full_run_survives_a_base_move_that_touches_nothing_it_depends_on(repo, tmp_path):
    out = _full_run_then_base_moves(repo, tmp_path, {"docs/x.md": "y\n", "src/b.py": "B = 2\n"})
    assert out.startswith("1 "), out


def test_known_bad_the_base_moved_an_always_review_path(repo, tmp_path):
    out = _full_run_then_base_moves(repo, tmp_path, {"gates/g.py": "G = 2\n"})
    assert out.startswith("0 ") and "always-review path (gates/g.py)" in out


def test_known_bad_the_base_moved_test_infrastructure(repo, tmp_path):
    out = _full_run_then_base_moves(repo, tmp_path, {"pytest.ini": "[pytest]\naddopts = -p fleet_pytest_progress\n"
                                                                   "testpaths = tests\n# changed\n"})
    assert out.startswith("0 ") and "test infrastructure (pytest.ini)" in out


def test_known_bad_the_base_moved_a_path_the_range_changes_too(repo, tmp_path):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"conftest.py": "# test infrastructure\n", "src/a.py": "A = 1\nMINE = 1\n"})
    _commit(repo, "infra and a")
    assert _pytest(repo, tmp_path).returncode == 0
    (f,) = (tmp_path / "state/test-receipts/proj").glob("*.json")
    rec = json.loads(f.read_text())
    _git(repo, "checkout", "-q", "main")
    _write(repo, {"docs/x.md": "y\n"})
    moved = _commit(repo, "base moves")
    _git(repo, "checkout", "-q", "work")
    _git(repo, "rebase", "-q", "main")
    assert rc.covers(rec, repo, "main", "HEAD")[0] is True
    # The same receipt, had the base it recorded been one where src/a.py differed: the move then includes src/a.py.
    _git(repo, "checkout", "-q", "-b", "older", rec["base"])
    _write(repo, {"src/a.py": "A = 0\n"})
    older = _commit(repo, "an older a")
    _git(repo, "checkout", "-q", "work")
    ok, why = rc.covers(dict(rec, base=older), repo, moved, "HEAD")
    assert ok is False and "changed src/a.py, which this range changes too" in why


def test_known_bad_a_full_run_of_a_dirty_tree_is_not_a_full_run_of_the_commit(repo, tmp_path):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"conftest.py": "# test infrastructure\n"})
    assert _pytest(repo, tmp_path).returncode == 0          # full, but of uncommitted content, and no base recorded
    (f,) = (tmp_path / "state/test-receipts/proj").glob("*.json")
    rec = json.loads(f.read_text())
    assert rec["kind"] == "full" and rec["dirty"]
    _commit(repo, "infra")
    # Same content, so the receipt holds through the base rule; with no always-review list it must not.
    assert rc.covers(rec, repo, "main", "HEAD")[0] is True
    (repo / "ops/scripts/lib/always-review-paths.txt").unlink()
    real = rc.HERE
    rc.HERE = tmp_path                                       # no fleet list either
    try:
        ok, why = rc.covers(rec, repo, "main", "HEAD")
    finally:
        rc.HERE = real
    assert ok is False and "no always-review list" in why


def test_old_receipts_are_removed_past_the_keep_count(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "KEEP", 3)
    snap = rc.snapshot(repo)
    run = {"kind": "targeted", "files_run_fully": [], "counts": {"pass": 1, "fail": 0, "skip": 0}, "exit_status": 0}
    out = receipts = None
    for i in range(5):
        monkeypatch.setattr(rc.os, "getpid", lambda i=i: 1000 + i)
        out = rc.write_receipt(repo, snap, snap, run, state=tmp_path / "state")
    receipts = sorted(p.name for p in out.parent.glob("*.json"))
    assert len(receipts) == 3 and out.name in receipts


def test_a_scan_asks_the_selector_once_however_many_receipts_there_are(repo, tmp_path, monkeypatch):
    _write(repo, {"src/a.py": "A = 2\n"})
    snap = rc.snapshot(repo)
    run = {"kind": "targeted", "files_run_fully": [], "counts": {"pass": 1, "fail": 0, "skip": 0}, "exit_status": 0}
    for i in range(4):
        monkeypatch.setattr(rc.os, "getpid", lambda i=i: 2000 + i)
        rc.write_receipt(repo, snap, snap, run, state=tmp_path / "state")
    _commit(repo, "a")
    calls = []
    real = rc._selector

    def counting():
        mod = real()
        inner = mod.select
        mod.select = lambda *a, **k: (calls.append(1), inner(*a, **k))[1]
        return mod
    monkeypatch.setattr(rc, "_selector", counting)
    rc._RANGE.clear()
    found, why = rc.scan(tmp_path / "state", "proj", repo, "HEAD~1", "HEAD")
    assert found is None and "did not run completely" in why and len(calls) == 1
