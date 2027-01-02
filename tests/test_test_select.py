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
    assert "which uses src/helper.py" in r["tests"][0]["reasons"][0]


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
    assert r["review_test_files"] == ["tests/test_other1.py"]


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


def test_fleet_full_run_uses_workers_without_narrowing_the_suite(repo, monkeypatch):
    pytest.importorskip("xdist")
    monkeypatch.setenv("STEADFASTE_HEAVY_SLOT_DIR", str(repo.parent / "slots"))
    monkeypatch.delenv("STEADFASTE_HEAVY_SLOT_HELD", raising=False)
    monkeypatch.delenv("STEADFASTE_PROGRESS_ACTIVE", raising=False)
    state = repo.parent / "state"
    _write(repo, {"pytest.ini": "[pytest]\ntestpaths = tests\naddopts = -p fleet_pytest_progress\n"
                                "pythonpath = tests/plugins\n",
                  "tests/plugins/fleet_pytest_progress.py": (REPO / "tests/plugins/fleet_pytest_progress.py").read_text(),
                  "ops/scripts/fleet-land.py": "# Fleet suite fixture\n"})
    lib = repo / "ops/scripts/lib"
    lib.mkdir()
    for name in ("heavy-slot.py", "test-receipt-check.py", "test-select.py", "always-review-paths.txt"):
        (lib / name).symlink_to(LIB.parent / name)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "fleet suite")
    result = _fleet_test(repo, "--full", "--alone", state=state)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "10 passed" in result.stdout
    assert ("workers" in result.stdout) == ((os.cpu_count() or 1) > 2)
    receipts = state / "test-receipts" / repo.name
    receipt, = receipts.glob("*.json")
    record = json.loads(receipt.read_text())
    assert record["head"] == _git(repo, "rev-parse", "HEAD").strip()
    assert record["kind"] == "full" and record["valid"] and record["counts"]["pass"] == 10
    assert record["files_run_fully"] == sorted(p.relative_to(repo).as_posix() for p in (repo / "tests").glob("test_*.py"))
    targeted = _fleet_test(repo, "--full", "--alone", "--", "tests/test_alpha.py", state=state)
    assert targeted.returncode == 0 and "1 passed" in targeted.stdout
    assert "workers" not in targeted.stdout
    _write(repo, {"tests/test_other1.py": "def test_failed():\n    assert False\n"})
    _git(repo, "commit", "-qam", "known failing case")
    failed = _fleet_test(repo, "--full", "--alone", state=state)
    assert failed.returncode == 1 and "1 failed" in failed.stdout
    current = _git(repo, "rev-parse", "HEAD").strip()
    records = [json.loads(path.read_text()) for path in receipts.glob("*.json")]
    failure, = [item for item in records if item["head"] == current]
    assert failure["counts"]["fail"] == 1 and failure["exit_status"] == 1


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize(("status", "payload"), [
    (2, '{"verdict":"targeted","review_test_files":[],"test_files":[],"suite_files":0}'),
    (0, 'not JSON'),
    (0, '{"verdict":"targeted","review_test_files":"tests/test_tool.py","test_files":[],"suite_files":1}'),
    (0, '{"verdict":"targeted","review_test_files":[],"test_files":["tests/test_tool.py"],"suite_files":1}'),
    (0, '{"verdict":"full-required","review_test_files":[],"test_files":[],"suite_files":1}'),
])
def test_review_rejects_failed_or_invalid_selection(repo, tmp_path, dry, status, payload):
    selector = tmp_path / "bad_selector.py"
    selector.write_text("import sys\nfrom pathlib import Path\n"
                        f"Path(sys.argv[sys.argv.index('--json-file') + 1]).write_text({payload!r})\n"
                        f"sys.exit({status})\n")
    env = {**os.environ, "FLEET_TEST_SELECT": str(selector), "FLEET_TEST_PYTHON": sys.executable}
    args = ["bash", str(FLEET_TEST), "--review"]
    if dry:
        args.append("--dry-run")
    run = subprocess.run(args, cwd=repo, capture_output=True, text=True, env=env, timeout=20)
    assert run.returncode == 2, run.stdout + run.stderr
    assert "no configured tests" not in run.stdout


def test_fleet_test_runs_only_the_selected_files(repo):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"scripts/tool.sh": "#!/bin/sh\necho changed\n"})
    out = _fleet_test(repo, "--base", "main", "--", "-q")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "verdict: targeted, 1 of" in out.stdout and "1 passed" in out.stdout


@pytest.mark.parametrize("args", [("--review", "--combine", "main"), ("--combine", "main", "--review")])
def test_fleet_test_rejects_review_and_combine_together(repo, args):
    out = _fleet_test(repo, *args)
    assert out.returncode == 2
    assert "--review does not go with --combine" in out.stderr
    assert not out.stdout


def test_fleet_test_dry_run_runs_nothing(repo):
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"scripts/tool.sh": "#!/bin/sh\necho changed\n"})
    out = _fleet_test(repo, "--base", "main", "--dry-run")
    assert out.returncode == 0 and "tests/test_tool.py" in out.stdout and "passed" not in out.stdout


def test_fleet_test_restores_installed_tools_for_agents_with_a_minimal_path(repo, monkeypatch, tmp_path):
    home_bin = tmp_path / "home" / ".local" / "bin"
    home_bin.mkdir(parents=True)
    tool = home_bin / "fixture-helper"
    tool.write_text("#!/bin/sh\necho ready\n")
    tool.chmod(0o755)
    _git(repo, "checkout", "-q", "-b", "work")
    _write(repo, {"tests/test_tool.py": "import subprocess\n\ndef test_tool():\n"
                  "    assert subprocess.check_output(['fixture-helper'], text=True).strip() == 'ready'\n"})
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    out = _fleet_test(repo, "--base", "main", "--", "-q")
    assert out.returncode == 0 and "1 passed" in out.stdout, out.stdout + out.stderr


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


# ---- known-bad cases from the independent review of cycle 17558 ----

def test_known_bad_a_renamed_file_keeps_its_old_path_in_the_change(repo):
    """ADV-1: git reported only the new name, so tests that still name the old path were not selected."""
    _git(repo, "checkout", "-q", "-b", "work")
    _git(repo, "mv", "scripts/tool.sh", "scripts/renamed.sh")
    _git(repo, "commit", "-q", "-m", "rename")
    changed = ts.changed_paths(repo, "main")
    assert "scripts/tool.sh" in changed and "scripts/renamed.sh" in changed
    r = ts.select(repo, changed)
    assert "tests/test_tool.py" in r["test_files"]
    assert r["verdict"] == "full-required"            # no test names the new path


def test_known_bad_a_renamed_infra_file_is_still_infrastructure(repo):
    _write(repo, {"conftest.py": "# cfg\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "conftest")
    _git(repo, "checkout", "-q", "-b", "work")
    _git(repo, "mv", "conftest.py", "notes.md")
    _git(repo, "commit", "-q", "-m", "hide it")
    r = ts.select(repo, ts.changed_paths(repo, "main"))
    assert r["verdict"] == "full-required" and any("conftest.py" in x for x in r["full_reasons"])


def test_known_bad_a_hyphenated_library_loaded_by_path_selects_its_consumers_tests(repo):
    """ADV-2: the hop ran only for importable Python names, so `write-gate.py` style libraries had none."""
    _write(repo, {"lib/write-gate.py": "X = 1\n",
                  "scripts/consumer.sh": "#!/bin/sh\npython3 lib/write-gate.py\n",
                  "tests/test_gate.py": "GATE = 'lib/write-gate.py'\n\ndef test_g():\n    assert True\n",
                  "tests/test_consumer.py": "C = 'scripts/consumer.sh'\n\ndef test_c():\n    assert True\n"})
    r = ts.select(repo, ["lib/write-gate.py"])
    assert r["test_files"] == ["tests/test_consumer.py", "tests/test_gate.py"], r["tests"]
    assert r["verdict"] == "targeted"


def test_known_bad_no_base_is_full_required_not_a_green_nothing_to_run(tmp_path):
    """ADV-3: a repo whose only branch is `trunk` had no merge base, so a clean tree selected nothing, exit 0."""
    root = tmp_path / "r"
    root.mkdir()
    _git(root, "init", "-q", "-b", "trunk")
    _write(root, {"a.py": "X = 1\n", "tests/test_a.py": "import a\n\ndef test_a():\n    assert a.X\n"})
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "one")
    out = subprocess.run([sys.executable, str(LIB), "--repo", str(root)], capture_output=True, text=True)
    assert out.returncode == 3 and "no base to compare with" in out.stdout, out.stdout + out.stderr
    ok = subprocess.run([sys.executable, str(LIB), "--repo", str(root), "--base", "trunk"], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr


def test_known_bad_two_code_files_with_one_basename_only_the_named_one_is_covered(repo):
    """ADV-4: a test naming a/utils.py also counted as covering b/utils.py."""
    _write(repo, {"a/utils.py": "X = 1\n", "b/utils.py": "X = 2\n",
                  "tests/test_a_utils.py": "P = 'a/utils.py'\n\ndef test_u():\n    assert True\n"})
    assert ts.select(repo, ["a/utils.py"])["verdict"] == "targeted"
    r = ts.select(repo, ["b/utils.py"])
    assert r["verdict"] == "full-required" and any("b/utils.py" in x for x in r["full_reasons"])
    _write(repo, {"tests/test_bare.py": "import utils\n\ndef test_u():\n    assert True\n"})
    r = ts.select(repo, ["b/utils.py"])
    assert "tests/test_bare.py" in r["test_files"] and r["verdict"] == "full-required"   # selected, not proof
    _write(repo, {"tests/test_b.py": "from b import utils\n\ndef test_u():\n    assert True\n"})
    assert ts.select(repo, ["b/utils.py"])["verdict"] == "targeted"


def test_known_bad_a_stale_map_entry_does_not_count_as_coverage(repo):
    """ADV-5: a map line naming a deleted test set covered=True and ran nothing."""
    _write(repo, {"scripts/lonely.sh": "#!/bin/sh\n", "ops/test-map.txt": "scripts/lonely.sh -> tests/test_gone.py\n"})
    r = ts.select(repo, ["scripts/lonely.sh"])
    assert r["verdict"] == "full-required" and any("test_gone.py" in x for x in r["full_reasons"])


def test_a_hub_that_only_lists_the_file_is_not_followed_but_one_that_loads_it_is(repo):
    """Measured 2026-12-24: following every file that mentions the change made 6 of 7 sample paths full-required,
    because the installer and the doctor list every script and are named by ~100 test files each."""
    files = {"lib/write-gate.py": "X = 1\n", "lib/real_dep.py": "Y = 1\n",
             "scripts/installer.sh": "#!/bin/sh\nregister lib/write-gate.py dest\nregister lib/real_dep.py dest\n",
             "scripts/server.py": "from lib import real_dep\n",
             "tests/test_gate.py": "G = 'lib/write-gate.py'\n\ndef test_g():\n    assert True\n",
             "tests/test_dep.py": "G = 'lib/real_dep.py'\n\ndef test_g():\n    assert True\n"}
    for i in range(ts.HUB_TESTS + 1):
        files[f"tests/test_inst{i}.py"] = "I = 'scripts/installer.sh'\n\ndef test_i():\n    assert True\n"
        files[f"tests/test_srv{i}.py"] = "S = 'scripts/server.py'\n\ndef test_s():\n    assert True\n"
    _write(repo, files)
    r = ts.select(repo, ["lib/write-gate.py"])
    assert r["test_files"] == ["tests/test_gate.py"] and r["verdict"] == "targeted"
    assert r["hubs_not_followed"] == [{"file": "scripts/installer.sh", "tests": ts.HUB_TESTS + 1}]
    assert "not followed: scripts/installer.sh" in ts.render(r)
    r = ts.select(repo, ["lib/real_dep.py"])                      # the server imports it: its tests run
    assert "tests/test_srv0.py" in r["test_files"] and "tests/test_inst0.py" not in r["test_files"]


def test_known_bad_a_file_only_a_hub_mentions_is_not_covered(repo):
    files = {"lib/orphan.sh": "#!/bin/sh\n", "scripts/installer.sh": "#!/bin/sh\nregister lib/orphan.sh dest\n"}
    for i in range(ts.HUB_TESTS + 1):
        files[f"tests/test_inst{i}.py"] = "I = 'scripts/installer.sh'\n\ndef test_i():\n    assert True\n"
    _write(repo, files)
    assert ts.select(repo, ["lib/orphan.sh"])["verdict"] == "full-required"


# ---- known-bad cases from the re-review of cycle 17558 (ADV-0-4, second round) ----

def test_known_bad_an_ambiguous_consumer_link_is_not_coverage(repo):
    _write(repo, {"a/utils.py": "X = 1\n", "b/utils.py": "X = 2\n", "a/app.py": "import utils\n",
                  "tests/test_app.py": "P = 'a/app.py'\n\ndef test_a():\n    assert True\n"})
    r = ts.select(repo, ["b/utils.py"])
    assert "tests/test_app.py" in r["test_files"] and r["verdict"] == "full-required"
    _write(repo, {"a/app.py": "from b import utils\n"})
    assert ts.select(repo, ["b/utils.py"])["verdict"] == "targeted"


def test_known_bad_a_root_file_is_not_named_by_a_nested_path_with_its_name(repo):
    _write(repo, {"utils.py": "X = 1\n", "a/utils.py": "X = 2\n",
                  "tests/test_nested.py": "P = 'a/utils.py'\n\ndef test_a():\n    assert True\n"})
    assert ts.select(repo, ["utils.py"])["verdict"] == "full-required"
    assert ts.select(repo, ["a/utils.py"])["verdict"] == "targeted"


def test_known_bad_two_files_sharing_parent_and_basename(repo):
    _write(repo, {"x/scripts/run.sh": "#!/bin/sh\n", "y/scripts/run.sh": "#!/bin/sh\n",
                  "tests/test_x.py": "P = 'x/scripts/run.sh'\n\ndef test_a():\n    assert True\n",
                  "tests/test_short.py": "P = 'scripts/run.sh'\n\ndef test_a():\n    assert True\n"})
    r = ts.select(repo, ["y/scripts/run.sh"])
    assert r["verdict"] == "full-required" and "tests/test_short.py" in r["test_files"]
    assert ts.select(repo, ["x/scripts/run.sh"])["verdict"] == "targeted"


def test_an_absolute_or_prefixed_path_still_names_the_file(repo):
    _write(repo, {"a/utils.py": "X = 1\n", "b/utils.py": "X = 2\n",
                  "tests/test_abs.py": "P = '/srv/checkout/b/utils.py'\n\ndef test_a():\n    assert True\n"})
    assert ts.select(repo, ["b/utils.py"])["verdict"] == "targeted"
    assert ts.select(repo, ["a/utils.py"])["verdict"] == "full-required"


def test_grouped_keys_match_only_complete_literals_and_keep_deleted_paths(repo):
    paths = ["a/001.json", "b/002.json", "old/001.json"]
    files = paths[:2] + ["reader.py", "tests/test_reader.py"]
    _write(repo, {"reader.py": "P = 'a/001.json'; Q = '002.jsonx'", "tests/test_reader.py": "import reader"})
    result = ts.select(repo, paths, files=files, durations={})
    assert result["tests"] == [{"file": "tests/test_reader.py", "reasons": [
        "names reader.py, which uses a/001.json", "names reader.py, which uses old/001.json"]}]
    assert [r.split(":")[0] for r in result["full_reasons"][:-1]] == paths[1:]


def test_repeated_chapters_share_source_search_but_not_coverage(repo, monkeypatch):
    chapters = [f"books/{i}/001.json" for i in range(1200)]
    files = chapters + ["reader.py", "tests/test_reader.py", "tests/test_exact.py"]
    _write(repo, {"reader.py": "P = '001.json'", "tests/test_reader.py": "import reader",
                  "tests/test_exact.py": "P = '/checkout/books/17/001.json'"})
    # A bare name selects the reader's tests for every chapter. Only the exact
    # path proves coverage. Count searches instead of relying on a wall clock.
    searches = []
    original = ts._exact_paths

    def count(text, name, group):
        searches.append(name)
        return original(text, name, group)

    monkeypatch.setattr(ts, "_exact_paths", count)
    result = ts.select(repo, chapters, files=files, durations={})
    assert result["test_files"] == ["tests/test_exact.py", "tests/test_reader.py"]
    assert result["full_reasons"][:-1] == [
        f"{p}: no test names it and ops/test-map.txt has no entry for it" for p in chapters if p != chapters[17]]
    assert searches.count("001.json") == 2


def test_summary_only_changes_the_human_report():
    result = {
        "changed": ["a.py"], "verdict": "full-required", "full_reasons": ["reason"],
        "tests": [{"file": "tests/test_a.py", "reasons": ["imports a"]}],
        "hubs_not_followed": [{"file": "scripts/b.sh", "tests": 80}],
    }
    assert "tests/test_a.py" in ts.render(result)
    assert ts.render(result, summary=True).splitlines() == [
        "changed paths: 1", "verdict: FULL RUN REQUIRED", "  - reason",
    ]
