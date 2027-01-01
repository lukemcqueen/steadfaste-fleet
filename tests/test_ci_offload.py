"""ops/scripts/ci-offload.sh: push a commit to a ci/ branch, wait for the CI box, report.

The helper's one promise is its exit status: 0 only when the run for the exact
commit pushed completed with conclusion success AND a passed count above zero
was read from its log. Every other outcome has its own non-zero status. Each
of those is driven here against a real git repository with a local bare
remote, and a stand-in `gh` that answers from a scenario file and records
every call. Nothing here reaches GitHub.

What these tests cannot show: that the real `gh` output has the shape the
stand-in gives. Only a real round trip against the CI box covers that; see
docs/design/ci-branch-offload-plan.md for whether one has been made.
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HELPER = REPO / "ops" / "scripts" / "ci-offload.sh"
UPDATE_SH = REPO / "ops" / "scripts" / "fleet-update.sh"

FAKE_GH = textwrap.dedent(
    '''\
    #!{python}
    """Stand-in for gh: answers `run list`, `run view --json`, `run view --log` from a scenario."""
    import json, os, sys
    d = os.environ["FAKE_GH_DIR"]
    args = sys.argv[1:]
    with open(os.path.join(d, "calls.log"), "a") as fh:
        fh.write(" ".join(args) + "\\n")
    sc = json.load(open(os.path.join(d, "scenario.json")))
    def nth(key):
        seq = sc.get(key) or []
        cfile = os.path.join(d, key + ".count")
        n = int(open(cfile).read()) if os.path.exists(cfile) else 0
        open(cfile, "w").write(str(n + 1))
        if not seq:
            return None
        return seq[min(n, len(seq) - 1)]
    if args[:2] == ["run", "list"]:
        cfile = os.path.join(d, "list_calls.count")
        calls = int(open(cfile).read()) if os.path.exists(cfile) else 0
        open(cfile, "w").write(str(calls + 1))
        if sc.get("list_fails") or calls >= sc.get("list_fails_from", 10 ** 9):
            sys.stderr.write("HTTP 401: bad credentials\\n"); sys.exit(1)
        print(json.dumps(nth("list") or []))
    elif args[:2] == ["run", "view"] and "--log" in args:
        if sc.get("log_fails"):
            sys.stderr.write("log not found\\n"); sys.exit(1)
        sys.stdout.write(sc.get("log", ""))
    elif args[:2] == ["run", "view"]:
        once = os.path.join(d, "on_view.done")
        if sc.get("on_view") and not os.path.exists(once):
            import subprocess
            open(once, "w").close()
            subprocess.run(sc["on_view"], check=True)
        if sc.get("view_fails"):
            sys.stderr.write("HTTP 502\\n"); sys.exit(1)
        print(json.dumps(nth("view") or {{}}))
    else:
        sys.stderr.write("fake gh: unexpected call: %r\\n" % (args,)); sys.exit(97)
    '''
)

GREEN_LOG = (
    "pytest — full suite\tRun tests\t2026-12-24T06:21:19Z tests/test_a.py ....\n"
    "pytest — full suite\tRun tests\t2026-12-24T06:21:19Z "
    "========== 7759 passed, 168 skipped, 3 warnings in 1975.09s (0:32:55) ==========\n"
)
RED_LOG = (
    "pytest — full suite\tRun tests\t2026-12-24T06:21:19Z FAILED tests/test_a.py::test_one - AssertionError\n"
    "pytest — full suite\tRun tests\t2026-12-24T06:21:19Z FAILED tests/test_b.py::test_two[x] - ValueError: no\n"
    "pytest — full suite\tRun tests\t2026-12-24T06:21:19Z "
    "===== 2 failed, 7757 passed, 168 skipped in 1900.00s (0:31:40) =====\n"
)
REFUSED_LOG = (
    "pytest — full suite\tSet up runner\t2026-12-24T06:21:19Z ci job gate: refused (ref refs/heads/ci-x). "
    "This runner takes only a push or a manual run on refs/heads/main or refs/heads/ci/<name> of o/r.\n"
)
NOTHING_LOG = (
    "pytest — full suite\tRun tests\t2026-12-24T06:21:19Z ===== no tests ran in 0.50s =====\n"
)


def git(cwd: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


class Box:
    """A work repo with one commit ahead of its bare remote's main, plus the stand-in gh."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.remote = tmp / "origin.git"
        self.work = tmp / "work"
        self.fake = tmp / "fake"
        self.bin = tmp / "bin"
        git(tmp, "init", "-q", "--bare", "-b", "main", str(self.remote))
        git(tmp, "init", "-q", "-b", "main", str(self.work))
        git(self.work, "remote", "add", "origin", str(self.remote))
        # No identity made up from the host name: a host without one (the CI box) and this one act alike.
        git(self.work, "config", "user.useConfigOnly", "true")
        (self.work / "a.txt").write_text("one\n")
        git(self.work, "add", "a.txt")
        git(self.work, "commit", "-q", "-m", "base")
        git(self.work, "push", "-q", "origin", "main")
        (self.work / "a.txt").write_text("two\n")
        git(self.work, "commit", "-q", "-am", "work to test")
        self.sha = git(self.work, "rev-parse", "HEAD")
        self.branch = f"ci/tester/{self.sha[:12]}"
        self.fake.mkdir()
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH.format(python=sys.executable))
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        self.scenario()

    def run_json(self, status="completed", conclusion="success", sha=None, run_id=41):
        return {"databaseId": run_id, "headSha": sha or self.sha, "status": status,
                "conclusion": conclusion, "url": f"https://example.invalid/runs/{run_id}"}

    def scenario(self, **kw):
        """Set the stand-in's answers and start its call counts again."""
        for f in list(self.fake.glob("*.count")) + list(self.fake.glob("*.done")):
            f.unlink()
        (self.fake / "scenario.json").write_text(json.dumps(kw))

    def finished(self, conclusion, log, **kw):
        # The first list call is the helper's look for runs that predate its push: none.
        self.scenario(list=[[], [self.run_json("queued", "")]],
                      view=[self.run_json("in_progress", ""), self.run_json("completed", conclusion)],
                      log=log, **kw)

    def helper(self, *args: str, env: dict | None = None, script: Path = HELPER):
        e = dict(os.environ)
        e.update({
            "PATH": f"{self.bin}{os.pathsep}{e['PATH']}",
            "FAKE_GH_DIR": str(self.fake),
            "AGENT_NAME": "tester",
            "CI_OFFLOAD_POLL_SECONDS": "0",
            "CI_OFFLOAD_START_SECONDS": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        })
        e.pop("GIT_DIR", None)
        e.update(env or {})
        return subprocess.run(["bash", str(script), *args], cwd=self.work, env=e,
                              capture_output=True, text=True, timeout=120)

    def remote_branches(self) -> list[str]:
        out = git(self.tmp, "--git-dir", str(self.remote), "for-each-ref", "--format=%(refname:short)", "refs/heads")
        return sorted(out.split())

    def calls(self) -> str:
        p = self.fake / "calls.log"
        return p.read_text() if p.exists() else ""


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def test_the_helper_is_deployed_with_the_fleet():
    assert HELPER.is_file()
    assert os.access(HELPER, os.X_OK)
    assert re.search(r'^register "ops/scripts/ci-offload\.sh"\s', UPDATE_SH.read_text(), re.M)
    assert subprocess.run(["bash", "-n", str(HELPER)]).returncode == 0


def test_a_green_run_of_the_pushed_commit_is_a_pass_and_the_branch_is_removed(box: Box):
    box.finished("success", GREEN_LOG)
    r = box.helper()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "7759 passed" in r.stdout and "168 skipped" in r.stdout
    assert "PASS" in r.stdout
    assert box.remote_branches() == ["main"], "the ci/ branch must be deleted once its run finished"
    assert f"--branch {box.branch}" in box.calls()
    assert "ci-self-hosted.yml" in box.calls()


@pytest.mark.parametrize("flags,suffix", [((), ""), (("--full",), ".full")])
def test_ordinary_offload_cannot_change_reserved_landing_refs(box: Box, flags, suffix):
    branch = f"refs/heads/ci/fleet-landing/{box.sha}{suffix}"
    env = {"AGENT_NAME": "fleet-landing"}
    absent = box.helper(*flags, "--name", box.sha, env=env)
    assert absent.returncode == 2 and "reserved" in absent.stderr
    assert box.remote_branches() == ["main"]
    base = git(box.work, "rev-parse", "origin/main")
    git(box.work, "push", "origin", f"{base}:{branch}")
    present = box.helper(*flags, "--name", box.sha, env=env)
    assert present.returncode == 2 and not box.calls()
    assert git(box.work, "ls-remote", "--refs", "origin", branch).split()[0] == base


def test_landing_follows_only_the_worker_published_full_candidate(box: Box):
    branch = f"ci/fleet-landing/{box.sha}.full"
    box.scenario(list=[[box.run_json()]], view=[box.run_json()], log=GREEN_LOG)
    absent = box.helper("--full", "--landing")
    assert absent.returncode == 2 and box.remote_branches() == ["main"] and not box.calls()
    base = git(box.work, "rev-parse", "origin/main")
    git(box.work, "push", "origin", f"{base}:refs/heads/{branch}")
    wrong = box.helper("--full", "--landing", "--result")
    assert wrong.returncode == 8 and not box.calls()
    git(box.work, "push", "origin", f"{box.sha}:refs/heads/{branch}")
    passed = box.helper("--full", "--landing")
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert git(box.work, "ls-remote", "--refs", "origin", f"refs/heads/{branch}").split()[0] == box.sha
    assert f"--branch {branch}" in box.calls()


def test_failed_tests_are_not_a_pass_and_are_named(box: Box):
    box.finished("failure", RED_LOG)
    r = box.helper()
    assert r.returncode == 1, r.stdout + r.stderr
    assert "2 failed" in r.stdout
    assert "tests/test_a.py::test_one" in r.stdout
    assert "tests/test_b.py::test_two[x]" in r.stdout
    assert box.remote_branches() == ["main"]


def test_a_run_marked_success_whose_log_shows_failures_is_not_a_pass(box: Box):
    # What continue-on-error used to produce: a green run over a red suite.
    box.finished("success", RED_LOG)
    r = box.helper()
    assert r.returncode == 1, r.stdout + r.stderr


def test_a_cancelled_run_is_not_a_pass(box: Box):
    box.finished("cancelled", "")
    r = box.helper()
    assert r.returncode == 3, r.stdout + r.stderr
    assert "cancelled" in (r.stdout + r.stderr).lower()


def test_a_job_the_gate_refused_is_not_a_pass(box: Box):
    box.finished("failure", REFUSED_LOG)
    r = box.helper()
    assert r.returncode == 4, r.stdout + r.stderr
    assert "refused" in (r.stdout + r.stderr).lower()


LIMIT_TAIL = "\n*** test run exceeded 3600s (fleet_run_timeout) ***\nError: Process completed with exit code 124.\n"
PROGRESS = "[progress 01:33:25 KST] 7649/8300 92.2% | pass 7482 fail {fail} skip 165 | 59m01s elapsed\n"


def test_a_suite_stopped_at_its_time_limit_says_so_and_is_not_a_pass(box: Box):
    # Seen on the real runner (run 51607084192): no summary line, so this read
    # as "FAIL: no test counts in the log".
    box.finished("failure", "tests/test_a.py ....\n" + PROGRESS.format(fail=0) + LIMIT_TAIL)
    r = box.helper()
    assert r.returncode == 11, r.stdout + r.stderr
    assert "3600 s limit" in r.stdout and "7649 of 8300" in r.stdout
    assert "no test counts" not in r.stdout
    assert box.remote_branches() == ["main"]


def test_a_suite_stopped_at_its_limit_with_no_progress_line_still_says_so(box: Box):
    box.finished("failure", LIMIT_TAIL)
    r = box.helper()
    assert r.returncode == 11, r.stdout + r.stderr
    assert "no progress line" in r.stdout


@pytest.mark.parametrize("log", [
    "FAILED tests/test_a.py::test_one - boom\n" + PROGRESS.format(fail=1) + LIMIT_TAIL,
    PROGRESS.format(fail=2) + LIMIT_TAIL,
])
def test_a_test_that_failed_before_the_time_limit_keeps_the_answer_a_failure(box: Box, log: str):
    box.finished("failure", log)
    r = box.helper()
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAIL" in r.stdout and "3600 s limit" in r.stdout


def test_a_plain_failure_is_not_read_as_a_time_limit(box: Box):
    # Known-bad case for the check above: the limit line is absent.
    box.finished("failure", RED_LOG + PROGRESS.format(fail=2))
    r = box.helper()
    assert r.returncode == 1, r.stdout + r.stderr
    assert "limit" not in r.stdout


def test_a_run_that_never_finishes_times_out_and_keeps_its_branch(box: Box):
    box.scenario(list=[[], [box.run_json("queued", "")]], view=[box.run_json("in_progress", "")])
    r = box.helper("--timeout", "0")
    assert r.returncode == 5, r.stdout + r.stderr
    assert box.branch in box.remote_branches(), "a run still going keeps its branch for --result"
    assert "--result" in r.stdout + r.stderr


@pytest.mark.parametrize("log", [NOTHING_LOG, "", "some output with no summary line\n"])
def test_a_green_run_with_no_passed_count_is_not_a_pass(box: Box, log: str):
    box.finished("success", log)
    r = box.helper()
    assert r.returncode == 6, r.stdout + r.stderr


def test_a_green_run_whose_log_cannot_be_read_is_not_a_pass(box: Box):
    box.finished("success", GREEN_LOG, log_fails=True)
    r = box.helper()
    assert r.returncode == 6, r.stdout + r.stderr


def test_no_run_for_the_pushed_commit_is_not_a_pass(box: Box):
    # The path filter skipped the push, or the only runs listed are for another commit.
    box.scenario(list=[[box.run_json(sha="0" * 40)]], log=GREEN_LOG)
    r = box.helper()
    assert r.returncode == 7, r.stdout + r.stderr
    assert box.remote_branches() == ["main"], "with no run to wait for, the branch goes"


def test_gh_going_silent_after_the_push_is_not_read_as_no_run(box: Box):
    """Known-bad case (review finding ADV-17575-1): the look before the push worked, then gh stopped
    answering. The helper said "no run started", deleted the branch and left with 7, while a run for
    the push may well have been going. Not knowing is its own answer, and the branch stays so that
    --result can still ask."""
    box.scenario(list=[[]], list_fails_from=1)
    r = box.helper()
    assert r.returncode == 10, r.stdout + r.stderr
    assert "NOTHING KNOWN" in r.stderr and "bad credentials" in r.stderr, r.stderr
    assert "no run started" not in r.stderr, r.stderr
    assert box.branch in box.remote_branches(), "the branch is the only handle on a run that may exist"
    assert "--result" in r.stderr, "say how to ask again"
    # Asking again once gh answers reports that run and then removes the branch.
    box.scenario(list=[[box.run_json("completed", "success")]],
                 view=[box.run_json("completed", "success")], log=GREEN_LOG)
    r = box.helper("--result")
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.remote_branches() == ["main"]


def test_a_run_that_turns_out_to_be_another_commit_is_not_a_pass(box: Box):
    box.scenario(list=[[], [box.run_json("queued", "")]],
                 view=[box.run_json("completed", "success", sha="1" * 40)], log=GREEN_LOG)
    r = box.helper()
    assert r.returncode == 8, r.stdout + r.stderr


def test_uncommitted_changes_are_refused_before_anything_is_pushed(box: Box):
    (box.work / "a.txt").write_text("three\n")
    r = box.helper()
    assert r.returncode == 2, r.stdout + r.stderr
    assert "uncommitted" in r.stderr
    assert box.remote_branches() == ["main"]
    assert box.calls() == ""


def test_a_commit_main_already_has_is_refused(box: Box):
    git(box.work, "push", "-q", "origin", "main")
    r = box.helper()
    assert r.returncode == 2, r.stdout + r.stderr
    assert "already" in r.stderr
    assert box.remote_branches() == ["main"]


def test_no_agent_name_is_refused(box: Box, tmp_path: Path):
    r = box.helper(env={"AGENT_NAME": "", "HOME": str(tmp_path / "nohome")})
    assert r.returncode == 2, r.stdout + r.stderr
    assert "AGENT_NAME" in r.stderr


@pytest.mark.parametrize("name", ["../x", "a b", "x/y", "-x", ""])
def test_a_name_that_could_leave_the_ci_namespace_is_refused(box: Box, name: str):
    r = box.helper("--name", name)
    assert r.returncode == 2, r.stdout + r.stderr
    assert box.remote_branches() == ["main"]


def test_no_wait_pushes_and_prints_the_run_then_result_reports_and_deletes(box: Box):
    box.scenario(list=[[], [box.run_json("queued", "")]])
    r = box.helper("--no-wait")
    # Known-bad case from real use: main moved on before the result was asked for, and a bare
    # "--result" then looked for a branch named after the new HEAD. The message names the branch.
    assert "--result --name " + box.branch.rsplit("/", 1)[1] in r.stdout + r.stderr, r.stdout + r.stderr
    assert r.returncode == 0, r.stdout + r.stderr
    assert "https://example.invalid/runs/41" in r.stdout
    assert "--result" in r.stdout
    assert box.branch in box.remote_branches()

    # Still running: --result says so, is not a pass, keeps the branch.
    box.scenario(list=[[box.run_json("in_progress", "")]], view=[box.run_json("in_progress", "")])
    r = box.helper("--result")
    assert r.returncode == 9, r.stdout + r.stderr
    assert box.branch in box.remote_branches()

    box.scenario(list=[[box.run_json("completed", "success")]],
                 view=[box.run_json("completed", "success")], log=GREEN_LOG)
    r = box.helper("--result")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "7759 passed" in r.stdout
    assert box.remote_branches() == ["main"]


def test_result_with_no_run_at_all_is_not_a_pass(box: Box):
    box.scenario(list=[[]])
    r = box.helper("--result")
    assert r.returncode == 7, r.stdout + r.stderr


def test_keep_branch_leaves_the_branch(box: Box):
    box.finished("success", GREEN_LOG)
    r = box.helper("--keep-branch")
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.branch in box.remote_branches()


def test_a_branch_that_cannot_be_deleted_does_not_change_the_answer(box: Box):
    # A remote hook that refuses deletes stands in for the push hook refusing one.
    hook = box.remote / "hooks" / "update"
    hook.write_text('#!/bin/sh\ncase "$3" in 0000000000000000000000000000000000000000) echo "no deletes" >&2; exit 1;; esac\n')
    hook.chmod(0o755)
    box.finished("success", GREEN_LOG)
    r = box.helper()
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.branch in box.remote_branches()
    assert "could not delete" in r.stderr
    # The branch is still there, so a second call follows its run; a red one is still exit 1.
    box.scenario(list=[[box.run_json("completed", "failure")]],
                 view=[box.run_json("completed", "failure")], log=RED_LOG)
    r = box.helper()
    assert r.returncode == 1, r.stdout + r.stderr
    assert "already holds" in r.stdout


def test_trying_the_same_commit_again_reads_the_new_run_not_the_old_one(box: Box):
    # The first try failed and its branch was deleted. The old run still matches branch and commit.
    old = box.run_json("completed", "failure", run_id=41)
    new_queued = box.run_json("queued", "", run_id=42)
    box.scenario(list=[[old], [old], [new_queued, old]],
                 view=[box.run_json("completed", "success", run_id=42)], log=GREEN_LOG)
    r = box.helper(env={"CI_OFFLOAD_START_SECONDS": "5", "CI_OFFLOAD_START_POLL_SECONDS": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "run view 42 " in box.calls()
    assert "run view 41" not in box.calls(), "a run listed before the push is never this push's result"


@pytest.mark.parametrize("poll", ["0", "x", "0.5", "08"])
def test_known_bad_a_start_poll_that_is_no_whole_number_does_not_hang_or_abort(box: Box, poll):
    """0 polled gh for ever (the wait never grew); the others ended the script after the push."""
    box.scenario(list=[[]], log=GREEN_LOG)
    slept = box.fake / "slept"
    (box.bin / "sleep").write_text(f"#!/bin/sh\necho \"$1\" >> '{slept}'\n[ $(wc -l < '{slept}') -lt 20 ]\n")
    (box.bin / "sleep").chmod(0o755)        # says how long, waits not at all, and fails the script if it never ends
    r = box.helper(env={"CI_OFFLOAD_START_SECONDS": "1", "CI_OFFLOAD_START_POLL_SECONDS": poll})
    assert slept.read_text().split() == ["5"], "the default wait is used"
    assert r.returncode == 7 and "syntax" not in r.stderr and "octal" not in r.stderr, r.stdout + r.stderr


def test_an_old_run_alone_is_no_run_for_this_push(box: Box):
    box.scenario(list=[[box.run_json("completed", "success", run_id=41)]], log=GREEN_LOG)
    r = box.helper()
    assert r.returncode == 7, r.stdout + r.stderr
    assert "run view" not in box.calls()


def test_a_second_call_for_the_same_commit_follows_the_run_in_progress(box: Box):
    git(box.work, "push", "-q", "origin", f"HEAD:refs/heads/{box.branch}")
    box.scenario(list=[[box.run_json("in_progress", "")]],
                 view=[box.run_json("completed", "success")], log=GREEN_LOG)
    r = box.helper()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "already holds" in r.stdout
    assert box.remote_branches() == ["main"]


def test_a_branch_another_commit_took_survives_the_first_callers_cleanup(box: Box):
    # --name reused, or any second push: while the first caller waits, another commit takes
    # the branch and the first run ends cancelled. The first caller must not delete the branch.
    other = git(box.work, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "other")
    box.finished("cancelled", "",
                 on_view=["git", "-C", str(box.work), "push", "-q", "origin", f"+{other}:refs/heads/{box.branch}"])
    r = box.helper()
    assert r.returncode == 3, r.stdout + r.stderr
    assert box.branch in box.remote_branches(), "the branch holds someone else's commit now"
    assert "left branch" in r.stdout
    held = git(box.tmp, "--git-dir", str(box.remote), "rev-parse", f"refs/heads/{box.branch}")
    assert held == other


def test_the_delete_itself_is_refused_if_the_branch_moved():
    # The look before the delete and the delete are two steps; the lease closes the gap between them.
    assert '"--force-with-lease=refs/heads/${branch}:${sha}"' in HELPER.read_text()


def test_result_says_so_when_gh_or_the_remote_cannot_answer(box: Box):
    box.scenario(list_fails=True)
    r = box.helper("--result")
    assert r.returncode == 10, r.stdout + r.stderr
    assert "bad credentials" in r.stderr
    box.scenario(list=[[box.run_json("completed", "success")]], view_fails=True)
    r = box.helper("--result")
    assert r.returncode == 10, r.stdout + r.stderr
    assert "HTTP 502" in r.stderr
    r = box.helper("--result", env={"CI_OFFLOAD_REMOTE": "nowhere"})
    assert r.returncode == 10, r.stdout + r.stderr
    assert "did not answer" in r.stderr


def test_a_push_that_fails_is_reported_and_nothing_is_waited_for(box: Box):
    # The remote takes the fetch but refuses the new ci/ branch, as a push hook would.
    hook = box.remote / "hooks" / "update"
    hook.write_text('#!/bin/sh\ncase "$1" in refs/heads/ci/*) echo "refused by hook" >&2; exit 1;; esac\n')
    hook.chmod(0o755)
    box.scenario(list=[[]])
    r = box.helper()
    assert r.returncode == 2, r.stdout + r.stderr
    assert "push failed" in r.stderr
    assert "run view" not in box.calls()
    assert box.remote_branches() == ["main"]


def test_a_remote_that_cannot_be_fetched_is_refused(box: Box):
    r = box.helper(env={"CI_OFFLOAD_REMOTE": "nowhere"})
    assert r.returncode == 2, r.stdout + r.stderr
    assert "could not fetch" in r.stderr
    assert box.calls() == ""


def test_an_unknown_option_is_refused(box: Box):
    r = box.helper("--force")
    assert r.returncode == 2, r.stdout + r.stderr
    assert box.remote_branches() == ["main"]


# --- what the CI box chose to run (ops/scripts/ci-run-tests.sh prints the kind) ---------

def _with_kind(kind_line: str, log: str) -> str:
    return f"pytest — tests the change needs\tRun tests\t2026-12-28T06:21:19Z {kind_line}\n" + log


def test_a_targeted_pass_says_it_was_targeted(box: Box):
    box.finished("success", _with_kind("ci-run-tests: kind=targeted files=2 base=abc123", GREEN_LOG))
    done = box.helper()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "the CI box ran the test files the change needs (kind=targeted files=2 base=abc123)" in done.stdout
    assert "PASS" in done.stdout


def test_a_full_pass_says_it_was_the_full_suite(box: Box):
    box.finished("success", _with_kind("ci-run-tests: kind=full reason=selector-requires-it", GREEN_LOG))
    done = box.helper()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "the CI box ran the full suite (kind=full reason=selector-requires-it)" in done.stdout


def test_known_bad_a_green_run_that_selected_no_test_is_not_a_pass(box: Box):
    box.finished("success", _with_kind(
        "ci-run-tests: kind=nothing base=abc123",
        "pytest — tests the change needs\tRun tests\t2026-12-28T06:21:19Z ci-run-tests: NOTHING TO RUN: "
        "no test covers the changed paths\n"))
    done = box.helper()
    assert done.returncode == 12, done.stdout + done.stderr
    assert "NOT A PASS" in done.stdout and "--full" in done.stdout
    assert "ci-offload: PASS" not in done.stdout


def test_full_pushes_a_branch_the_workflow_runs_in_full_and_result_finds_it(box: Box):
    box.finished("success", _with_kind("ci-run-tests: kind=full reason=asked-for", GREEN_LOG))
    done = box.helper("--full", "--no-wait")
    assert done.returncode == 0, done.stdout + done.stderr
    full_branch = box.branch + ".full"
    assert box.remote_branches() == [full_branch, "main"]
    assert f"--result --name {box.sha[:12]}.full" in done.stdout
    # The workflow's own rule for a full run matches this branch name and not the plain one.
    run_step = (REPO / ".github" / "workflows" / "ci-self-hosted.yml").read_text()
    assert "ci/*.full) mode=full" in run_step
    import fnmatch
    assert fnmatch.fnmatchcase(full_branch, "ci/*.full") and not fnmatch.fnmatchcase(box.branch, "ci/*.full")
    box.scenario(list=[[box.run_json()]], view=[box.run_json()],
                 log=_with_kind("ci-run-tests: kind=full reason=asked-for", GREEN_LOG))
    for args in (("--result", "--full"), ):
        again = box.helper(*args)
        assert again.returncode == 0, again.stdout + again.stderr
        assert "the full suite" in again.stdout
    assert box.remote_branches() == ["main"]


@pytest.mark.parametrize("full_job_ran, code", [(False, 6), (True, 0)])
def test_a_deferred_full_suite_is_a_pass_only_when_the_full_job_ran(box: Box, full_job_ran, code):
    """The test job hands a full run to a second job. Known-bad: green, but that job never ran."""
    deferred = "ci-run-tests: kind=full reason=selector-requires-it deferred"
    log = _with_kind("ci-run-tests: kind=full reason=asked-for", GREEN_LOG) if full_job_ran else ""
    box.finished("success", _with_kind(deferred, "") + log)
    assert box.helper().returncode == code


# --- a full run also tests the work already merged into main (full-run-queue.py, gather) ---------

def _merged_on_the_remote(box: Box):
    box.scenario(list=[[]])            # gh answers and knows no run: these tests look at what was pushed
    git(box.tmp, "clone", "-q", str(box.remote), str(box.tmp / "peer"))
    peer = box.tmp / "peer"
    (peer / "merged.txt").write_text("1\n")
    git(peer, "add", "-A")
    git(peer, "commit", "-q", "-m", "merged by a peer")
    git(peer, "push", "-q", "origin", "main")
    git(box.work, "checkout", "-q", "-b", "unmerged")
    (box.work / "unmerged.txt").write_text("1\n")
    git(box.work, "add", "-A")
    git(box.work, "commit", "-q", "-m", "not merged")
    git(box.work, "checkout", "-q", "main")


def _sent(box: Box, done):
    sent = [b for b in box.remote_branches() if b != "main"]
    assert len(sent) == 1, done.stdout + done.stderr
    [branch] = sent
    files = git(box.tmp, "--git-dir", str(box.remote), "ls-tree", "--name-only", branch).split()
    return branch, git(box.tmp, "--git-dir", str(box.remote), "rev-parse", branch), files


def test_full_sends_the_merged_work_too_and_names_the_branch_to_land(box: Box):
    _merged_on_the_remote(box)
    done = box.helper("--full", "--no-wait", "--keep-branch")
    branch, sha, files = _sent(box, done)
    land = git(box.work, "for-each-ref", "--format=%(refname:short)", "refs/heads/land")
    assert land and git(box.work, "rev-parse", land) == sha and f"land {land}, not your own" in done.stdout
    assert branch == f"ci/tester/{sha[:12]}.full"
    assert {"a.txt", "merged.txt"} <= set(files) and "unmerged.txt" not in files
    assert git(box.work, "rev-parse", "HEAD") == box.sha and "/land" not in git(box.work, "worktree", "list")


def _commit_only(box: Box, name: str):
    git(box.work, "reset", "-q", "--hard", "origin/main")
    (box.work / name).write_text("x = 1\n")
    git(box.work, "add", "-A")
    git(box.work, "commit", "-q", "-m", "only " + name)
    box.sha = git(box.work, "rev-parse", "HEAD")


@pytest.mark.parametrize("args, name", [(("--full", "--alone"), "tool.py"), ((), "notes.md")],
                         ids=["alone", "targeted"])
def test_known_bad_alone_or_a_targeted_run_sends_the_commit_itself(box: Box, args, name):
    _commit_only(box, name)
    _merged_on_the_remote(box)
    done = box.helper(*args, "--no-wait", "--keep-branch")
    assert _sent(box, done)[1] == box.sha
    assert git(box.work, "for-each-ref", "refs/heads/land") == ""


def test_a_change_the_selector_wants_a_full_run_for_takes_the_merged_work_too(box: Box):
    _commit_only(box, "tool.py")       # code that no test names
    _merged_on_the_remote(box)
    done = box.helper("--no-wait", "--keep-branch")
    assert "merged.txt" in _sent(box, done)[2]


def test_known_bad_a_selector_that_fails_is_reported(box: Box):
    """A crash is not the answer 'no full run needed': the merged work is left out, and it says so."""
    _commit_only(box, "tool.py")
    _merged_on_the_remote(box)
    broken = box.tmp / "broken-python"
    broken.write_text('#!/bin/sh\ncase "$1" in *test-select.py) echo "selector broke" >&2; exit 2 ;; esac\n'
                      'exec python3 "$@"\n')
    broken.chmod(0o755)
    done = box.helper("--no-wait", "--keep-branch", env={"FLEET_PYTHON": str(broken)})
    assert _sent(box, done)[1] == box.sha
    out = done.stdout + done.stderr
    assert "the test selector failed (exit 2)" in out and "selector broke" in out


def test_known_bad_a_host_with_no_git_identity_says_the_merged_work_is_left_out(box: Box):
    """The merge cannot be committed there: the commit itself is sent, with the reason, and nothing is left behind."""
    _merged_on_the_remote(box)
    done = box.helper("--full", "--no-wait", "--keep-branch", env={
        "GIT_AUTHOR_NAME": "", "GIT_AUTHOR_EMAIL": "", "GIT_COMMITTER_NAME": "", "GIT_COMMITTER_EMAIL": ""})
    assert _sent(box, done)[1] == box.sha
    out = done.stdout + done.stderr
    assert "left out" in out and "merged by a peer" in out and "ident" in out
    assert git(box.work, "for-each-ref", "refs/heads/land") == ""


def test_known_bad_a_helper_without_its_library_files_says_so(box: Box):
    """Copied on its own, on a host with no fleet install: the commit itself is sent, and the gap is named."""
    _merged_on_the_remote(box)
    lone = box.tmp / "lone" / HELPER.name
    lone.parent.mkdir()
    lone.write_bytes(HELPER.read_bytes())
    for args, said in ((("--full",), True), (("--full", "--alone"), False)):
        done = box.helper(*args, "--no-wait", "--keep-branch", env={"HOME": str(lone.parent)}, script=lone)
        assert _sent(box, done)[1] == box.sha
        assert ("full-run-queue.py or test-select.py was not found" in done.stdout + done.stderr) is said
