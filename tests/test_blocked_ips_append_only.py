#!/usr/bin/env python3
"""Append-only guard for ops/install/deploy/nginx/blocked_ips.add (pre-commit).

The guard block is extracted LIVE from ops/scripts/pre-commit-score (from its
start marker to the next `# ──` section marker) and run with bash inside a
throwaway git repo, so these assertions cannot drift from the shipped hook.

    python3 -m pytest tests/test_blocked_ips_append_only.py -q
"""
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "ops/scripts/pre-commit-score"
START = "# ── Append-only guard: blocked_ips.add"
BIP = "ops/install/deploy/nginx/blocked_ips.add"


def extract_block(text, start_prefix):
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


BLOCK = extract_block(HOOK.read_text(encoding="utf-8"), START)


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
    def __init__(self, root):
        self.root = root / "repo"
        self.root.mkdir()
        self.env = git_env(root)
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, env=self.env,
                              capture_output=True, text=True, check=True).stdout

    def write(self, rel, data: bytes):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def commit_file(self, rel, data: bytes, msg="c"):
        self.write(rel, data)
        self.git("add", rel)
        self.git("commit", "-q", "-m", msg)

    def run_guard(self):
        script = "set -euo pipefail\n" + BLOCK + "\nexit 0\n"
        return subprocess.run(["bash", "-c", script], cwd=self.root, env=self.env,
                              capture_output=True, text=True)


INITIAL = b"1.1.1.1\n2.2.2.2\n"


@pytest.fixture
def repo(tmp_path):
    r = Repo(tmp_path)
    r.commit_file(BIP, INITIAL)
    return r


def assert_refused(res):
    assert res.returncode == 1, (res.returncode, res.stdout, res.stderr)
    assert "No bypass flags — fix the file." in res.stdout
    assert "--no-verify" not in res.stdout


def test_block_extracted_live():
    assert BLOCK.strip(), "append-only guard block not found in pre-commit-score"
    assert BIP in BLOCK
    code = "\n".join(l for l in BLOCK.splitlines() if not l.lstrip().startswith("#"))
    assert "grep -cP" not in code and "grep -P" not in code   # no GNU-only grep
    assert "--no-verify" not in BLOCK


def test_shrink_refused(repo):
    repo.write(BIP, b"1.1.1.1\n")
    repo.git("add", BIP)
    assert_refused(repo.run_guard())


# ── Sanctioned-removal exemption (2026-12-08 incident fix) ──
# A removal is allowed ONLY when blocked_ips.removals is staged in the same
# commit and names EXACTLY the removed IPs. This is the operator-authorized
# false-positive-removal path the runbook documents (step 3 of
# blocklist-cleanup-ddos-relax.md).

REMOVALS = "ops/install/deploy/nginx/blocked_ips.removals"


def test_removal_without_manifest_refused(repo):
    repo.write(BIP, b"1.1.1.1\n")
    repo.git("add", BIP)
    assert_refused(repo.run_guard())


def test_removal_with_unstaged_manifest_refused(repo):
    repo.write(BIP, b"1.1.1.1\n")
    repo.git("add", BIP)
    repo.write(REMOVALS, b"2.2.2.2\n")   # on disk but NOT staged
    assert_refused(repo.run_guard())


def test_removal_with_mismatched_manifest_refused(repo):
    repo.write(BIP, b"1.1.1.1\n")
    repo.write(REMOVALS, b"9.9.9.9\n")   # names the wrong IP
    repo.git("add", BIP, REMOVALS)
    res = repo.run_guard()
    assert res.returncode == 1, (res.stdout, res.stderr)
    assert "removal manifest does not match" in res.stdout


def test_removal_with_exact_manifest_passes(repo):
    repo.write(BIP, b"1.1.1.1\n")
    repo.write(REMOVALS, b"# operator-authorized removal 2026-12-08\n2.2.2.2\n")
    repo.git("add", BIP, REMOVALS)
    res = repo.run_guard()
    assert res.returncode == 0, (res.stdout, res.stderr)


def test_removal_with_extra_manifest_entry_refused(repo):
    # Manifest covers MORE than the diff: refused (no silent over-declaration).
    repo.write(BIP, b"1.1.1.1\n")
    repo.write(REMOVALS, b"2.2.2.2\n9.9.9.9\n")
    repo.git("add", BIP, REMOVALS)
    res = repo.run_guard()
    assert res.returncode == 1, (res.stdout, res.stderr)
    assert "removal manifest does not match" in res.stdout


def test_replace_one_line_refused(repo):
    repo.write(BIP, b"1.1.1.1\n9.9.9.9\n")
    repo.git("add", BIP)
    assert_refused(repo.run_guard())


def test_staged_deletion_refused(repo):
    repo.git("rm", "-q", BIP)
    assert_refused(repo.run_guard())


def test_unterminated_head_extension_refused(tmp_path):
    r = Repo(tmp_path)
    r.commit_file(BIP, b"1.1.1.1\n2.2.2.2")          # no trailing newline at HEAD
    r.write(BIP, b"1.1.1.1\n2.2.2.20\n")              # "append" that rewrites the last entry
    r.git("add", BIP)
    assert_refused(r.run_guard())


def test_append_ipv4_and_ipv6_passes(repo):
    repo.write(BIP, INITIAL + b"3.3.3.3\n2001:db8::1\n")
    repo.git("add", BIP)
    res = repo.run_guard()
    assert res.returncode == 0, (res.stdout, res.stderr)


def test_staged_blob_is_checked_not_working_copy(repo):
    # Stage a destructive edit, then restore the working copy: the guard must
    # judge what will be COMMITTED.
    repo.write(BIP, b"1.1.1.1\n")
    repo.git("add", BIP)
    repo.write(BIP, INITIAL + b"3.3.3.3\n")
    assert_refused(repo.run_guard())


def test_first_add_not_at_head_passes(tmp_path):
    r = Repo(tmp_path)
    r.commit_file("README", b"x\n")
    r.write(BIP, b"1.1.1.1\n")
    r.git("add", BIP)
    res = r.run_guard()
    assert res.returncode == 0, (res.stdout, res.stderr)


def test_unborn_head_passes(tmp_path):
    r = Repo(tmp_path)
    r.write(BIP, b"1.1.1.1\n")
    r.git("add", BIP)
    res = r.run_guard()
    assert res.returncode == 0, (res.stdout, res.stderr)


def test_branch_ref_to_missing_object_refused(repo):
    # A corrupt ref must NOT be mistaken for an unborn branch.
    repo.write(BIP, b"")
    repo.git("add", BIP)
    ref = repo.root / ".git/refs/heads/main"
    assert ref.is_file()
    ref.write_text("0123456789abcdef0123456789abcdef01234567\n")
    res = repo.run_guard()
    assert_refused(res)
    assert "does not resolve" in res.stdout or "missing or corrupt" in res.stdout, res.stdout


def test_unrelated_commit_untouched(repo):
    repo.write("README", b"x\n")
    repo.git("add", "README")
    res = repo.run_guard()
    assert res.returncode == 0, (res.stdout, res.stderr)
