#!/usr/bin/env python3
"""The harness-neutral write gate (ops/scripts/lib/write-gate.py).

The two shared CLIs are replaced by stubs, so every row of the decision table, and every way the
gate can fail to get an answer, is exercised without a governance DB. One test runs the real
classifier to pin the contract between them.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CORE = REPO / "ops/scripts/lib/write-gate.py"
_spec = importlib.util.spec_from_file_location("write_gate_under_test", CORE)
GATE = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(GATE)

WRITE = {"read_only": False, "sanctioned": None, "db_mutation": False}
READ = {**WRITE, "read_only": True}

# Each stub does what its .json says, and appends its last argument to its .log.
STUB = '''
import json, pathlib, subprocess, sys, time
me = pathlib.Path(__file__)
with open(str(me) + ".log", "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
conf = json.loads(pathlib.Path(str(me) + ".json").read_text())
if me.name == "loop-gov.py":
    repo = json.loads(sys.argv[2])["repo_path"]
    conf = conf.get(repo, conf["*"])
if conf.get("sleep"):
    # A grandchild that inherits the pipe: killing only the child would not end the wait.
    subprocess.run([sys.executable, "-c", "import time; time.sleep(%s)" % conf["sleep"]])
sys.stdout.write(conf.get("out", ""))
sys.stderr.write(conf.get("err", ""))
sys.exit(conf.get("rc", 0))
'''


class World:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.lock_cli, self.classify_cli = tmp / "loop-gov.py", tmp / "loop-gov-classify.py"
        for cli in (self.lock_cli, self.classify_cli):
            cli.write_text(STUB)
        self.env = {"FLEET_GOVERNANCE_CLI": str(self.lock_cli),
                    "FLEET_CLASSIFY_CLI": str(self.classify_cli),
                    "FLEET_GOVERNANCE_PYTHON": sys.executable,
                    "FLEET_GOVERNANCE_STATE_DIR": str(tmp / "state")}
        (tmp / "state").mkdir()
        self.verdict(WRITE)
        self.lock(rc=1, out='{"covered": false}')
        self.outside = tmp / "outside"
        self.outside.mkdir()

    def classifier(self, **conf) -> None:
        Path(f"{self.classify_cli}.json").write_text(json.dumps(conf))

    def verdict(self, verdict: dict) -> None:
        self.classifier(out=json.dumps(verdict))

    def lock(self, repos: dict | None = None, **default) -> None:
        Path(f"{self.lock_cli}.json").write_text(json.dumps({**(repos or {}), "*": default}))

    def repo(self, name: str, gitfile: bool = False) -> Path:
        root = self.tmp / name
        root.mkdir()
        (root / ".git").write_text("gitdir: elsewhere\n") if gitfile else (root / ".git").mkdir()
        return root

    def lock_calls(self) -> list:
        log = Path(f"{self.lock_cli}.log")
        if not log.exists():
            return []
        return [json.loads(json.loads(line)[1])["repo_path"] for line in log.read_text().splitlines()]

    def shell(self, command: str, cwd, **env) -> dict:
        return self.decide({"harness": "test-agent", "kind": "shell", "command": command,
                            "cwd": str(cwd)}, **env)

    def write(self, *paths, cwd="", **env) -> dict:
        return self.decide({"harness": "test-agent", "kind": "write",
                            "paths": [str(p) for p in paths], "cwd": str(cwd)}, **env)

    def decide(self, event, timeouts=(5, 5), **env) -> dict:
        env = {**self.env, **env}
        return GATE.decide(event, env, GATE.Tools(env, *timeouts))

    def cli(self, stdin: str, **env):
        return subprocess.run([sys.executable, str(CORE)], input=stdin, text=True,
                              capture_output=True, timeout=60,
                              env={**os.environ, "FLEET_SESSION_REPO": "", **self.env, **env})


@pytest.fixture
def w(tmp_path):
    return World(tmp_path.resolve())


def outcome(verdict: dict) -> tuple:
    return verdict["decision"], verdict["reason"]


# ── shell: the ordered table ─────────────────────────────────────────────────

@pytest.mark.parametrize("conf", [
    {"rc": 3, "err": "cannot load contract"},
    {"rc": 0, "out": "not json"},
    {"rc": 0, "out": "[]"},
    {"rc": 0, "out": ""},
    {"rc": 0, "out": '{"read_only": true}'},
    {"rc": 0, "out": '{"read_only": "yes", "db_mutation": false}'},
])
def test_unverifiable_classification_is_denied(w, conf):
    w.classifier(**conf)
    v = w.shell("ls", w.repo("r"))
    assert outcome(v) == ("deny", "classify-unavailable")
    assert "WRITE-CLASSIFICATION UNAVAILABLE" in v["message"] and w.lock_calls() == []


def test_missing_classifier_is_denied_even_outside_a_repo(w):
    w.classify_cli.unlink()
    assert outcome(w.shell("ls", w.outside)) == ("deny", "classify-unavailable")


def test_missing_interpreter_is_denied(w):
    v = w.shell("ls", w.outside, FLEET_GOVERNANCE_PYTHON=str(w.tmp / "no-python"))
    assert outcome(v) == ("deny", "classify-unavailable")


@pytest.mark.parametrize("flags", [{}, {"read_only": True}, {"sanctioned": "tmp_cleanup"}])
def test_db_mutation_is_denied_whatever_else_is_true(w, flags):
    w.verdict({**WRITE, "db_mutation": True, **flags})
    w.lock(rc=0, out="{}")
    v = w.shell("sqlite3 x", w.repo("r"))
    assert outcome(v) == ("deny", "db-mutation") and "APPEND-ONLY" in v["message"]


def test_read_only_and_sanctioned_need_no_lock(w):
    repo = w.repo("r")
    w.verdict(READ)
    assert outcome(w.shell("ls", repo)) == ("allow", "read-only")
    w.verdict({**WRITE, "sanctioned": "fleet_update"})
    assert outcome(w.shell("bash fleet-update.sh", repo)) == ("allow", "sanctioned")
    assert w.lock_calls() == []


def test_write_class_shell_needs_the_cwd_repo_covered(w):
    repo = w.repo("r")
    (repo / "sub").mkdir()
    v = w.shell("rm x", repo / "sub")
    assert outcome(v) == ("deny", "lock-required") and v["repo"] == str(repo)
    w.lock(rc=0, out='{"covered": true}')
    assert outcome(w.shell("rm x", repo / "sub")) == ("allow", "covered")
    assert w.lock_calls() == [str(repo)] * 2


# ── shell attribution ────────────────────────────────────────────────────────

def test_session_repo_never_replaces_the_cwd_repo(w):
    here, pinned = w.repo("here"), w.repo("pinned")
    w.lock({str(pinned): {"rc": 0, "out": "{}"}}, rc=1)
    v = w.shell("rm x", here, FLEET_SESSION_REPO=str(pinned))
    assert outcome(v) == ("deny", "lock-required") and w.lock_calls() == [str(here)]


def test_session_repo_is_checked_when_cwd_is_in_no_repo(w):
    pinned = w.repo("pinned")
    v = w.shell("rm x", w.outside, FLEET_SESSION_REPO=str(pinned))
    assert outcome(v) == ("deny", "lock-required") and v["repo"] == str(pinned)


def test_session_repo_that_is_no_repo_is_asked_about_not_ignored(w):
    v = w.shell("rm x", w.outside, FLEET_SESSION_REPO=str(w.tmp / "gone"))
    assert outcome(v) == ("deny", "lock-required")


def test_shell_outside_any_repo_is_allowed(w):
    assert outcome(w.shell("rm x", w.outside)) == ("allow", "outside-any-repo")
    assert w.lock_calls() == []


@pytest.mark.parametrize("cwd", ["", "relative/dir"])
def test_write_class_shell_without_a_usable_cwd_is_denied(w, cwd):
    assert outcome(w.shell("rm x", cwd)) == ("deny", "unresolved")


# ── write attribution ────────────────────────────────────────────────────────

def test_write_needs_its_own_repo_covered(w):
    repo = w.repo("r")
    v = w.write(repo / "new/dir/file.py")
    assert outcome(v) == ("deny", "lock-required") and v["repo"] == str(repo)
    w.lock(rc=0, out="{}")
    assert outcome(w.write(repo / "new/dir/file.py")) == ("allow", "covered")


def test_worktree_git_file_is_a_repo(w):
    tree = w.repo("tree", gitfile=True)
    assert w.write(tree / "a")["repo"] == str(tree)


def test_relative_path_resolves_against_cwd(w):
    repo = w.repo("r")
    assert w.write("a/b.py", cwd=repo)["repo"] == str(repo)
    assert outcome(w.write("../outside/b.py", cwd=repo)) == ("allow", "outside-any-repo")
    assert outcome(w.write("a/b.py", cwd="")) == ("deny", "unresolved")


def test_write_outside_never_falls_through_to_cwd_or_session_repo(w):
    repo = w.repo("r")
    v = w.write(w.outside / "note.md", cwd=repo, FLEET_SESSION_REPO=str(repo))
    assert outcome(v) == ("allow", "outside-any-repo") and w.lock_calls() == []


def test_symlink_into_a_repo_is_that_repo(w):
    repo = w.repo("r")
    (w.outside / "link").symlink_to(repo)
    assert w.write(w.outside / "link/a.py")["repo"] == str(repo)


def test_every_distinct_repo_must_be_covered(w):
    a, b = w.repo("a"), w.repo("b")
    w.lock({str(a): {"rc": 0, "out": "{}"}}, rc=1)
    v = w.write(a / "1", a / "2", w.outside / "3", b / "4")
    assert outcome(v) == ("deny", "lock-required") and v["repo"] == str(b)
    assert w.lock_calls() == [str(a), str(b)]
    w.lock(rc=0, out="{}")
    assert outcome(w.write(a / "1", b / "4")) == ("allow", "covered")


@pytest.mark.parametrize("paths", [None, [], "a", [""], [None], [3]])
def test_write_with_no_usable_path_is_denied(w, paths):
    v = w.decide({"harness": "h", "kind": "write", "paths": paths, "cwd": str(w.repo("r"))})
    assert outcome(v) == ("deny", "unresolved")


# ── the lock answer ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("rc", [2, 3, 127])
def test_any_other_lock_rc_is_unavailable(w, rc):
    w.lock(rc=rc, err="no server")
    v = w.write(w.repo("r") / "a")
    assert outcome(v) == ("deny", "governance-unavailable")
    assert f"rc={rc} no server" in v["message"]


def test_sleeping_clis_are_denied_on_time(w):
    repo = w.repo("r")
    start = time.monotonic()
    w.lock(sleep=30)
    v = w.decide({"kind": "write", "paths": [str(repo / "a")]}, timeouts=(5, 1))
    assert outcome(v) == ("deny", "governance-unavailable") and "timed out" in v["message"]
    w.classifier(sleep=30)
    v = w.decide({"kind": "shell", "command": "ls", "cwd": str(repo)}, timeouts=(1, 1))
    assert outcome(v) == ("deny", "classify-unavailable") and "timed out" in v["message"]
    assert time.monotonic() - start < 15


def test_lock_budget_is_shared_by_all_repos(w):
    """Two slow answers must not add up past what an adapter waits for."""
    a, b = w.repo("a"), w.repo("b")
    w.lock({str(a): {"rc": 0, "sleep": 1.2}}, sleep=30)
    start = time.monotonic()
    v = w.decide({"kind": "write", "paths": [str(a / "1"), str(b / "1")]}, timeouts=(5, 3))
    assert outcome(v) == ("deny", "governance-unavailable") and v["repo"] == str(b)
    assert time.monotonic() - start < 6


def test_default_timeouts_are_the_reviewed_ones():
    assert (GATE.CLASSIFY_TIMEOUT, GATE.LOCK_TIMEOUT) == (5, 15)


# ── a push the closed cycle already reviewed ─────────────────────────────────

def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false", *args],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "--no-verify", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def pushable(w):
    """A real repo one reviewed commit ahead of origin/main, with the receipt the close writes."""
    repo = w.tmp / "proj"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "core.hooksPath", str(w.tmp / "no-hooks"))
    base = _commit(repo, "a")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    tip = _commit(repo, "b")
    receipt = w.tmp / "state" / f".reviewed-proj-{tip}.json"
    receipt.write_text(json.dumps({"verdict": "CLEAN", "tip_sha": tip, "base_sha": base}))
    return repo, receipt


@pytest.fixture
def pushable_worktree(w, pushable):
    """A linked worktree of that repo, one reviewed commit ahead, with the receipt the close writes:
    named for the REPO (its main checkout), which is what the close and the pre-push hook both use."""
    repo, first = pushable
    first.unlink()
    tree = w.tmp / "proj-wt-feature"
    _git(repo, "worktree", "add", "-q", "-b", "feature", str(tree))
    base = _git(tree, "merge-base", "origin/main", "HEAD")
    tip = _commit(tree, "c")
    receipt = w.tmp / "state" / f".reviewed-proj-{tip}.json"
    receipt.write_text(json.dumps({"verdict": "CLEAN", "tip_sha": tip, "base_sha": base}))
    return tree, receipt


def test_lone_push_from_a_linked_worktree_finds_the_repos_receipt(w, pushable_worktree):
    """Known-bad case (2026-12-24): the gate looked for a receipt named after the worktree's FOLDER,
    found none, and asked for a lock on a range its own close had just reviewed."""
    tree, _ = pushable_worktree
    assert outcome(w.shell("git push", tree)) == ("allow", "review-receipt")


def test_a_worktree_push_without_the_repos_receipt_still_needs_a_lock(w, pushable_worktree):
    tree, receipt = pushable_worktree
    receipt.rename(receipt.with_name(receipt.name.replace("-proj-", "-elsewhere-")))
    assert outcome(w.shell("git push", tree)) == ("deny", "lock-required")


def test_a_receipt_named_for_the_worktree_folder_is_not_what_is_asked_for(w, pushable_worktree):
    """One name per repo: the close files receipts under the repo's name, so that is the only one read."""
    tree, receipt = pushable_worktree
    receipt.rename(receipt.with_name(receipt.name.replace("-proj-", "-proj-wt-feature-")))
    assert outcome(w.shell("git push", tree)) == ("deny", "lock-required")


@pytest.mark.parametrize("command", ["git push", "git push origin", "git push origin main",
                                     "git push origin HEAD", "  git  push\torigin  "])
def test_lone_push_of_a_reviewed_range_needs_no_lock(w, pushable, command):
    repo, _ = pushable
    v = w.shell(command, repo)
    assert outcome(v) == ("allow", "review-receipt") and v["repo"] == str(repo)
    assert w.lock_calls() == [str(repo)]  # governance was asked first and said "no lock"


@pytest.mark.parametrize("command", [
    "git push --force", "git push -f origin main", "git push --no-verify", "git push -u origin main",
    "git push origin other", "git push origin main:prod", "git push origin +main",
    "git push https://example.invalid/x.git", "git push ../elsewhere main",
    "git -C . push", "git -c core.hooksPath=/dev/null push",
    "git push && touch x", "git push; touch x", "git push | cat", "git push > log",
    "git push origin main extra", "git push\ntouch x", "git push $(touch x)", "git push `touch x`",
    "git push &", "cd . && git push", "sudo git push", "git pushx", "git commit -m x",
])
def test_anything_but_the_lone_push_still_needs_a_lock(w, pushable, command):
    repo, _ = pushable
    assert outcome(w.shell(command, repo)) == ("deny", "lock-required")


# S4 (F5): the mandatory pre-push dogfood is the other half of "ship what a closed cycle reviewed";
# without this carve-out every ship needed a push-only cycle just to hold a lock for it.
_DOGFOOD = f"bash {Path.home()}/.steadfaste-fleet/scripts/fleet-dogfood.sh"


@pytest.mark.parametrize("command", [f"{_DOGFOOD} --force", _DOGFOOD,
                                     "bash ~/.steadfaste-fleet/scripts/fleet-dogfood.sh --force"])
def test_lone_dogfood_of_a_reviewed_range_needs_no_lock(w, pushable, command):
    repo, _ = pushable
    assert outcome(w.shell(command, repo)) == ("allow", "review-receipt")


@pytest.mark.parametrize("command", [
    f"{_DOGFOOD} --force && touch x", f"{_DOGFOOD}; touch x", f"{_DOGFOOD} | cat",
    f"{_DOGFOOD} > log", f"{_DOGFOOD} $(touch x)", f"{_DOGFOOD} --force --other",
    f"{_DOGFOOD} extra", "bash /tmp/evil/fleet-dogfood.sh --force.sh",
    "bash /tmp/evil/fleet-dogfood.sh --force", f"bash {Path.home()}/.steadfaste-fleet/scripts/x/fleet-dogfood.sh",
    "bash scripts/fleet-dogfood.sh --force",
    "bash /Users/other/.steadfaste-fleet/scripts/fleet-dogfood.sh --force",
    "bash $HOME/.steadfaste-fleet/scripts/fleet-dogfood.sh --force",
    f"bash -x {Path.home()}/.steadfaste-fleet/scripts/fleet-dogfood.sh --force",
    f"bash {Path.home()}/.steadfaste-fleet/scripts/not-dogfood.sh --force", "sh -c 'fleet-dogfood.sh'",
    "bash ../fleet-dogfood.sh --force", "bash /a/../b/fleet-dogfood.sh --force",
    "rm -rf x/fleet-dogfood.sh", f"{_DOGFOOD}\ntouch x", f"sudo {_DOGFOOD}",
])
def test_anything_but_the_lone_dogfood_still_needs_a_lock(w, pushable, command):
    repo, _ = pushable
    assert outcome(w.shell(command, repo)) == ("deny", "lock-required")


def test_dogfood_without_a_covering_receipt_needs_a_lock(w, pushable):
    repo, receipt = pushable
    receipt.unlink()  # known-bad: nothing was reviewed, so dogfood is not free
    assert outcome(w.shell(f"{_DOGFOOD} --force", repo)) == ("deny", "lock-required")


def test_dogfood_after_an_unreviewed_commit_needs_a_lock(w, pushable):
    repo, _ = pushable
    _commit(repo, "c")
    assert outcome(w.shell(f"{_DOGFOOD} --force", repo)) == ("deny", "lock-required")


def test_push_without_a_covering_receipt_needs_a_lock(w, pushable):
    repo, receipt = pushable
    saved = json.loads(receipt.read_text())
    receipt.write_text(json.dumps({**saved, "verdict": "FINDINGS"}))
    assert outcome(w.shell("git push", repo)) == ("deny", "lock-required")
    receipt.write_text("{not json")
    assert outcome(w.shell("git push", repo)) == ("deny", "lock-required")
    receipt.unlink()
    assert outcome(w.shell("git push", repo)) == ("deny", "lock-required")


def test_a_commit_after_the_close_is_not_covered(w, pushable):
    repo, _ = pushable
    _commit(repo, "c")
    v = w.shell("git push", repo)
    assert outcome(v) == ("deny", "lock-required") and "plain `git push`" in v["message"]


def test_a_receipt_for_another_repo_does_not_cover_this_one(w, pushable):
    repo, receipt = pushable
    receipt.rename(receipt.with_name(receipt.name.replace("-proj-", "-other-")))
    assert outcome(w.shell("git push", repo)) == ("deny", "lock-required")


def test_nothing_to_push_is_not_authorised(w, pushable):
    repo, receipt = pushable
    tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", tip)
    receipt.write_text(json.dumps({"verdict": "CLEAN", "tip_sha": tip, "base_sha": tip}))
    assert outcome(w.shell("git push", repo)) == ("deny", "lock-required")


def test_receipt_never_overrides_unreachable_governance(w, pushable):
    repo, _ = pushable
    w.lock(rc=3, err="no server")
    assert outcome(w.shell("git push", repo)) == ("deny", "governance-unavailable")


def test_receipt_is_not_asked_when_a_lock_covers(w, pushable):
    repo, _ = pushable
    w.lock(rc=0, out="{}")
    v = w.shell("git push", repo, FLEET_RECEIPT_CLI=str(w.tmp / "absent.py"))
    assert outcome(v) == ("allow", "covered")


def test_unusable_receipt_checker_means_a_lock_is_needed(w, pushable):
    repo, _ = pushable
    assert outcome(w.shell("git push", repo, FLEET_RECEIPT_CLI=str(w.tmp / "absent.py"))) == \
        ("deny", "lock-required")
    slow = w.tmp / "slow.py"
    slow.write_text("import time\ntime.sleep(30)\nprint('1 x')\n")
    start = time.monotonic()
    v = w.decide({"kind": "shell", "command": "git push", "cwd": str(repo)}, timeouts=(5, 2),
                 FLEET_RECEIPT_CLI=str(slow))
    assert outcome(v) == ("deny", "lock-required") and time.monotonic() - start < 10
    liar = w.tmp / "liar.py"
    liar.write_text("import sys\nprint('1 x')\nsys.exit(1)\n")
    assert outcome(w.shell("git push", repo, FLEET_RECEIPT_CLI=str(liar))) == ("deny", "lock-required")


def test_receipt_rule_is_the_shared_one():
    tools = GATE.Tools({})
    assert Path(tools.receipt_cli) == REPO / "ops/scripts/lib/review-receipt-check.py"
    assert Path(tools.state_dir) == Path.home() / ".steadfaste-fleet" / "state"


# ── the bootstrap literal (parity with pi/verify-governance-extension.mjs) ───

def _begin(cli, payload='{"task_id":"t","description":"d","repo_path":"/tmp/project-a"}',
           pre="python3 ", opts="", verb="begin_change", post=""):
    return f"{pre}{cli} {opts}{verb} '{payload}'{post}"


def test_bootstrap_literal_is_allowed_without_asking_for_a_lock(w):
    repo, cli = w.repo("r"), w.lock_cli
    for command in (_begin(cli), _begin(cli, pre=""), _begin(cli, opts="--repo /tmp/project-b "),
                    _begin(cli, '{"task_id":"t","repo_path":"/does/not/exist"}')):
        assert outcome(w.shell(command, repo)) == ("allow", "begin-change-bootstrap"), command
    assert w.lock_calls() == []


@pytest.mark.parametrize("change", [
    {"payload": '{"task_id":"t","description":"d"}'},
    {"payload": '{"task_id":"t","repo_path":"projects/app"}'},
    {"payload": "{not-json}"},
    {"payload": '{"task_id":"t","repo_path":7}'},
    {"post": " && rm x"},
    {"post": "\nrm x"},
    {"post": " > out"},
    {"pre": "X=1 python3 "},
    {"verb": "end_change"},
    {"opts": "--repo $(touch${IFS}x) "},
    {"opts": "--repo `touch` "},
    {"opts": "--repo\nrm "},
], ids=str)
def test_near_misses_of_the_bootstrap_need_a_lock(w, change):
    v = w.shell(_begin(w.lock_cli, **change), w.repo("r"))
    assert outcome(v) == ("deny", "lock-required") and len(w.lock_calls()) == 1


def test_bootstrap_through_another_cli_needs_a_lock(w):
    v = w.shell(_begin("/tmp/not-the-configured-cli.py"), w.repo("r"))
    assert outcome(v) == ("deny", "lock-required")


# ── messages ─────────────────────────────────────────────────────────────────

def _refusal(w, detail: str) -> str:
    w.lock(rc=1, out=detail)
    v = w.write(w.repo("r") / "a")
    assert outcome(v) == ("deny", "lock-required")
    return v["message"]


def test_refusal_names_the_harness_repo_and_both_remedies(w):
    msg = _refusal(w, '{"covered": false}')
    assert "GOVERNANCE LOCK REQUIRED" in msg and "test-agent" in msg
    assert "`loop-governance` MCP tool" in msg and f"{w.lock_cli} begin_change '" in msg
    assert "Live locks on this host" not in msg


def test_the_printed_cli_remedy_passes_the_gate(w):
    msg = _refusal(w, "{}")
    line = next(ln for ln in msg.splitlines() if "the generic CLI:" in ln)
    command = line.split("the generic CLI:")[1].strip()
    assert outcome(w.shell(command, w.tmp / "r")) == ("allow", "begin-change-bootstrap")


def test_refusal_lists_other_locks_bounded(w):
    locks = [{"repo_path": f"/r{i}", "task_id": f"t{i}", "agent": "a"} for i in range(5)]
    msg = _refusal(w, json.dumps({"other_locks": [{"task_id": "loose"}, *locks]}))
    assert "(records no repo_path — covers nothing)  (task: loose, agent: unknown)" in msg
    assert "/r1  (task: t1, agent: a)" in msg and "… and 3 more" in msg


@pytest.mark.parametrize("detail", ["garbage", "[1]", '{"other_locks": 4}', '{"other_locks": [4]}'])
def test_unreadable_lock_detail_yields_no_section(w, detail):
    assert "Live locks on this host" not in _refusal(w, detail)


def test_long_detail_says_it_was_cut(w):
    msg = _refusal(w, "\n".join(f"line{i}" for i in range(40)))
    assert "line15" in msg and "line16" not in msg and "… 24 more line(s) omitted" in msg


# ── the command line ─────────────────────────────────────────────────────────

def test_cli_returns_a_verdict_with_rc_0(w):
    repo = w.repo("r")
    r = w.cli(json.dumps({"harness": "h", "kind": "write", "paths": [str(repo / "a")], "cwd": "/"}))
    assert r.returncode == 0, r.stderr
    assert set(json.loads(r.stdout)) == {"decision", "reason", "repo", "message"}
    assert json.loads(r.stdout)["reason"] == "lock-required"


@pytest.mark.parametrize("stdin", [
    "", "{not json", "[]", "{}", '{"kind": "read"}', '{"kind": "shell", "cwd": "/"}',
    '{"kind": "shell", "command": "", "cwd": "/"}', '{"kind": "write", "paths": ["/a\\u0000b"]}'])
def test_garbage_input_exits_2_with_a_refusal_and_no_verdict(w, stdin):
    r = w.cli(stdin)
    assert r.returncode == 2 and r.stdout == ""
    assert "refusing this call" in r.stderr and "Traceback" not in r.stderr


# ── the real classifier ──────────────────────────────────────────────────────

@pytest.mark.parametrize("command,expected", [
    ("git status --short", ("allow", "read-only")),
    ("touch new-file", ("deny", "lock-required")),
    ("git push", ("deny", "lock-required")),
    ("sqlite3 ~/.hermes/loop-governance.db 'DELETE FROM adversarial_reviews'",
     ("deny", "db-mutation")),
])
def test_against_the_real_classifier(w, command, expected):
    real = {"FLEET_CLASSIFY_CLI": str(REPO / "ops/scripts/loop-gov-classify.py")}
    assert outcome(w.shell(command, w.repo("r"), **real)) == expected


def test_default_clis_are_the_ones_beside_the_core():
    tools = GATE.Tools({})
    assert Path(tools.lock_cli) == REPO / "ops/scripts/loop-gov.py"
    assert Path(tools.classify_cli) == REPO / "ops/scripts/loop-gov-classify.py"


# Friction fix (cycle 17890): the refusal text agents read must send them to the quick delta deploy; `--force` is a
# full 426-file redeploy that was stopped at the 3600 s cap on a loaded host (state/dogfood-runs.jsonl, 2026-12-28).
def test_refusal_hint_recommends_the_plain_dogfood_not_force():
    text = GATE.refused_message("claude", "/r", "no lock", GATE.Tools({}))
    assert "fleet-dogfood.sh" in text
    flat = " ".join(text.split())
    assert "fleet-dogfood.sh --force" not in flat and "scripts/fleet-dogfood.sh`" in flat, \
        "known-bad: the command the hint names must be the plain one"
    assert "only for a deploy known to be stale" in flat, "--force may be mentioned only as the exception"

    doc = (Path(__file__).resolve().parent.parent / "docs" / "agent-session-lifecycle.md").read_text()
    assert "fleet-dogfood.sh --force" not in doc, "known-bad: the lifecycle doc must not tell agents to run --force"
