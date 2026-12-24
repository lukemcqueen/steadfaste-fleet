"""secret-leak-detector.sh decides "is this the public repo?" correctly from a linked worktree.

Known-bad case (2026-12-24): git exports GIT_DIR to a hook run from a linked worktree, and an inherited
GIT_DIR overrides the current folder. The detector asked "which repo is PII_PUBLIC_REPO?" by changing
into it and running `git rev-parse --git-common-dir`, got the COMMITTING repo's answer both times, and so
treated every linked worktree of a private project as the public repo: real addresses BLOCKED instead of
WARNED. A main checkout was unaffected (git does not export GIT_DIR there), which hid it.

Every case makes a real `git commit` through a real pre-commit hook, because the flaw lives in the
environment git hands a hook; calling the script directly (tests/test_leak_detector_binary.py) cannot see it.
"""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ops" / "scripts" / "secret-leak-detector.sh"
# Built at runtime so this file itself holds nothing for the scanner to flag.
EMAIL_LINE = "contact = someone" + "@" + "real-corp.io\n"
# The detector's own real-credential rule (3a): curl -u with a 12+ alphanumeric password.
SECRET_LINE = "curl " + "-u " + '"admin:' + "9f8e7d6c5b4a3f2e1d0c" + '" https://host.invalid/\n'


def _clean_env(**extra):
    # This test may itself run inside a git hook; it must not hand that hook's repo to the throwaway ones.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com", **extra)
    return env


def _git(cwd, *args, env=None, check=True):
    return subprocess.run(["git", "-C", str(cwd), *args], env=env or _clean_env(), check=check,
                          capture_output=True, text=True, timeout=120)


def _make_repo(base, name):
    """A repo with one commit, the detector as its pre-commit hook, and one linked worktree."""
    main = base / name
    _git(base, "init", "-q", "-b", "main", str(main))
    hooks = main / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "pre-commit"
    hook.write_text(f'#!/usr/bin/env bash\nexec bash "{SCRIPT}"\n')
    hook.chmod(0o755)
    # Local config beats the host's global core.hooksPath, and linked worktrees share it.
    _git(main, "config", "core.hooksPath", str(hooks))
    _git(main, "config", "commit.gpgsign", "false")
    (main / "README").write_text("seed\n")
    _git(main, "add", "README")
    _git(main, "commit", "-q", "-m", "seed")
    linked = base / f"{name}-linked"
    _git(main, "worktree", "add", "-q", "-b", f"{name}-wt", str(linked))
    return {"main": main, "linked": linked}


@pytest.fixture(scope="module")
def repos(tmp_path_factory):
    base = tmp_path_factory.mktemp("leak-scope")
    return {"public": _make_repo(base, "public"), "private": _make_repo(base, "private")}


def _commit(repos, kind, checkout, line, tag):
    tree = repos[kind][checkout]
    name = f"{tag}-{kind}-{checkout}.txt"
    (tree / name).write_text(line)
    env = _clean_env(PII_PUBLIC_REPO=str(repos["public"]["main"]))
    _git(tree, "add", name, env=env)
    before = _git(tree, "rev-parse", "HEAD").stdout
    r = _git(tree, "commit", "-m", tag, env=env, check=False)
    committed = _git(tree, "rev-parse", "HEAD").stdout != before
    if not committed:
        _git(tree, "rm", "-q", "--cached", name)
    return r, committed, r.stdout + r.stderr


CHECKOUTS = ["main", "linked"]


@pytest.mark.parametrize("checkout", CHECKOUTS)
def test_real_email_in_a_private_repo_warns_and_commits(repos, checkout):
    r, committed, out = _commit(repos, "private", checkout, EMAIL_LINE, "email")
    assert committed and r.returncode == 0, out
    assert "real-corp.io" in out and "BLOCKED" not in out, out  # warned, not silently skipped


@pytest.mark.parametrize("checkout", CHECKOUTS)
def test_real_email_in_the_public_repo_blocks(repos, checkout):
    r, committed, out = _commit(repos, "public", checkout, EMAIL_LINE, "email")
    assert not committed and r.returncode != 0, out
    assert "BLOCKED" in out and "real-corp.io" in out, out


@pytest.mark.parametrize("checkout", CHECKOUTS)
@pytest.mark.parametrize("kind", ["private", "public"])
def test_real_credential_blocks_everywhere(repos, kind, checkout):
    r, committed, out = _commit(repos, kind, checkout, SECRET_LINE, "secret")
    assert not committed and r.returncode != 0, out
    assert "BLOCKED" in out, out


def test_partial_commit_by_path_is_still_scanned_in_a_linked_worktree(repos):
    """`git commit -- <path>` hands the hook a temporary GIT_INDEX_FILE; the scan must keep reading it.

    The address is NEVER `git add`ed, so it exists only in that temporary index: a script that dropped the
    inherited GIT_INDEX_FILE would read the regular index, see the clean copy and let the commit through.
    """
    tree = repos["public"]["linked"]
    env = _clean_env(PII_PUBLIC_REPO=str(repos["public"]["main"]))
    (tree / "partial.txt").write_text("nothing to see\n")
    _git(tree, "add", "partial.txt", env=env)
    _git(tree, "commit", "-q", "-m", "clean partial", env=env)
    (tree / "partial.txt").write_text(EMAIL_LINE)
    assert "real-corp.io" not in _git(tree, "show", ":partial.txt", env=env).stdout  # regular index is clean
    r = _git(tree, "commit", "-m", "partial", "--", "partial.txt", env=env, check=False)
    _git(tree, "checkout", "-q", "--", "partial.txt")
    assert r.returncode != 0 and "BLOCKED" in r.stdout + r.stderr, r.stdout + r.stderr


def test_public_repo_committed_through_an_explicit_git_dir_still_blocks(repos, tmp_path):
    """`git --git-dir=<public>/.git --work-tree=<elsewhere> commit`: the work tree has no .git entry, so the
    committing repo can only be identified by the GIT_DIR git hands the hook. That inherited value is the
    truth about the COMMITTING repo; only the lookup of PII_PUBLIC_REPO must ignore it."""
    tree = tmp_path / "detached-tree"
    tree.mkdir()
    (tree / "README").write_text("seed\n")
    (tree / "explicit.txt").write_text(EMAIL_LINE)
    env = _clean_env(PII_PUBLIC_REPO=str(repos["public"]["main"]))
    base = ["git", f"--git-dir={repos['public']['main'] / '.git'}", f"--work-tree={tree}"]

    def run(*args):
        return subprocess.run([*base, *args], cwd=tree, env=env, capture_output=True, text=True, timeout=120)

    assert run("add", "explicit.txt").returncode == 0
    r = run("commit", "-m", "explicit")
    run("rm", "-q", "--cached", "explicit.txt")
    assert r.returncode != 0 and "BLOCKED" in r.stdout + r.stderr, r.stdout + r.stderr
