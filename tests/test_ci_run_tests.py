"""ops/scripts/ci-run-tests.sh: what the CI box runs for one push.

The script's promises, each driven here in a throwaway git repository with a stand-in selector and a
stand-in pytest (nothing here runs the real suite):
  * a change is tested with exactly the test files the selector lists;
  * the full suite runs when the selector requires it, when asked, and when there is nothing to diff;
  * pytest's exit status is the script's exit status, through the copy to the log;
  * a selector that failed, or whose answer cannot be read, is exit 2 and never "nothing to run".

Run: ~/.steadfaste-fleet/venv/bin/python -m pytest tests/test_ci_run_tests.py -q
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "ops" / "scripts" / "ci-run-tests.sh"

# Stand-in interpreter: `-m pytest ARGS` records ARGS and exits as told; `<selector> ...` writes the
# scenario's answer to --json-file and exits as told; `- FILE RC` (the script's own reader) runs for real.
FAKE_PY = textwrap.dedent(
    '''\
    #!{python}
    import json, os, subprocess, sys
    d = os.environ["FAKE_DIR"]
    sc = json.load(open(os.path.join(d, "scenario.json")))
    a = sys.argv[1:]
    if a[:2] == ["-m", "pytest"]:
        with open(os.path.join(d, "pytest.calls"), "a") as fh:
            fh.write(json.dumps(a[2:]) + "\\n")
        print("===== 3 passed in 0.10s =====")
        sys.exit(sc.get("pytest_rc", 0))
    if a[:1] == ["-c"]:              # "is pytest-xdist installed?"
        sys.exit(0 if sc.get("xdist", True) else 1)
    if a and a[0] == "-":
        sys.exit(subprocess.run([{python!r}, *a], stdin=sys.stdin).returncode)
    with open(os.path.join(d, "select.calls"), "a") as fh:
        fh.write(json.dumps(a) + "\\n")
    out = a[a.index("--json-file") + 1]
    if "select_text" in sc:
        open(out, "w").write(sc["select_text"])
    elif "select" in sc:
        json.dump(sc["select"], open(out, "w"))
    sys.exit(sc.get("select_rc", 0))
    '''
)


def git(cwd: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    env.pop("GIT_DIR", None)
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


class Checkout:
    """Two commits; origin/main points at the first, HEAD at the second."""

    def __init__(self, tmp: Path):
        self.work = tmp / "work"
        self.fake = tmp / "fake"
        self.fake.mkdir()
        git(tmp, "init", "-q", "-b", "main", str(self.work))
        (self.work / "a.txt").write_text("one\n")
        git(self.work, "add", "a.txt")
        git(self.work, "commit", "-q", "-m", "base")
        self.base = git(self.work, "rev-parse", "HEAD")
        git(self.work, "update-ref", "refs/remotes/origin/main", self.base)
        (self.work / "a.txt").write_text("two\n")
        git(self.work, "commit", "-q", "-am", "change")
        self.head = git(self.work, "rev-parse", "HEAD")
        self.py = tmp / "fakepy"
        self.py.write_text(FAKE_PY.format(python=sys.executable))
        self.py.chmod(self.py.stat().st_mode | stat.S_IEXEC)
        self.output = tmp / "github_output"
        self.scenario(select={"verdict": "targeted", "test_files": ["tests/test_a.py", "tests/test_b.py"]})

    def scenario(self, **kw):
        for f in self.fake.glob("*.calls"):
            f.unlink()
        (self.fake / "scenario.json").write_text(json.dumps(kw))

    def run(self, *args: str, **extra: str):
        env = dict(os.environ, FAKE_DIR=str(self.fake), CI_RUN_TESTS_PYTHON=str(self.py),
                   GITHUB_OUTPUT=str(self.output), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        env.pop("GIT_DIR", None)
        env.pop("CI_RUN_TESTS_WORKERS", None)
        env.update(extra)
        self.output.write_text("")
        return subprocess.run(["bash", str(SCRIPT), *args], cwd=self.work, env=env,
                              capture_output=True, text=True, timeout=60)

    def calls(self, kind: str) -> list[list[str]]:
        p = self.fake / f"{kind}.calls"
        return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []

    def pytest_targets(self) -> list[list[str]]:
        return [[a for a in call if a.endswith((".py", "/"))] for call in self.calls("pytest")]


@pytest.fixture
def co(tmp_path: Path) -> Checkout:
    return Checkout(tmp_path)


FULL = [["tests/", "core/governance/tests/"]]


def test_a_change_is_tested_with_exactly_the_files_the_selector_lists(co: Checkout):
    done = co.run("--mode", "auto", "--base", co.base)
    assert done.returncode == 0, done.stderr
    assert co.pytest_targets() == [["tests/test_a.py", "tests/test_b.py"]]
    assert f"ci-run-tests: kind=targeted files=2 base={co.base}" in done.stdout
    assert co.output.read_text() == "kind=targeted\n"
    (sel,) = co.calls("select")
    assert sel[sel.index("--base") + 1] == co.base
    assert (co.work / "pytest.log").read_text().strip().endswith("=====")


def test_the_selector_asking_for_a_full_run_gets_one(co: Checkout):
    co.scenario(select={"verdict": "full-required", "test_files": ["tests/test_a.py"]}, select_rc=3)
    done = co.run("--mode", "auto", "--base", co.base)
    assert done.returncode == 0, done.stderr
    assert co.pytest_targets() == FULL
    assert "kind=full reason=selector-requires-it" in done.stdout
    assert co.output.read_text() == "kind=full\n"


def test_full_mode_never_asks_the_selector(co: Checkout):
    done = co.run("--mode", "full")
    assert done.returncode == 0, done.stderr
    assert co.pytest_targets() == FULL and co.calls("select") == []
    assert co.output.read_text() == "kind=full\n"


@pytest.mark.parametrize("mode_args", [("--mode", "full"), ("--mode", "auto", "--base", "BASE")])
def test_known_bad_a_failing_pytest_fails_the_script_through_the_log_copy(co: Checkout, mode_args):
    """Without the pipe's own status the copy to the log would turn every failure into exit 0."""
    co.scenario(select={"verdict": "targeted", "test_files": ["tests/test_a.py"]}, pytest_rc=1)
    done = co.run(*[co.base if a == "BASE" else a for a in mode_args])
    assert done.returncode == 1, (done.stdout, done.stderr)
    assert co.calls("pytest"), "pytest must have run"


def test_pytest_keeps_going_past_a_file_that_cannot_be_imported(co: Checkout):
    co.run("--mode", "auto", "--base", co.base)
    assert "--continue-on-collection-errors" in co.calls("pytest")[0]


@pytest.mark.parametrize("scenario", [
    {"select_rc": 2},                                                              # usage or git error
    {"select_rc": 1},                                                              # crashed
    {"select_rc": 0},                                                              # said fine, wrote nothing
    {"select_rc": 0, "select_text": "not json"},
    {"select_rc": 0, "select": {"verdict": "targeted"}},                           # no file list
    {"select_rc": 0, "select": {"verdict": "full-required", "test_files": []}},    # answer and status disagree
    {"select_rc": 3, "select": {"verdict": "targeted", "test_files": []}},
    {"select_rc": 0, "select": {"verdict": "targeted", "test_files": ["--collect-only"]}},   # an option, not a file
    {"select_rc": 0, "select": {"verdict": "maybe", "test_files": []}},
])
def test_known_bad_a_selector_that_could_not_answer_is_never_nothing_to_run(co: Checkout, scenario):
    co.scenario(**scenario)
    done = co.run("--mode", "auto", "--base", co.base)
    assert done.returncode == 2, (done.stdout, done.stderr)
    assert co.calls("pytest") == [] and "nothing was tested" in done.stderr
    assert "NOTHING TO RUN" not in done.stdout


def test_a_change_no_test_covers_says_nothing_to_run(co: Checkout):
    co.scenario(select={"verdict": "targeted", "test_files": []})
    done = co.run("--mode", "auto", "--base", co.base)
    assert done.returncode == 0, done.stderr
    assert co.calls("pytest") == []
    assert f"ci-run-tests: kind=nothing base={co.base}" in done.stdout and "NOTHING TO RUN" in done.stdout
    assert co.output.read_text() == "kind=nothing\n"


@pytest.mark.parametrize("base", ["", "0000000000000000000000000000000000000000", "no-such-ref",
                                  "1234567890123456789012345678901234567890"])
def test_a_base_that_is_no_commit_here_falls_back_to_main(co: Checkout, base: str):
    done = co.run("--mode", "auto", "--base", base)
    assert done.returncode == 0, done.stderr
    (sel,) = co.calls("select")
    assert sel[sel.index("--base") + 1] == co.base       # origin/main
    assert co.pytest_targets() == [["tests/test_a.py", "tests/test_b.py"]]


def test_nothing_to_diff_is_a_full_run(co: Checkout):
    done = co.run("--mode", "auto", "--base", co.head)
    assert done.returncode == 0, done.stderr
    assert co.pytest_targets() == FULL and co.calls("select") == []
    assert "kind=full reason=nothing-to-diff" in done.stdout


def test_no_main_to_compare_with_is_a_full_run(co: Checkout):
    git(co.work, "update-ref", "-d", "refs/remotes/origin/main")
    done = co.run("--mode", "auto", "--base", "")
    assert done.returncode == 0, done.stderr
    assert co.pytest_targets() == FULL and "kind=full reason=no-base-commit" in done.stdout


@pytest.mark.parametrize("args", [(), ("--mode", "sometimes"), ("--mode",), ("--mode", "auto", "--what")])
def test_bad_options_run_nothing(co: Checkout, args):
    done = co.run(*args)
    assert done.returncode == 2 and co.calls("pytest") == [] and co.calls("select") == []


def test_the_real_selector_answers_in_the_shape_the_script_reads(tmp_path: Path):
    """The stand-in above is only as good as its shape: ask the real selector once."""
    out = tmp_path / "sel.json"
    done = subprocess.run([sys.executable, str(REPO / "ops/scripts/lib/test-select.py"), "--repo", str(REPO),
                           "--paths", "ops/scripts/ci-run-tests.sh", "--json-file", str(out)],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    answer = json.loads(out.read_text())
    assert answer["verdict"] == "targeted"
    assert "tests/test_ci_run_tests.py" in answer["test_files"]


def workers(co: Checkout) -> list[str]:
    (call,) = co.calls("pytest")
    return call[call.index("-n"):][:4] if "-n" in call else []


def test_the_full_suite_runs_on_several_workers_and_keeps_each_file_whole(co: Checkout):
    assert co.run("--mode", "full", CI_RUN_TESTS_WORKERS="2").returncode == 0
    assert workers(co) == (["-n", "2", "--dist", "loadfile"] if os.cpu_count() > 1 else [])


@pytest.mark.parametrize("count, parallel", [(19, False), (20, True)])
def test_a_small_selection_starts_no_workers(co: Checkout, count, parallel):
    co.scenario(select={"verdict": "targeted", "test_files": [f"tests/test_{i}.py" for i in range(count)]})
    assert co.run("--mode", "auto", "--base", co.base, CI_RUN_TESTS_WORKERS="2").returncode == 0
    assert bool(workers(co)) == (parallel and os.cpu_count() > 1)
    assert len(co.pytest_targets()[0]) == count


def test_one_process_when_asked_and_when_xdist_is_missing(co: Checkout):
    assert co.run("--mode", "full", CI_RUN_TESTS_WORKERS="1").returncode == 0
    assert workers(co) == []
    co.scenario(xdist=False)
    done = co.run("--mode", "full", CI_RUN_TESTS_WORKERS="2")
    assert done.returncode == 0 and workers(co) == [] and co.pytest_targets() == FULL
    assert os.cpu_count() == 1 or "pytest-xdist is not installed" in done.stderr


def test_known_bad_a_worker_count_that_is_no_number_does_not_stop_the_run(co: Checkout):
    done = co.run("--mode", "full", CI_RUN_TESTS_WORKERS="lots")
    assert done.returncode == 0 and "must be a number" in done.stderr
    assert co.pytest_targets() == FULL
