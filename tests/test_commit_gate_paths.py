"""Commit-gate holes found in the 2026-12-11 hook review, each pinned.

The secret detector runs for real in a throwaway repo; the commit hook's parts
are extracted from the shipped file.
"""

import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOK = (REPO / "ops" / "scripts" / "pre-commit-score").read_text()
DETECTOR = REPO / "ops" / "scripts" / "secret-leak-detector.sh"
AT = "@"  # built at run time so this file holds no address the detector would flag


def run(args, cwd, env):
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=60)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "public"
    env = dict(os.environ, HOME=str(tmp_path), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_COMMITTER_NAME="t", PII_PUBLIC_REPO=str(path),
               GIT_AUTHOR_EMAIL="t" + AT + "example.com", GIT_COMMITTER_EMAIL="t" + AT + "example.com")
    run(["git", "init", "-q", "-b", "main", str(path)], tmp_path, env)
    run(["git", "commit", "-q", "--allow-empty", "-m", "base"], path, env)
    return path, env


def scan(repo, name, text, at=None):
    path, env = repo
    where = at or path
    (where / name).write_text(text)
    run(["git", "add", name], where, env)
    done = run(["bash", str(DETECTOR)], where, env)
    return done.returncode, done.stdout + done.stderr


REAL_ADDRESS = "someone" + AT + "a-real-company.io\n"
CURL = " ".join(["curl", "-u", '"admin:' + "0123456789abcdef0123" + '"', "https://example.com"]) + "\n"


@pytest.mark.parametrize("name", ["plain.sh", "my notes.sh", "café.sh"])
def test_a_credential_is_found_whatever_the_file_is_called(repo, name):
    rc, out = scan(repo, name, CURL)
    assert rc != 0 and "BLOCKED" in out, out


def test_an_address_blocks_in_the_public_repo_and_its_worktrees(repo, tmp_path):
    path, env = repo
    tree = tmp_path / "linked"
    run(["git", "worktree", "add", "-q", "-b", "side", str(tree)], path, env)
    rc, out = scan(repo, "who.md", REAL_ADDRESS, at=tree)
    assert rc != 0 and "BLOCKED" in out, out


def test_an_escaped_newline_before_a_decorator_is_not_an_address(repo):
    rc, out = scan(repo, "gen.py", 'src = "\\n' + AT + 'pytest.mark.timeout(30)\\n"\n')
    assert rc == 0, out


@pytest.mark.parametrize("text", [REAL_ADDRESS, "x = '\\n" + REAL_ADDRESS.strip() + "'\n"])
def test_a_real_address_is_still_refused(repo, text):
    rc, out = scan(repo, "who.py", text)
    assert rc != 0, out


def function(name):
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", HOOK, re.M | re.S).group(0)


@pytest.mark.parametrize("fleet,state,expected", [
    (0, "untracked", "deployed"),  # a project repo never supplies its own gate
    (1, "committed", "repo"),
    (1, "modified", "deployed"),   # nor does an uncommitted edit in the fleet repo
])
def test_which_copy_of_a_gate_script_runs(repo, tmp_path, fleet, state, expected):
    path, env = repo
    deployed = tmp_path / ".steadfaste-fleet" / "scripts" / "gate.py"
    deployed.parent.mkdir(parents=True)
    deployed.write_text("d\n")
    local = path / "ops" / "scripts" / "gate.py"
    local.parent.mkdir(parents=True)
    local.write_text("r\n")
    if state != "untracked":
        run(["git", "add", "ops"], path, env)
        run(["git", "commit", "-q", "-m", "gate"], path, env)
    if state == "modified":
        local.write_text("weakened\n")
    script = (f'IS_FLEET_REPO={fleet}\nREPO_ROOT="{path}"\n' + function("_gate_script")
              + "_gate_script ops/scripts/gate.py gate.py\n")
    got = run(["bash", "-c", script], path, env).stdout.strip()
    assert got == str(local if expected == "repo" else deployed)


def test_staged_path_lists_see_renames_and_non_ascii_names():
    listings = re.findall(r"^[^#\n]*diff --cached[^\n|)]*--name-only[^\n|)]*", HOOK, re.M)
    listings = [x for x in listings if "echo " not in x]
    assert listings
    for line in listings:
        assert "--no-renames" in line and "core.quotePath=false" in line, line


def test_a_commit_with_nothing_to_score_still_reaches_the_later_gates():
    start = HOOK.index("# Collect staged files (skip deletions")
    end = HOOK.index("# ── Secret leak detection")
    assert not re.search(r"^\s*exit 0\s*$", HOOK[start:end], re.M)


def test_the_agents_audit_exit_code_is_kept():
    assert not re.search(r"AGENTS_OUTPUT=\$\([^\n]*\|\| true\)", HOOK)


def test_a_failing_git_does_not_read_as_nothing_to_review(tmp_path):
    spec = importlib.util.spec_from_file_location("prc", REPO / "ops" / "scripts" / "plan-review-check.py")
    prc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prc)
    needs_review, detail = prc.staged_slice(str(tmp_path / "not-a-repo"))
    assert needs_review and "could-not-verify" in detail


@pytest.mark.parametrize("locks,found", [
    ([], "0"),
    (["not json"], "0"),
    (['{"repo_slug": "elsewhere"}'], "0"),
    (["not json", '{"repo_slug": "mine"}'], "1"),
    (["{}"], "1"),  # a legacy lock names no repo
])
def test_which_locks_count_for_a_repo(tmp_path, locks, found):
    for number, body in enumerate(locks):
        (tmp_path / f".governance-s{number}.json").write_text(body)
    script = function("_lock_for_repo") + f'_lock_for_repo "{tmp_path}" mine\n'
    assert run(["bash", "-c", script], tmp_path, dict(os.environ)).stdout.strip() == found


def test_parallel_scans_report_every_failure_in_staged_order(tmp_path):
    scanner = tmp_path / "scan.py"
    scanner.write_text(
        "import sys\n"
        "name, level = sys.argv[2], sys.argv[4]\n"
        "print('CRITICAL', name, level)\n"
        "sys.exit(1 if 'bad' in name else 0)\n")
    names = [f"f{number}" for number in range(20)]
    names[3], names[11] = "tests/bad-first", "bad-second"
    script = ("set -euo pipefail\n"
              f'ADVERSARIAL_SCRIPT="{scanner}"\nREPO_ROOT="{tmp_path}"\n'
              'ADV_FAILED=0\nADV_SCANNED=0\nADV_A4_PREFIXES="plugins/|tests/"\n'
              + function("_adv_scan_all")
              + '_adv_scan_all "$1"\necho "$ADV_SCANNED $ADV_FAILED"\n')
    done = run(["bash", "-c", script, "bash", "\n".join(names)], tmp_path, dict(os.environ))
    out = done.stdout
    assert out.strip().splitlines()[-1] == "20 2", done.stderr + out
    assert out.index("tests/bad-first (level A4)") < out.index("bad-second (level A2)")
