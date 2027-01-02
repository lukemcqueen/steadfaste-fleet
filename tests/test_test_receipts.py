"""Test receipts: a pytest run records what it tested, and a gate reads that instead of running tests.

Every rule of ops/scripts/lib/test-receipt-check.py has a case here that must be REFUSED (the known-bad cases) next
to the one that is accepted, so a validator that says yes to everything fails this file.
"""
import importlib.util
import json
import re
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
    cache = [] if env.pop("WITH_CACHE", None) else ["-p", "no:cacheprovider"]
    r = subprocess.run([PY, "-m", "pytest", "-q", *cache, *args], env=env, capture_output=True,
                       text=True, timeout=110, cwd=root)
    r.out = r.stdout + r.stderr
    return r


def _receipts(tmp_path):
    # In the order written: the names hold the second and the pid, and two runs can share a second.
    files = (tmp_path / "state/test-receipts/proj").glob("*.json")
    return [json.loads(f.read_text()) for f in sorted(files, key=lambda f: f.stat().st_mtime_ns)]


def _scan(tmp_path, root, base, tip="HEAD", *flags):
    r = subprocess.run([PY, str(LIB), "--scan", str(tmp_path / "state"), "proj", tip, base, "--repo", str(root), *flags],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_explicit_node_cannot_issue_full_receipt_without_args_source(repo, tmp_path):
    _write(repo, {"conftest.py": "def pytest_configure(config):\n    config.args_source = None\n"})
    result = _pytest(repo, tmp_path, "tests/test_a.py::test_a")
    assert result.returncode == 0, result.out
    receipt, = _receipts(tmp_path)
    assert receipt["kind"] == "targeted"
    assert receipt["files_partial"] == ["tests/test_a.py"]


def test_explicit_full_verification_of_an_empty_range_needs_the_exact_tree(repo, tmp_path):
    tip = _git(repo, "rev-parse", "HEAD")
    state = tmp_path / "state"
    assert rc.scan(state, "proj", repo, tip, tip)[0] == rc.NONE_NEEDED
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 0
    assert rc.scan(state, "proj", repo, tip, tip, need_full=True)[0] is None
    _write(repo, {"src/a.py": "A = 9\n"})
    assert _pytest(repo, tmp_path).returncode == 0
    assert rc.scan(state, "proj", repo, tip, tip, need_full=True)[0] is None
    _git(repo, "restore", "--", "src/a.py")
    assert _pytest(repo, tmp_path).returncode == 0
    result, reason = rc.scan(state, "proj", repo, tip, tip, need_full=True)
    assert isinstance(result, Path) and reason == "full run of this exact tree"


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


def test_a_parallel_run_covers_the_files_it_ran(repo, tmp_path):
    """Known-bad case: a pytest-xdist controller collects nothing itself, so its receipt named no file at all."""
    pytest.importorskip("xdist")
    r = _pytest(repo, tmp_path, "-n", "2", "--dist", "loadfile")
    assert r.returncode == 0, r.out
    (rec,) = _receipts(tmp_path)
    assert rec["kind"] == "full" and rec["counts"]["pass"] == 4
    assert rec["files_run_fully"] == ["tests/test_a.py", "tests/test_b.py", "tests/test_gates.py"]


def test_known_bad_a_parallel_run_with_deselected_tests_covers_no_file(repo, tmp_path):
    """The workers deselect and the controller is not told which tests: it must not claim test_a.py ran whole."""
    pytest.importorskip("xdist")
    (repo / "pytest.ini").write_text((repo / "pytest.ini").read_text().replace("progress\n", "progress -k 'not a2'\n"))
    assert _pytest(repo, tmp_path, "-n", "2").returncode == 0
    (rec,) = _receipts(tmp_path)
    assert rec["kind"] == "targeted" and rec["files_run_fully"] == [] and "-k" in rec["narrowing"]


def test_long_keyword_selector_still_records_targeted_evidence(repo, tmp_path):
    expression = "test_a or " + " or ".join(f"absent_keyword_{i}" for i in range(30))
    run = _pytest(repo, tmp_path, "-k", expression)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "[test-receipt] not written" not in run.stdout
    receipts = list((tmp_path / "state" / "test-receipts" / repo.name).glob("*.json"))
    assert len(receipts) == 1, run.stdout
    assert json.loads(receipts[0].read_text())["kind"] == "targeted"


def test_known_bad_saying_full_does_not_make_a_narrowed_run_full(repo, tmp_path):
    assert _pytest(repo, tmp_path, "-k", "test_b", FLEET_TEST_KIND="full").returncode == 0
    (rec,) = _receipts(tmp_path)
    assert rec["kind"] == "targeted" and rec["declared_kind"] == "full"


def test_known_bad_a_rerun_of_the_failed_tests_does_not_count_the_file_as_run(repo, tmp_path):
    """Fail, fix, `--lf`: only the test that failed runs again, and pytest reports no deselection for the rest."""
    _write(repo, {"tests/test_a.py": TEST_A.replace("def test_a2():\n    assert True", "def test_a2():\n    assert False")})
    assert _pytest(repo, tmp_path, "tests/test_a.py", WITH_CACHE="1").returncode == 1
    _write(repo, {"tests/test_a.py": TEST_A})
    r = _pytest(repo, tmp_path, "tests/test_a.py", "--lf", WITH_CACHE="1")
    assert r.returncode == 0 and "1 passed" in r.out, r.out
    rec = _receipts(tmp_path)[-1]
    assert rec["counts"]["pass"] == 1 and "--lf" in rec["narrowing"], rec
    assert rec["files_partial"] == ["tests/test_a.py"] and rec["files_run_fully"] == [] and rec["kind"] == "targeted"


def test_known_bad_a_run_that_leaves_files_out_is_not_a_full_run(repo, tmp_path):
    """No file is named, so the arguments alone look like the whole suite."""
    asks = (dict(args=["--ignore=tests/test_b.py"]), dict(args=["--ignore-glob=*test_b*"]),
            dict(args=["test_a.py"], cwd="tests"), dict(args=[], cwd="tests"),
            dict(args=[], PYTEST_ADDOPTS="--ignore=tests/test_b.py"), dict(args=[], PYTEST_ADDOPTS="tests/test_a.py"),
            dict(args=["-o", "testpaths=tests/test_a.py"]))
    for n, ask in enumerate(asks, 1):
        extra = {k: v for k, v in ask.items() if k == "PYTEST_ADDOPTS"}
        r = _pytest(repo / ask.get("cwd", "."), tmp_path, *ask["args"], **extra)
        assert r.returncode == 0, r.out
        recs = _receipts(tmp_path)
        assert len(recs) == n and recs[-1]["kind"] == "targeted", (ask, recs[-1])
    assert _pytest(repo, tmp_path).returncode == 0           # the same tree with nothing left out is a full run
    assert _receipts(tmp_path)[-1]["kind"] == "full"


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


def test_review_gate_requires_applicable_focused_evidence_and_retains_full_landing_gate(
        repo, tmp_path, monkeypatch):
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"conftest.py": "# test infrastructure\n",
                  "tests/test_a.py": TEST_A + "\n# focused check for the changed infrastructure\n"})
    _commit(repo, "change test infrastructure")
    slug = rc.repo_slug(repo)
    state = _state(tmp_path)
    assert rc.scan(state, slug, repo, base, "HEAD", review=True)[0] is None
    env = {k: v for k, v in os.environ.items() if k not in CLEAN}
    env.update(PYTHONPATH=str(REPO / "tests/plugins"), HOME=str(tmp_path / "home"),
               FLEET_TEST_PYTHON=PY, STEADFASTE_STATE_DIR=str(state),
               STEADFASTE_HEAVY_SLOT_DIR=str(tmp_path / "slots"),
               STEADFASTE_PROGRESS_FILE=str(tmp_path / "p.json"),
               STEADFASTE_PROGRESS_HISTORY=str(tmp_path / "h.json"))
    _write(repo, {"conftest.py": "# different working tree, suite still passes\n"})
    run = subprocess.run(["bash", str(REPO / "ops/scripts/fleet-test.sh"), "--review", "--base", base],
                         cwd=repo, env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0 and "focused review check" in run.stdout, run.stdout + run.stderr
    receipt, reason = rc.scan(state, slug, repo, base, "HEAD", review=True)
    assert receipt is None and "conftest.py" in reason
    _git(repo, "restore", "conftest.py")
    run = subprocess.run(["bash", str(REPO / "ops/scripts/fleet-test.sh"), "--review", "--base", base],
                         cwd=repo, env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr
    receipt, _ = rc.scan(state, slug, repo, base, "HEAD", review=True)
    assert receipt and rc.scan(state, slug, repo, base, "HEAD")[0] is None
    full_receipt, why_full = rc.scan(state, slug, repo, base, "HEAD", need_full=True, review=True)
    assert full_receipt is None and "a full run is needed" in why_full
    cli = subprocess.run([PY, str(LIB), "review-gate", "--repo", str(repo), "--base", base, "--need-full"],
                         cwd=repo, env=env, capture_output=True, text=True, timeout=30)
    assert cli.returncode == 1 and "a full run is needed" in cli.stdout
    spec = importlib.util.spec_from_file_location("focused_review_receipt_gate",
                                                 REPO / "mcp-servers/loop-gov-mcp.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    monkeypatch.setattr(server, "HOME", tmp_path / "home")
    monkeypatch.setenv("STEADFASTE_STATE_DIR", str(state))
    _git(repo, "config", "remote.origin.url", ".")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    lock = {"repo_path": str(repo), "repo_slug": slug}
    cycle = {}
    block = server._focused_review_gate(lock, cycle)
    assert block is None, block.content[0].text if block else ""
    assert cycle["_focused_review_range"] == (base, _git(repo, "rev-parse", "HEAD"))
    _write(repo, {"conftest.py": "# different test infrastructure\n"})
    _commit(repo, "change after focused tests")
    assert rc.scan(state, slug, repo, base, "HEAD", review=True)[0] is None
    assert server._focused_review_gate(lock, {}) is not None


def test_review_rejects_a_passing_run_when_only_unrelated_tests_passed(repo, tmp_path):
    _write(repo, {"ops/test-map.txt": "always: tests/test_b.py\n"})
    _commit(repo, "configure an always-selected test")
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"tests/test_a.py": "import pytest\nA = 'src/a.py'\n"
                                    "def test_a(): pytest.skip('applicable test did not exercise code')\n"})
    _commit(repo, "change an applicable test")
    run = _pytest(repo, tmp_path, "tests/test_a.py", "tests/test_b.py")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "1 passed" in run.stdout and "1 skipped" in run.stdout
    receipt, reason = rc.scan(_state(tmp_path), rc.repo_slug(repo), repo, base, "HEAD", review=True)
    assert receipt is None and "applicable" in reason


def test_review_requires_exact_full_evidence_if_no_focused_test_is_mapped(repo, tmp_path):
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"src/unknown.py": "NEW = True\n"})
    _commit(repo, "unmapped code")
    run = _pytest(repo, tmp_path, "tests/test_a.py")
    assert run.returncode == 0
    state, slug = _state(tmp_path), rc.repo_slug(repo)
    receipt, reason = rc.scan(state, slug, repo, base, "HEAD", review=True)
    assert receipt is None and "full" in reason
    assert _pytest(repo, tmp_path).returncode == 0
    assert rc.scan(state, slug, repo, base, "HEAD", review=True)[0]


def test_known_bad_a_helper_the_run_saw_but_the_commit_lacks_is_not_covered(repo, tmp_path):
    """The tests passed with an uncommitted helper in the tree; the commit holds only the caller."""
    _write(repo, {"src/a.py": "A = 2\n", "src/helper.py": "H = 1\n",
                  "tests/test_a.py": TEST_A + "\nP2 = 'src/helper.py'\n"})
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 0
    _git(repo, "add", "src/a.py", "tests/test_a.py")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "a without its helper")
    out = _scan(tmp_path, repo, "HEAD~1")
    assert out.startswith("0 ") and "the run saw uncommitted src/helper.py" in out, out
    _git(repo, "add", "src/helper.py")                       # committed as tested: the same receipt covers it
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "the helper")
    assert _scan(tmp_path, repo, "HEAD~2").startswith("1 ")


def test_known_bad_a_full_run_with_an_uncommitted_fix_outside_the_range_is_not_covered(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n", "src/b.py": "B = 2\n"})
    assert _pytest(repo, tmp_path).returncode == 0           # full run; b.py's fix is never committed
    _git(repo, "add", "src/a.py")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "a only")
    for flags in ((), ("HEAD", "--need-full")):
        out = _scan(tmp_path, repo, "HEAD~1", *flags)
        assert out.startswith("0 ") and "the run saw uncommitted src/b.py" in out, out


@pytest.mark.parametrize("on_a_branch", [False, True])
def test_known_bad_a_helper_fix_tested_then_reverted_is_not_covered(repo, tmp_path, on_a_branch):
    """The run was on a clean commit that held a helper fix; a later commit takes the fix out again.
    On a branch the receipt records main as its base; on main itself it has no usable base."""
    if on_a_branch:
        _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"src/a.py": "A = 2\n", "src/b.py": "B = 2\n"})
    _commit(repo, "a with the b fix it needs")
    assert _pytest(repo, tmp_path, "tests/test_a.py", "tests/test_b.py").returncode == 0
    _write(repo, {"src/b.py": "B = 1\n"})
    _commit(repo, "the b fix reverted")
    out = _scan(tmp_path, repo, "HEAD~2")                    # the range is a.py alone, and its blob matches
    assert out.startswith("0 ") and "the run saw committed src/b.py" in out, out
    assert rc.range_paths(repo, "HEAD~2", "HEAD") == ["src/a.py"]
    (rec,) = _receipts(tmp_path)
    assert (rec["base"] != rec["head"]) is on_a_branch


def test_an_uncommitted_file_no_test_reads_does_not_spoil_the_receipt(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n", "docs/scratch.md": "notes\n"})
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 0
    _git(repo, "add", "src/a.py")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "a")
    assert _scan(tmp_path, repo, "HEAD~1").startswith("1 ")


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


# ── the gates: commit (staged), push and close ───────────────────────────────────────────────────────────────────────

def _state(tmp_path):
    return tmp_path / "state"


def _log(tmp_path):
    f = _state(tmp_path) / "test-receipts" / "gate-log.jsonl"
    return [json.loads(ln) for ln in f.read_text().splitlines()] if f.exists() else []


def test_staged_reads_a_covering_receipt_and_runs_nothing(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n"})
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 0
    _git(repo, "add", "-A")
    res = rc.staged(repo, _state(tmp_path))
    assert res["measured"] is True and res["pass_pct"] == 100, res


def test_known_bad_staged_without_a_receipt_is_unmeasured_and_says_why(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n"})
    _git(repo, "add", "-A")
    res = rc.staged(repo, _state(tmp_path))
    assert res["pass_pct"] == 100 and res["measured"] is False and "no test receipt" in res["reason"], res
    assert _pytest(repo, tmp_path, "tests/test_b.py").returncode == 0     # the wrong test file
    res = rc.staged(repo, _state(tmp_path))
    assert res["measured"] is False and "tests/test_a.py" in res["reason"], res


def test_known_bad_staged_content_that_failed_its_tests_scores_the_real_pass_rate(repo, tmp_path):
    _write(repo, {"src/a.py": "A = 2\n", "tests/test_a.py": TEST_A.replace("assert True", "assert False", 1)})
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 1
    _git(repo, "add", "-A")
    res = rc.staged(repo, _state(tmp_path))
    assert res["measured"] is True and res["pass_pct"] == 50 and "failed 1 of 2" in res["reason"], res
    _write(repo, {"src/a.py": "A = 3\n"})                                  # other content: that failure is not its
    _git(repo, "add", "-A")
    assert rc.staged(repo, _state(tmp_path))["measured"] is False


def test_staged_docs_no_test_reads_need_no_receipt(repo, tmp_path):
    _write(repo, {"docs/x.md": "y\n"})
    _git(repo, "add", "-A")
    res = rc.staged(repo, _state(tmp_path))
    assert res["measured"] is True and "nothing a test reads" in res["reason"], res


def test_known_bad_observe_mode_logs_a_would_be_refusal_and_refuses_nothing(repo, tmp_path):
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"src/a.py": "A = 2\n"})
    _commit(repo)
    status, msg = rc.gate("push", repo, base, "HEAD", state=_state(tmp_path))
    assert status == 0 and msg.startswith("[observe] no test receipt covers this range"), msg
    (entry,) = _log(tmp_path)
    assert entry["outcome"] == "would-refuse" and entry["mode"] == "observe" and entry["gate"] == "push"
    assert entry["repo_slug"] == "proj" and entry["tip"] == _git(repo, "rev-parse", "HEAD")


def test_known_bad_enforce_mode_refuses_an_uncovered_range_and_passes_a_covered_one(repo, tmp_path, monkeypatch):
    monkeypatch.setitem(rc.ENFORCE, "push", True)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"src/a.py": "A = 2\n"})
    _commit(repo)
    status, msg = rc.gate("push", repo, base, "HEAD", state=_state(tmp_path))
    assert status == 1 and "fleet-test.sh" in msg and "[observe]" not in msg, msg
    assert _pytest(repo, tmp_path, "tests/test_a.py").returncode == 0
    status, msg = rc.gate("push", repo, base, "HEAD", state=_state(tmp_path))
    assert status == 0 and msg.startswith("test receipt: targeted"), msg
    assert [e["outcome"] for e in _log(tmp_path)] == ["refused", "covered"]


def test_known_bad_an_always_review_range_needs_a_full_run_at_the_gate(repo, tmp_path, monkeypatch):
    monkeypatch.setitem(rc.ENFORCE, "close", True)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"gates/g.py": "G = 2\n"})
    _commit(repo)
    assert _pytest(repo, tmp_path, "tests/test_gates.py").returncode == 0     # what the selector alone would accept
    status, msg = rc.gate("close", repo, base, "HEAD", state=_state(tmp_path))
    assert status == 1 and "always-review path" in msg and "--full" in msg, msg
    assert _pytest(repo, tmp_path).returncode == 0
    status, msg = rc.gate("close", repo, base, "HEAD", state=_state(tmp_path))
    assert status == 0 and "full run of this exact tree" in msg, msg


def test_a_stated_waiver_passes_the_gate_and_is_logged_as_a_waiver(repo, tmp_path, monkeypatch):
    monkeypatch.setitem(rc.ENFORCE, "close", True)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"src/a.py": "A = 2\n"})
    _commit(repo)
    status, msg = rc.gate("close", repo, base, "HEAD", waived="needs a GPU host", state=_state(tmp_path))
    assert status == 0 and "waived: needs a GPU host" in msg
    assert _log(tmp_path)[-1]["outcome"] == "waived" and _log(tmp_path)[-1]["waived"] == "needs a GPU host"
    status, _ = rc.gate("close", repo, base, "HEAD", waived="   ", state=_state(tmp_path))
    assert status == 1                                                      # an empty reason is no waiver


def test_known_bad_a_gate_that_cannot_verify_refuses_in_enforce_mode(repo, tmp_path, monkeypatch):
    monkeypatch.setitem(rc.ENFORCE, "push", True)
    status, msg = rc.gate("push", repo, "no-such-base", "HEAD", state=_state(tmp_path))
    assert status == 1 and "could not verify" in msg, msg
    monkeypatch.setitem(rc.ENFORCE, "push", False)
    status, msg = rc.gate("push", repo, "no-such-base", "HEAD", state=_state(tmp_path))
    assert status == 0 and "[observe]" in msg


def test_the_gates_ship_in_the_mode_the_design_says():
    """Flipping a gate to enforce is a reviewed change that edits this test with it.

    close enforces: a refusal there can be waived in the close note (`Known limits: tests — <reason>`), so a
    wrong refusal costs one logged line. push observes: it has no waiver, so a wrong refusal would strand a
    push, and it stays off until the gate log shows its refusals are right (the doctor counts them)."""
    assert rc.ENFORCE == {"push": False, "close": True}


def test_the_gate_cli_prints_the_message_and_exits_with_the_verdict(repo, tmp_path):
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"docs/x.md": "y\n"})
    _commit(repo)
    env = dict(os.environ, STEADFASTE_STATE_DIR=str(_state(tmp_path)))
    r = subprocess.run([PY, str(LIB), "gate", "--gate", "push", "--repo", str(repo), "--base", base, "--tip", "HEAD"],
                       capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0 and "nothing a test reads" in r.stdout, r.stdout + r.stderr
    r = subprocess.run([PY, str(LIB), "gate", "--gate", "nope", "--base", base], capture_output=True, text=True, env=env)
    assert r.returncode == 2
    r = subprocess.run([PY, str(LIB), "staged", "--repo", str(repo)], capture_output=True, text=True, env=env)
    assert r.stdout.splitlines()[:2] == ["PASS_PCT=100", "MEASURED=1"], r.stdout


def test_a_test_command_that_is_not_pytest_leaves_a_receipt(repo, tmp_path, monkeypatch):
    monkeypatch.setitem(rc.ENFORCE, "push", True)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"ops/scripts/test-command.sh": "#!/bin/sh\nexit 0\n", "src/a.py": "A = 2\n"})
    (repo / "ops/scripts/test-command.sh").chmod(0o755)
    _commit(repo)
    assert rc.run_command(repo, ["ops/scripts/test-command.sh"], _state(tmp_path)) == 0
    status, msg = rc.gate("push", repo, base, "HEAD", state=_state(tmp_path))
    assert status == 0 and "full run of this exact tree" in msg, msg


def test_known_bad_another_command_or_a_failing_one_is_not_a_full_run(repo, tmp_path, monkeypatch):
    monkeypatch.setitem(rc.ENFORCE, "push", True)
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"ops/scripts/test-command.sh": "#!/bin/sh\nexit 3\n", "src/a.py": "A = 2\n"})
    (repo / "ops/scripts/test-command.sh").chmod(0o755)
    _commit(repo)
    assert rc.run_command(repo, ["sh", "-c", "exit 0"], _state(tmp_path)) == 0          # not the repo's command
    assert rc.gate("push", repo, base, "HEAD", state=_state(tmp_path))[0] == 1
    assert rc.run_command(repo, ["ops/scripts/test-command.sh", "--fast"], _state(tmp_path)) == 3   # args, and fails
    status, msg = rc.gate("push", repo, base, "HEAD", state=_state(tmp_path))
    assert status == 1 and "did not pass" in msg, msg


def test_a_repo_with_no_test_file_needs_no_receipt(tmp_path, monkeypatch):
    monkeypatch.setitem(rc.ENFORCE, "push", True)
    root = tmp_path / "bare"
    _write(root, {"tool.py": "X = 1\n"})
    _git(root, "init", "-q", "-b", "main")
    base = _commit(root, "base")
    _write(root, {"tool.py": "X = 2\n"})
    _commit(root)
    status, msg = rc.gate("push", root, base, "HEAD", state=_state(tmp_path))
    assert status == 0 and "nothing a test reads" in msg, msg


# ── end_change asks the same validator ───────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def gov(tmp_path):
    pytest.importorskip("mcp")
    spec = importlib.util.spec_from_file_location("loop_gov_test_receipts", REPO / "mcp-servers" / "loop-gov-mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.HOME = tmp_path / "home"
    return mod


def _unpushed_change(repo):
    _git(repo, "config", "remote.origin.url", ".")
    _git(repo, "update-ref", "refs/remotes/origin/main", _commit(repo, "second"))
    _write(repo, {"src/a.py": "A = 2\n"})
    return _commit(repo, "work")


def _copy_with_close(tmp_path, enforce):
    """The validator with the close gate in the given mode, whatever mode it ships in."""
    lib = tmp_path / ("enforcing" if enforce else "observing")
    lib.mkdir()
    text, n = re.subn(r'"close": (True|False)', f'"close": {enforce}', LIB.read_text())
    assert n == 1
    (lib / LIB.name).write_text(text)
    (lib / "test-select.py").write_text((LIB.parent / "test-select.py").read_text())
    return lib / LIB.name


@pytest.mark.parametrize("size,expected,status", [
    (150_000, "bytes remain", 0),
    (170_000, "requires 2 review sections", 0),
])
def test_review_preflight_uses_the_exact_entry_budget(repo, size, expected, status):
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "config", "remote.origin.url", ".")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    _write(repo, {"src/a.py": "A = " + "'" + "x" * size + "'\n"})
    _commit(repo, "change review entry size")
    run = subprocess.run([PY, str(REPO / "ops/scripts/loop-gov.py"), "review-preflight", "--repo", str(repo)],
                         capture_output=True, text=True, timeout=15)
    assert run.returncode == status, run.stdout + run.stderr
    assert expected in run.stderr and "src/a.py" in run.stderr


def test_focused_review_refuses_an_unborn_branch(gov, tmp_path):
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(repo, "init", "-q")
    result = gov._focused_review_gate({"repo_path": str(repo)}, {})
    assert "no committed HEAD" in result.content[0].text


@pytest.mark.parametrize("other_remote", [False, True])
def test_local_initial_commit_cannot_admit_a_publication(repo, gov, other_remote):
    if other_remote:
        _git(repo, "remote", "add", "upstream", str(repo.parent / "some-other-checkout"))
    cycle = {}
    assert gov._focused_review_gate({"repo_path": str(repo), "repo_slug": repo.name}, cycle) is None
    assert cycle == {"_local_only_review": True, "_local_review_tip": _git(repo, "rev-parse", "HEAD")}


def test_stale_origin_tracking_ref_cannot_admit_local_publication(repo, gov):
    _git(repo, "remote", "add", "origin", ".")
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))
    _git(repo, "config", "--remove-section", "remote.origin")
    cycle = {}
    assert gov._focused_review_gate({"repo_path": str(repo)}, cycle) is None
    assert cycle == {"_local_only_review": True, "_local_review_tip": _git(repo, "rev-parse", "HEAD")}


@pytest.mark.parametrize("empty_url", [False, True])
def test_initial_publication_requires_a_tracked_review_base(repo, gov, tmp_path, empty_url):
    remote = tmp_path / "origin.git"
    _git(repo, "init", "--bare", "-b", "main", str(remote))
    _git(repo, "remote", "add", "origin", "" if empty_url else str(remote))
    cycle = {}
    lock = {"repo_path": str(repo), "repo_slug": repo.name}
    refused = gov._focused_review_gate(lock, cycle)
    expected = "Git ls-remote could not prepare the review range" if empty_url else "fetch the published baseline"
    assert expected in refused.content[0].text
    assert "_focused_review_range" not in cycle

    # Once the remote has a baseline, a checkout at that exact commit has
    # nothing to publish. A local root and a fetched remote root are distinct.
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "remote", "set-url", "origin", str(remote))
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(repo, "fetch", "-q", "origin")
    assert gov._focused_review_gate(lock, cycle) is None
    assert cycle["_focused_review_range"] == (head, head)


def test_always_only_targeted_receipt_cannot_authorise_a_full_required_review(repo, tmp_path, monkeypatch):
    # The official full-suite runner exports shared history. Use the fixture's own timings.
    monkeypatch.setenv("STEADFASTE_PROGRESS_HISTORY", str(repo / ".pytest_durations.json"))
    _write(repo, {"ops/test-map.txt": "src/new.py ->\nalways: tests/test_a.py\n",
                  ".pytest_durations.json": json.dumps({"tests/test_a.py::test_a": 15.0,
                                                       "tests/test_b.py::test_b": 1.0,
                                                       "tests/test_gates.py::test_g": 1.0})})
    base = _commit(repo, "map untested source and generic smoke check")
    _write(repo, {"src/new.py": "value = 1\n"})
    tip = _commit(repo, "change production source")
    snapshot = rc.snapshot(repo)
    state = tmp_path / "receipts"
    rc.write_receipt(repo, snapshot, snapshot, {
        "kind": "targeted", "exit_status": 0, "counts": {"pass": 1, "fail": 0},
        "files_passed": ["tests/test_a.py"], "files_run_fully": ["tests/test_a.py"],
    }, state)
    selection = rc._range(repo, base, tip)["verdict"]
    assert selection["verdict"] == "full-required"
    assert selection["test_files"] == ["tests/test_a.py"] and not selection["review_test_files"]
    found, reason = rc.scan(state, rc.repo_slug(repo), repo, base, tip, review=True)
    assert found is None and "an exact-tree full receipt is required" in reason


@pytest.mark.parametrize("output", ["", "bad\n", "HEAD:other missing\n", "0" * 40 + "\nextra\n"])
def test_batch_lookup_refuses_unverified_deletions(repo, monkeypatch, output):
    monkeypatch.setattr(rc, "_git", lambda *args, **kwargs: output)
    with pytest.raises(ValueError):
        rc._blobs(repo, "HEAD", ["deleted.json"])


def test_batch_lookup_distinguishes_deleted_and_present_objects(repo):
    paths = ["src/a.py", "gone.json", "src/b.py"]
    assert rc._blobs(repo, "HEAD", paths) == {
        p: _git(repo, "rev-parse", f"HEAD:{p}") if p != "gone.json" else rc.DELETED for p in paths}


def test_large_review_range_checks_content_and_applicability(repo, tmp_path, monkeypatch):
    base = _git(repo, "rev-parse", "HEAD")
    chapters = {f"books/{i}/001.json": "{}" for i in range(1200)}
    _write(repo, {**chapters, "tests/test_a.py": TEST_A + "\nP = '001.json'\n"})
    tip = _commit(repo, "add chapters and change their test")
    snapshot = rc.snapshot(repo)
    state = tmp_path / "receipts"
    receipt = rc.write_receipt(repo, snapshot, snapshot, {
        "kind": "targeted", "exit_status": 0, "counts": {"pass": 1, "fail": 0},
        "files_passed": ["tests/test_a.py"], "files_run_fully": ["tests/test_a.py"],
    }, state)
    calls = []
    original = subprocess.run

    def count(cmd, *args, **kwargs):
        if cmd[0] == "git":
            calls.append(cmd)
        return original(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", count)
    assert rc.scan(state, rc.repo_slug(repo), repo, base, tip, review=True)[0] == receipt
    assert len(calls) < 30
    data = json.loads(receipt.read_text())
    assert not rc.covers(dict(data, files_passed=["tests/test_b.py"]), repo, base, tip, review=True)[0]
    assert not rc.covers(dict(data, dirty={"books/17/001.json": "deleted"}), repo, base, tip, review=True)[0]
    _write(repo, {"books/17/001.json": '{"changed":true}'})
    newer = _commit(repo, "change a chapter after the test")
    assert rc.scan(state, rc.repo_slug(repo), repo, base, newer, review=True)[0] is None


def test_only_a_reviewed_source_branch_in_an_enabled_queue_defers_release_tests(repo, gov, monkeypatch):
    monkeypatch.setattr(gov, "_cleanup_script", lambda _: REPO / "ops/scripts/fleet-land.py")
    monkeypatch.delenv("FLEET_NO_HARNESS_CLEANUP", raising=False)
    _write(repo, {"docs/x.md": "second\n"})
    tip = _unpushed_change(repo)
    base = _git(repo, "rev-parse", "origin/main")
    focused_range = (base, tip)
    main_ref = "refs/heads/main"
    ci_ref = "refs/heads/ci/fleet-landing/must-not-promote"
    assert not gov._landing_owns_release_tests(repo, "done", focused_range, main_ref)
    _git(repo, "config", "fleet.autoland", "true")
    assert gov._landing_owns_release_tests(repo, "done", focused_range, main_ref)
    assert not gov._landing_owns_release_tests(repo, "done", focused_range, ci_ref)
    assert not gov._landing_owns_release_tests(repo, "done", None, main_ref)
    assert not gov._landing_owns_release_tests(repo, "Hold landing: retain for investigation", focused_range, main_ref)
    _git(repo, "switch", "-qc", "ci/fleet-landing/must-not-promote")
    _git(repo, "tag", "ci/fleet-landing/must-not-promote")
    assert _git(repo, "symbolic-ref", "--short", "HEAD") == "heads/ci/fleet-landing/must-not-promote"
    assert not gov._landing_owns_release_tests(repo, "done", focused_range, main_ref)
    assert not gov._landing_owns_release_tests(repo, "done", focused_range, ci_ref)
    _git(repo, "switch", "-q", "--detach", tip)
    assert not gov._landing_owns_release_tests(repo, "done", focused_range, main_ref)


@pytest.mark.parametrize("query", ["config", "symbolic-ref"])
def test_failed_git_status_cannot_delegate_release_tests(repo, gov, monkeypatch, query):
    monkeypatch.setattr(gov, "_cleanup_script", lambda _: REPO / "ops/scripts/fleet-land.py")
    monkeypatch.delenv("FLEET_NO_HARNESS_CLEANUP", raising=False)
    _git(repo, "config", "fleet.autoland", "true")
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {"docs/new.md": "new content\n"})
    tip = _unpushed_change(repo)
    ref = _git(repo, "symbolic-ref", "HEAD")
    assert gov._landing_owns_release_tests(repo, "done", (base, tip), ref)
    real_run = subprocess.run

    def partial_query(cmd, *args, **kwargs):
        result = real_run(cmd, *args, **kwargs)
        if cmd[:1] == ["git"] and query in cmd:
            assert result.returncode == 0 and result.stdout
            return subprocess.CompletedProcess(cmd, 128, result.stdout, "failed after partial output")
        return result

    monkeypatch.setattr(gov.subprocess, "run", partial_query)
    assert not gov._landing_owns_release_tests(repo, "done", (base, tip), ref)


def test_known_bad_the_close_reports_an_uncovered_range_and_refuses_nothing_in_observe_mode(repo, tmp_path, gov):
    _write(repo, {"docs/x.md": "second\n"})
    _unpushed_change(repo)
    gov._TEST_RECEIPT_CHECK = _copy_with_close(tmp_path, False)
    refuse, text = gov._test_receipt_gate(repo, "done")
    assert refuse is False and text.startswith("[observe] no test receipt covers this range"), text
    log = tmp_path / "home" / ".steadfaste-fleet" / "state" / "test-receipts" / "gate-log.jsonl"
    entry = json.loads(log.read_text().splitlines()[-1])
    assert entry["gate"] == "close" and entry["outcome"] == "would-refuse"


def test_known_bad_the_close_refuses_an_uncovered_range_once_the_gate_enforces(repo, tmp_path, gov):
    _write(repo, {"docs/x.md": "second\n"})
    _unpushed_change(repo)
    gov._TEST_RECEIPT_CHECK = _copy_with_close(tmp_path, True)
    refuse, text = gov._test_receipt_gate(repo, "done")
    assert refuse is True and "fleet-test.sh" in text, text
    refuse, text = gov._test_receipt_gate(repo, "done\nKnown limits: tests — the suite needs the lab host\n")
    assert refuse is False and "waived: the suite needs the lab host" in text, text
    refuse, _ = gov._test_receipt_gate(repo, "Known limits: testing is hard")       # not the waiver line
    assert refuse is True


def test_the_close_gate_never_holds_a_lock_for_its_own_failure(repo, tmp_path, gov):
    _write(repo, {"docs/x.md": "second\n"})
    _unpushed_change(repo)
    broken = tmp_path / "broken.py"
    broken.write_text("raise SystemExit(7)\n")
    gov._TEST_RECEIPT_CHECK = broken
    refuse, text = gov._test_receipt_gate(repo, "done")
    assert refuse is False and "did not run (exit 7)" in text, text
    assert gov._test_receipt_gate(tmp_path / "missing", "x") == (False, "")
    assert gov._test_receipt_gate(None, "x") == (False, "")


def test_a_repo_with_nothing_to_push_is_not_asked_for_a_receipt(repo, tmp_path, gov):
    _git(repo, "config", "remote.origin.url", ".")
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))
    assert gov._test_receipt_gate(repo, "done") == (False, "")
