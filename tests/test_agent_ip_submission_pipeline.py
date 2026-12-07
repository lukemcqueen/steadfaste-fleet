#!/usr/bin/env python3
"""agent-ip-submission.sh commits through the hooks as a SANCTIONED pipeline commit.

No hook skipping and no forged governance lock: the script writes the fresh
pipeline marker, stages only the blocklist files, and its commit subject is
one the pre-push pipeline exception recognises. The pre-commit sanction block
and the pre-push pipeline block are extracted LIVE from the shipped hooks and
run with bash in a throwaway repo, so these checks cannot drift from them.

    python3 -m pytest tests/test_agent_ip_submission_pipeline.py -q
"""
import datetime
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "ops/scripts/agent/agent-ip-submission.sh"
PRE_COMMIT = REPO / "ops/scripts/pre-commit-score"
PRE_PUSH = REPO / "ops/scripts/pre-push-pull"
SCRIPT_TEXT = SCRIPT.read_text(encoding="utf-8")
BLOCKLIST = "ops/install/deploy/nginx/blocked_ips.add"


def extract_until_section(text, start_prefix):
    """From the line starting with start_prefix to the next column-0 `# ──`."""
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.startswith(start_prefix):
            out = [line]
            for nxt in lines[i + 1:]:
                if nxt.startswith("# ──"):
                    break
                out.append(nxt)
            return "".join(out)
    return ""


def extract_until_outer_fi(text, start_marker):
    """From the (indented) marker line to just before the next column-0 `fi`."""
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.strip().startswith(start_marker):
            out = [line]
            for nxt in lines[i + 1:]:
                if nxt.rstrip("\n") == "fi":
                    break
                out.append(nxt)
            return "".join(out)
    return ""


PRECOMMIT_BLOCK = extract_until_section(
    PRE_COMMIT.read_text(encoding="utf-8"), "# ── Sanctioned pipeline commit exception")
PREPUSH_BLOCK = extract_until_outer_fi(
    PRE_PUSH.read_text(encoding="utf-8"), "# ── Sanctioned pipeline push exception")


def script_added_files():
    """Every path agent-ip-submission.sh `git add`s, parsed from the script."""
    files = []
    for m in re.finditer(r"git add ([^|&;\n]+)", SCRIPT_TEXT):
        for tok in m.group(1).split():
            if tok.startswith("ops/") and tok not in files:
                files.append(tok)
    return files


def script_commit_subject():
    m = re.search(r'git commit[^\n]*?-m "([^"]+)"', SCRIPT_TEXT)
    assert m, "no `git commit -m \"...\"` found in agent-ip-submission.sh"
    return m.group(1).replace("${NEW_COUNT}", "3")


def prepush_subject_pattern():
    m = re.search(r"^\s*(auto:\S*)\)\s*:", PREPUSH_BLOCK, re.M)
    assert m, "pre-push pipeline subject case pattern not found"
    return m.group(1)


def git_env(home):
    env = dict(os.environ)
    env.update({
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    })
    return env


class Repo:
    def __init__(self, tmp):
        self.home = tmp / "home"
        self.home.mkdir()
        self.root = tmp / "repo"
        self.root.mkdir()
        self.env = git_env(self.home)
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, env=self.env,
                              capture_output=True, text=True, check=True).stdout.strip()

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, files, msg):
        for rel, text in files.items():
            self.write(rel, text)
        self.git("add", *files)
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "HEAD")

    @property
    def marker(self):
        return self.home / ".steadfaste-fleet/state/.pipeline-commit"

    def write_marker(self):
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text("")

    def bash(self, script):
        return subprocess.run(["bash", "-c", script], cwd=self.root, env=self.env,
                              capture_output=True, text=True)


# ── pre-commit sanction ───────────────────────────────────────────────────

@pytest.fixture
def staged_repo(tmp_path):
    r = Repo(tmp_path)
    files = script_added_files()
    r.commit({f: "1.1.1.1\n" for f in files}, "init")
    for f in files:
        r.write(f, "1.1.1.1\n2.2.2.2\n")
    r.git("add", *files)
    return r


def run_precommit_sanction(r):
    script = ("set -euo pipefail\n" + PRECOMMIT_BLOCK +
              '\necho "SANCTIONED_PIPELINE=$SANCTIONED_PIPELINE"\n')
    res = r.bash(script)
    assert res.returncode == 0, (res.stdout, res.stderr)
    return res.stdout


def test_blocks_extracted_live():
    assert PRECOMMIT_BLOCK.strip(), "pre-commit sanctioned-pipeline block not found"
    assert PREPUSH_BLOCK.strip(), "pre-push pipeline sanction block not found"
    assert "SANCTIONED_PIPELINE=" in PRECOMMIT_BLOCK
    assert "LOCK_FOUND=1" in PREPUSH_BLOCK


def test_script_stages_only_blocklist_files():
    files = script_added_files()
    assert BLOCKLIST in files
    for f in files:
        assert re.fullmatch(r"ops/install/deploy/nginx/blocked_ips\.(add|submit)", f), f


def test_fresh_marker_and_script_files_sanctioned(staged_repo):
    staged_repo.write_marker()
    out = run_precommit_sanction(staged_repo)
    assert "Sanctioned pipeline commit" in out
    assert "SANCTIONED_PIPELINE=1" in out


def test_extra_staged_file_not_sanctioned(staged_repo):
    staged_repo.write_marker()
    staged_repo.write("README.md", "x\n")
    staged_repo.git("add", "README.md")
    out = run_precommit_sanction(staged_repo)
    assert "SANCTIONED_PIPELINE=0" in out


def test_stale_marker_not_sanctioned(staged_repo):
    staged_repo.write_marker()
    old = datetime.datetime.now() - datetime.timedelta(minutes=20)
    subprocess.run(["touch", "-t", old.strftime("%Y%m%d%H%M.%S"), str(staged_repo.marker)],
                   check=True)
    out = run_precommit_sanction(staged_repo)
    assert "SANCTIONED_PIPELINE=0" in out


def test_no_marker_not_sanctioned(staged_repo):
    out = run_precommit_sanction(staged_repo)
    assert "SANCTIONED_PIPELINE=0" in out


# ── the script itself ─────────────────────────────────────────────────────

def test_script_has_no_hook_skip_and_no_forged_lock():
    assert "--no-verify" not in SCRIPT_TEXT
    assert ".governance-" not in SCRIPT_TEXT
    assert "_create_gov_lock" not in SCRIPT_TEXT and "_GOV_LOCK" not in SCRIPT_TEXT


def test_script_writes_marker_before_commit_and_cleans_on_exit():
    assert ".steadfaste-fleet/state/.pipeline-commit" in SCRIPT_TEXT
    assert re.search(r"^trap '[^']*_remove_pipe_marker[^']*' EXIT", SCRIPT_TEXT, re.M)
    create = SCRIPT_TEXT.index("\n  _create_pipe_marker")
    commit = SCRIPT_TEXT.index("git commit ")
    assert create < commit


def test_commit_subject_matches_live_prepush_pattern():
    subject = script_commit_subject()
    pattern = prepush_subject_pattern()
    res = subprocess.run(
        ["bash", "-c", 'case "$1" in ' + pattern + ') echo yes ;; *) echo no ;; esac', "_", subject],
        capture_output=True, text=True, check=True)
    assert res.stdout.strip() == "yes", (subject, pattern)


# ── pre-push pipeline sanction ────────────────────────────────────────────

def run_prepush_sanction(r):
    script = ("set -euo pipefail\nLOCK_FOUND=0\nFLEET_REPO_TOP=/x\n_REPO_TOP=/x\n"
              + PREPUSH_BLOCK + '\necho "LOCK_FOUND=$LOCK_FOUND"\n')
    res = r.bash(script)
    assert res.returncode == 0, (res.stdout, res.stderr)
    return res.stdout


@pytest.fixture
def push_repo(tmp_path):
    r = Repo(tmp_path)
    base = r.commit({BLOCKLIST: "1.1.1.1\n", "README.md": "x\n"}, "base")
    r.git("update-ref", "refs/remotes/origin/main", base)
    return r


def test_prepush_pipeline_commits_touching_only_blocklist_sanctioned(push_repo):
    subject = script_commit_subject()
    push_repo.commit({BLOCKLIST: "1.1.1.1\n2.2.2.2\n"}, subject)
    push_repo.commit({BLOCKLIST: "1.1.1.1\n2.2.2.2\n3.3.3.3\n",
                      "ops/install/deploy/nginx/blocked_ips.submit": ""}, subject)
    assert "LOCK_FOUND=1" in run_prepush_sanction(push_repo)


def test_prepush_pipeline_subject_with_other_file_not_sanctioned(push_repo):
    subject = script_commit_subject()
    push_repo.commit({BLOCKLIST: "1.1.1.1\n2.2.2.2\n", "README.md": "y\n"}, subject)
    assert "LOCK_FOUND=0" in run_prepush_sanction(push_repo)


def test_prepush_later_non_pipeline_file_not_sanctioned(push_repo):
    subject = script_commit_subject()
    push_repo.commit({BLOCKLIST: "1.1.1.1\n2.2.2.2\n"}, subject)
    push_repo.commit({"ops/scripts/evil.sh": "echo hi\n"}, subject)
    assert "LOCK_FOUND=0" in run_prepush_sanction(push_repo)


def test_prepush_non_pipeline_subject_not_sanctioned(push_repo):
    push_repo.commit({BLOCKLIST: "1.1.1.1\n2.2.2.2\n"}, "fix: blocklist")
    assert "LOCK_FOUND=0" in run_prepush_sanction(push_repo)


def test_dedup_is_whole_line(tmp_path):
    """1.2.3.4 must be added even when 11.2.3.45 is already listed (was a substring match)."""
    script = (REPO / "ops" / "scripts" / "agent" / "agent-ip-submission.sh").read_text()
    start = script.index("# ── Deduplicate against blocked_ips.add ──")
    end = script.index("NEW_COUNT=", start)
    add = tmp_path / "blocked_ips.add"
    add.write_text("11.2.3.45\n5.6.7.8\n")
    harness = tmp_path / "h.sh"
    harness.write_text(
        f'ADD_FILE="{add}"\nVALID_IPS=$(printf "1.2.3.4\\n5.6.7.8\\n")\n'
        + script[start:end] + '\nprintf "%s" "$NEW_ENTRIES"\n')
    out = subprocess.run(["bash", str(harness)], capture_output=True, text=True, check=True).stdout
    assert out.split() == ["1.2.3.4"], out


def test_prepush_grep_error_is_not_sanctioned(push_repo, tmp_path):
    """ADV-11598-76: if the file-allowlist grep ERRORS (exit 2), the commit is not treated as
    blocklist-only. A stub grep fails only that invocation; every other grep is the real one."""
    stub = tmp_path / "bin"
    stub.mkdir()
    real = shutil.which("grep")
    (stub / "grep").write_text(
        "#!/bin/bash\n"
        'case "$*" in *-vE*blocked_ips*) exit 2 ;; esac\n'
        f'exec {real} "$@"\n')
    (stub / "grep").chmod(0o755)
    push_repo.commit({BLOCKLIST: "1.1.1.1\n2.2.2.2\n"}, script_commit_subject())
    assert "LOCK_FOUND=1" in run_prepush_sanction(push_repo)  # control: real grep
    push_repo.env = {**push_repo.env, "PATH": f"{stub}:{push_repo.env.get('PATH', '')}"}
    assert "LOCK_FOUND=0" in run_prepush_sanction(push_repo)
