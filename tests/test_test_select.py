"""The test selector and the fleet-test command (operator 2026-12-24: smaller test runs by default, a full run only
when it is needed).

Known-bad cases, each a way a selector quietly lets an untested change through or wastes the host:
  * a changed code file that no test names came back as "targeted, nothing to run" (it must be full-required);
  * a conftest.py or plugin change ran only the tests that name it (it changes every test: full-required);
  * `test_heavy_slot.py` counted as naming a file called `slot.py` (a basename must not match inside a longer name);
  * a file that a tested module imports selected nothing (one import hop);
  * uncommitted and untracked files were left out of the changed paths;
  * a selection close to the whole suite still ran as "targeted";
  * a full run in a clean worktree silently tested the uncommitted tree, or left its worktree behind.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "ops/scripts/lib/test-select.py"
FLEET_TEST = REPO / "ops/scripts/fleet-test.sh"


def _load():
    spec = importlib.util.spec_from_file_location("test_select_under_test", LIB)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ts = _load()


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "admin@client-domain.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "admin@client-domain.com"}
    return subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args], check=True,
                          capture_output=True, text=True, env=env).stdout


def _write(repo: Path, files: dict) -> None:
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


BASE_FILES = {
    "pytest.ini": "[pytest]\ntestpaths = tests\n",
    "src/alpha.py": "from src import helper\n\ndef a():\n    return helper.h()\n",
    "src/helper.py": "def h():\n    return 1\n",
    "src/__init__.py": "",
    "src/lonely.py": "def nobody_tests_me():\n    return 0\n",
    "src/slot.py": "X = 1\n",
    "scripts/tool.sh": "#!/bin/sh\necho hi\n",
    "docs/guide.md": "# guide\n",
    "docs/README.md": "# docs\n",
    "README.md": "# top\n",
    "tests/test_alpha.py": "from src.alpha import a\n\ndef test_a():\n    assert a() == 1\n",
    "tests/test_tool.py": "TOOL = 'scripts/tool.sh'\n\ndef test_tool():\n    assert TOOL\n",
    "tests/test_heavy_slot.py": "def test_x():\n    assert True  # names nothing\n",
    "tests/test_docs.py": "def test_d():\n    assert 'docs/README.md'\n",
    "tests/test_contract.py": "def test_c():\n    assert True\n",
    "tests/test_other1.py": "def test_o():\n    assert True\n",
    "tests/test_other2.py": "def test_o():\n    assert True\n",
    "tests/test_other3.py": "def test_o():\n    assert True\n",
    "tests/test_other4.py": "def test_o():\n    assert True\n",
    "tests/test_other5.py": "def test_o():\n    assert True\n",
    "tests/conftest.py": "",
    "templates/test_template.py": "def test_t():\n    assert True\n",
}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv("STEADFASTE_PROGRESS_HISTORY", raising=False)
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _write(r, BASE_FILES)
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "base")
    return r


def _select(repo, *paths, durations=None):
    return ts.select(repo, sorted(paths), durations=durations if durations is not None else {})


# ── selection rules ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_changed_test_file_selects_itself(repo):
    r = _select(repo, "tests/test_other1.py")
    assert r["verdict"] == "targeted" and r["test_files"] == ["tests/test_other1.py"]
    assert r["tests"][0]["reasons"] == ["changed test file"]


def test_reference_by_path_and_by_import(repo):
    assert _select(repo, "scripts/tool.sh")["test_files"] == ["tests/test_tool.py"]
    assert _select(repo, "src/alpha.py")["test_files"] == ["tests/test_alpha.py"]


def test_one_import_hop(repo):
    """helper.py is named by no test; alpha.py imports it and test_alpha imports alpha."""
    r = _select(repo, "src/helper.py")
    assert r["verdict"] == "targeted" and r["test_files"] == ["tests/test_alpha.py"]
    assert "which imports src/helper.py" in r["tests"][0]["reasons"][0]


def test_known_bad_unreferenced_code_file_is_full_required(repo):
    r = _select(repo, "src/lonely.py")
    assert r["verdict"] == "full-required"
    assert "no test names it" in r["full_reasons"][0]


def test_known_bad_basename_inside_a_longer_name_does_not_count(repo):
    """tests/test_heavy_slot.py must not count as naming src/slot.py."""
    r = _select(repo, "src/slot.py")
    assert r["test_files"] == [] and r["verdict"] == "full-required"


@pytest.mark.parametrize("path", ["tests/conftest.py", "conftest.py", "pytest.ini", "tests/plugins/p.py",
                                  "requirements.txt", "ops/install/requirements-dev.txt", "ops/test-map.txt",
                                  "ops/scripts/lib/test-select.py", "ops/scripts/lib/heavy-slot.py"])
def test_known_bad_test_infrastructure_is_full_required(repo, path):
    r = _select(repo, path, "scripts/tool.sh")
    assert r["verdict"] == "full-required" and "test infrastructure" in r["full_reasons"][0]


def test_docs_never_force_a_full_run_but_select_tests_that_name_them(repo):
    r = _select(repo, "docs/guide.md")
    assert r["verdict"] == "targeted" and r["test_files"] == []
    assert _select(repo, "docs/README.md")["test_files"] == ["tests/test_docs.py"]


def test_shared_doc_basename_needs_its_folder(repo):
    """README.md exists twice: a test naming docs/README.md is not selected for another folder's README.md."""
    _write(repo, {"other/README.md": "# x\n"})
    assert _select(repo, "other/README.md")["test_files"] == []


def test_test_files_outside_testpaths_are_not_selected(repo):
    r = _select(repo, "templates/test_template.py")
    assert "templates/test_template.py" not in r["test_files"]


def test_deleted_test_file_selects_nothing_and_is_not_an_uncovered_code_file(repo):
    (repo / "tests/test_other5.py").unlink()
    r = _select(repo, "tests/test_other5.py")
    assert r["verdict"] == "targeted" and r["test_files"] == []


# ── the repo's own map ───────────────────────────────────────────────────────────────────────────────────────────────

def test_map_glob_covers_a_file_and_always_tests_ride_along(repo):
    _write(repo, {"ops/test-map.txt": "# map\nsrc/lonely.py -> tests/test_other1.py\nalways: tests/test_contract.py\n"})
    r = _select(repo, "src/lonely.py")
    assert r["verdict"] == "targeted"
    assert r["test_files"] == ["tests/test_contract.py", "tests/test_other1.py"]


def test_always_tests_do_not_run_when_nothing_changed(repo):
    _write(repo, {"ops/test-map.txt": "always: tests/test_contract.py\n"})
    assert _select(repo)["test_files"] == []


def test_check_map_finds_a_missing_file_and_a_broken_budget(repo, monkeypatch):
    _write(repo, {"ops/test-map.txt": "src/*.py -> tests/test_gone.py\nalways: tests/test_contract.py\n"})
    assert any("test_gone.py, which does not exist" in p for p in ts.check_map(repo))
    _write(repo, {"ops/test-map.txt": "always: tests/test_contract.py\n",
                  ".pytest_durations.json": json.dumps({"tests/test_contract.py::test_c": 45.0})})
    assert any("over its 30 s budget" in p for p in ts.check_map(repo))
    _write(repo, {".pytest_durations.json": json.dumps({"tests/test_contract.py::test_c": 2.0})})
    assert ts.check_map(repo) == []


def test_rules_hash_changes_with_the_map(repo):
    before = ts.rules_hash(repo)
    _write(repo, {"ops/test-map.txt": "always: tests/test_contract.py\n"})
    assert ts.rules_hash(repo) != before


# ── the 40% rule and estimates ───────────────────────────────────────────────────────────────────────────────────────

def test_known_bad_selection_near_the_whole_suite_is_full_required(repo):
    durations = {f"tests/test_other{i}.py": 1.0 for i in range(1, 6)}
    durations.update({"tests/test_alpha.py": 100.0, "tests/test_tool.py": 1.0})
    r = _select(repo, "src/alpha.py", durations=durations)
    assert r["verdict"] == "full-required" and "over the 40% limit" in r["full_reasons"][0]
    durations["tests/test_alpha.py"] = 1.0
    r = _select(repo, "src/alpha.py", durations=durations)
    assert r["verdict"] == "targeted" and r["lane_hint"] == "quick" and r["estimate_s"] == 1.0


def test_without_durations_the_share_of_test_files_is_used(repo):
    r = _select(repo, *[f"tests/test_other{i}.py" for i in range(1, 6)])
    assert r["verdict"] == "full-required" and "share of test files" in r["full_reasons"][0]


def test_durations_come_from_the_main_checkout_in_a_worktree(repo, tmp_path):
    _write(repo, {".pytest_durations.json": json.dumps({"tests/test_alpha.py::test_a": 7.5})})
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "--detach", str(wt), "HEAD")
    assert ts.load_durations(wt) == {"tests/test_alpha.py": 7.5}


# ── changed paths from git ───────────────────────────────────────────────────────────────────────────────────────────

def test_known_bad_changed_paths_include_committed_staged_unstaged_and_untracked(repo):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"src/alpha.py": "# committed\n"})
    _git(repo, "commit", "-q", "-am", "c")
    _write(repo, {"src/helper.py": "# staged\n", "scripts/tool.sh": "# unstaged\n", "src/new.py": "# untracked\n"})
    _git(repo, "add", "src/helper.py")
    assert ts.changed_paths(repo, "main") == ["scripts/tool.sh", "src/alpha.py", "src/helper.py", "src/new.py"]


def test_cli_exit_codes_and_json(repo):
    def run(*args):
        return subprocess.run([sys.executable, str(LIB), "--repo", str(repo), *args], capture_output=True, text=True)
    ok = run("--paths", "scripts/tool.sh", "--json")
    assert ok.returncode == 0 and json.loads(ok.stdout)["test_files"] == ["tests/test_tool.py"]
    full = run("--paths", "src/lonely.py")
    assert full.returncode == 3 and "FULL RUN REQUIRED" in full.stdout
    assert run("--paths").returncode == 0
    assert run("--base", "no-such-ref").returncode == 2


# ── fleet-test ───────────────────────────────────────────────────────────────────────────────────────────────────────

def _fleet_test(repo, *args, state=None):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTEST_", "STEADFASTE_PROGRESS", "FLEET_TEST_"))}
    env.update({"FLEET_TEST_PYTHON": sys.executable})
    if state:
        env["STEADFASTE_STATE_DIR"] = str(state)
    return subprocess.run(["bash", str(FLEET_TEST), *args], cwd=repo, capture_output=True, text=True, env=env,
                          timeout=110)


def test_fleet_test_runs_only_the_selected_files(repo):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"scripts/tool.sh": "#!/bin/sh\necho changed\n"})
    out = _fleet_test(repo, "--base", "main", "--", "-q")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "verdict: targeted, 1 of" in out.stdout and "1 passed" in out.stdout


def test_fleet_test_dry_run_runs_nothing(repo):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"scripts/tool.sh": "#!/bin/sh\necho changed\n"})
    out = _fleet_test(repo, "--base", "main", "--dry-run")
    assert out.returncode == 0 and "tests/test_tool.py" in out.stdout and "passed" not in out.stdout


def test_fleet_test_nothing_to_run_for_a_docs_change(repo):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"docs/guide.md": "# changed\n"})
    out = _fleet_test(repo, "--base", "main")
    assert out.returncode == 0 and "nothing to run" in out.stdout


def test_known_bad_full_required_with_a_dirty_tree_stops_instead_of_testing_the_wrong_tree(repo):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"src/lonely.py": "def changed():\n    return 2\n"})
    out = _fleet_test(repo, "--base", "main")
    assert out.returncode == 3 and "uncommitted changes" in out.stderr and "passed" not in out.stdout


def test_full_run_uses_a_clean_worktree_of_head_and_removes_it(repo):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"src/lonely.py": "def changed():\n    return 2\n"})
    _git(repo, "commit", "-q", "-am", "lonely")
    # an uncommitted break: a clean-worktree run must not see it
    _write(repo, {"tests/test_alpha.py": "def test_a():\n    assert False\n"})
    out = _fleet_test(repo, "--base", "main", "--full", "--", "-q")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "tests HEAD only" in out.stderr and "10 passed" in out.stdout
    assert _git(repo, "worktree", "list").count("\n") == 1, "the temporary worktree must be removed"
    in_place = _fleet_test(repo, "--base", "main", "--full", "--in-place", "--", "-q")
    assert in_place.returncode == 1 and "1 failed" in in_place.stdout


def test_full_required_and_clean_tree_starts_the_full_run(repo):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"src/lonely.py": "def changed():\n    return 2\n"})
    _git(repo, "commit", "-q", "-am", "lonely")
    out = _fleet_test(repo, "--base", "main", "--", "-q")
    assert out.returncode == 0 and "FULL RUN REQUIRED" in out.stdout and "10 passed" in out.stdout


def test_escape_is_recorded_when_a_full_run_fails_on_a_test_the_selection_missed(repo, tmp_path):
    # main already holds a test that reads tool.sh without naming it, so the selector cannot see the link
    _write(repo, {"tests/test_other1.py": "import pathlib\n\ndef test_o():\n"
                                          "    assert 'changed' not in pathlib.Path('scripts', 'tool' + '.sh').read_text()\n"})
    _git(repo, "commit", "-q", "-am", "hidden link")
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"scripts/tool.sh": "#!/bin/sh\necho changed\n"})
    _git(repo, "commit", "-q", "-am", "tool only")
    state = tmp_path / "state"
    out = _fleet_test(repo, "--base", "main", "--full", "--", "-q", state=state)
    assert out.returncode == 1 and "ESCAPE recorded" in out.stderr, out.stdout + out.stderr
    rec = json.loads((state / "test-select/escapes.jsonl").read_text().splitlines()[-1])
    assert rec["missed"] == ["tests/test_other1.py"] and rec["selected"] == ["tests/test_tool.py"]


def test_no_escape_when_the_failing_test_was_selected(repo, tmp_path):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"scripts/tool.sh": "#!/bin/sh\necho changed\n",
                  "tests/test_tool.py": "TOOL = 'scripts/tool.sh'\n\ndef test_tool():\n    assert False\n"})
    _git(repo, "commit", "-q", "-am", "break")
    state = tmp_path / "state"
    out = _fleet_test(repo, "--base", "main", "--full", "--in-place", "--", "-q", state=state)
    assert out.returncode == 1 and not (state / "test-select/escapes.jsonl").exists()


def test_fleet_test_usage_errors(repo, tmp_path):
    assert _fleet_test(repo, "--in-place").returncode == 2
    assert _fleet_test(repo, "--bogus").returncode == 2
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _fleet_test(plain).returncode == 2


# ── wiring in this repo ──────────────────────────────────────────────────────────────────────────────────────────────

def test_both_files_are_deployed_by_fleet_update():
    text = (REPO / "ops/scripts/fleet-update.sh").read_text()
    assert '"ops/scripts/lib/test-select.py"' in text and '"ops/scripts/fleet-test.sh"' in text


def test_this_repos_map_is_valid():
    assert ts.check_map(REPO) == []


def test_instructions_name_the_targeted_default():
    skill = (REPO / "skills/software-development/change-test-loop/SKILL.md").read_text()
    agents = (REPO / "AGENTS.md").read_text()
    for text in (skill, agents):
        assert "fleet-test" in text and "full run" in text.lower()
    assert "Establish Baseline" not in skill, "the per-change full baseline run is gone"
