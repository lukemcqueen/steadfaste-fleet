"""repo-scan.inc.sh (plan H3): the one repo scan fleet-update.sh pins with."""
from __future__ import annotations

import re

from fleet_fixture import BASH32, REPO, needs_bash32

FLEET_UPDATE = REPO / "ops" / "scripts" / "fleet-update.sh"


def scan(env, body, **kw):
    return env.bash(f'set -euo pipefail; . "$INSTALL/repo-scan.inc.sh"; {body}', **kw)


def _repos(env):
    root = env.scan_root
    clone = env.make_clone(root / "proj" / "clone")
    wt = root / "proj" / "wt"
    env.git("-C", str(clone), "worktree", "add", "-q", str(wt))
    bare = root / "srv" / "deploy.git"
    env.git("init", "-q", "--bare", str(bare))
    env.make_clone(root / "u" / "Library" / "hidden")
    env.make_clone(root / "app" / "node_modules" / "dep")
    deep = root / "a/b/c/d/e/f/g/h/i"
    env.make_clone(deep)
    return clone, wt, bare


def test_scan_matches_git_file_dir_and_bare_and_prunes(fleet_env):
    clone, wt, bare = _repos(fleet_env)
    r = scan(fleet_env, "fleet_scan_repos | tr '\\0' '\\n'")
    found = set(r.stdout.split())
    assert {str(clone), str(wt), str(bare)} <= found
    assert not any("Library" in f or "node_modules" in f for f in found)
    assert not any(f.endswith("/i") for f in found), "maxdepth 8"


def test_scan_roots_come_from_the_seam_only_under_fleet_test(fleet_env):
    r = scan(fleet_env, "fleet_scan_roots")
    assert r.stdout.strip() == str(fleet_env.scan_root)
    r = scan(fleet_env, "fleet_scan_roots", unset=("FLEET_TEST",))
    assert r.stdout.strip() == "/home:/opt:/srv:/var/www:/var/repo:/Users"


def test_hooks_dir_is_the_repos_own_even_with_global_hookspath(fleet_env):
    clone, wt, bare = _repos(fleet_env)
    fleet_env.git("config", "--global", "core.hooksPath", str(fleet_env.deploy / "hooks"))
    for repo, want in ((clone, clone / ".git" / "hooks"), (wt, clone / ".git" / "hooks"),
                       (bare, bare / "hooks")):
        r = scan(fleet_env, f'fleet_repo_hooks_dir "{repo}"')
        assert r.stdout.strip() == str(want.resolve()), (repo, r.stdout, r.stderr)


def test_pin_pins_repos_with_own_hooks_only(fleet_env):
    clone, wt, bare = _repos(fleet_env)
    hooks = clone / ".git" / "hooks"
    (hooks / "post-receive").write_text("#!/bin/sh\n")
    (hooks / "post-receive").chmod(0o755)
    plain = fleet_env.make_clone(fleet_env.scan_root / "plain")
    for s in (plain / ".git" / "hooks").glob("*"):
        if not s.name.endswith(".sample"):
            s.unlink()
    r = scan(fleet_env, "fleet_pin_repos_with_own_hooks")
    assert r.returncode == 0, r.stderr
    got = fleet_env.git("-C", str(clone), "config", "--local", "core.hooksPath").stdout.strip()
    assert got == str(hooks.resolve())
    r2 = fleet_env.git("-C", str(plain), "config", "--local", "core.hooksPath", check=False)
    assert r2.stdout.strip() == ""


def test_fleet_update_pins_through_the_shared_scan():
    src = FLEET_UPDATE.read_text()
    body = src[src.index("pin_repos_with_own_hooks() {"):]
    body = body[:body.index("\n}\n")]
    assert "fleet_pin_repos_with_own_hooks" in body
    assert "find " not in body, "no second scan inside fleet-update.sh"
    assert "repo-scan.inc.sh" in src


@needs_bash32
def test_scan_under_bash32(fleet_env):
    clone, wt, bare = _repos(fleet_env)
    r = scan(fleet_env, "fleet_scan_repos | tr '\\0' '\\n'; fleet_pin_repos_with_own_hooks",
             interp=BASH32)
    assert r.returncode == 0, r.stderr
    assert str(wt) in r.stdout


# ── fleet hook identity, ownership, unwritable hooks dirs (impl review c11920) ──

HOOK_SOURCES = {"pre-commit": "pre-commit-score", "pre-push": "pre-push-pull",
                "post-commit": "post-commit-audit", "post-push": "post-push-audit",
                "prepare-commit-msg": "prepare-commit-msg-session"}


def test_each_fleet_hook_source_carries_its_exact_header(fleet_env):
    """The matcher's header lines are pinned to the sources: editing a header without
    the matcher would orphan every installed copy."""
    for hook, src in HOOK_SOURCES.items():
        f = fleet_env.tmp / "hooks" / hook
        f.parent.mkdir(exist_ok=True)
        f.write_bytes((REPO / "ops" / "scripts" / src).read_bytes())
        r = scan(fleet_env, f'fleet_is_fleet_hook "{f}" && echo yes || echo no')
        assert r.stdout.strip() == "yes", (hook, r.stderr)


def test_lookalike_user_hook_is_not_a_fleet_hook_and_is_never_refreshed(fleet_env):
    repo = fleet_env.make_clone(fleet_env.scan_root / "mine")
    hooks = repo / ".git" / "hooks"
    user = "#!/bin/sh\n# Git pre-commit hook for lint\nexec make lint\n"
    (hooks / "pre-commit").write_text(user)
    (hooks / "pre-commit").chmod(0o755)
    (fleet_env.deploy / "scripts").mkdir(parents=True)
    (fleet_env.deploy / "scripts" / "pre-commit-score").write_bytes(
        (REPO / "ops/scripts/pre-commit-score").read_bytes())
    r = scan(fleet_env, f'fleet_is_fleet_hook "{hooks}/pre-commit" && echo yes || echo no')
    assert r.stdout.strip() == "no"
    r = scan(fleet_env, "fleet_pin_repos_with_own_hooks")
    assert r.returncode == 0, r.stderr
    assert (hooks / "pre-commit").read_text() == user


def test_pin_skips_repos_the_invoking_user_does_not_own(fleet_env):
    repo = fleet_env.make_clone(fleet_env.scan_root / "theirs")
    hooks = repo / ".git" / "hooks"
    (hooks / "post-receive").write_text("#!/bin/sh\n")
    (hooks / "post-receive").chmod(0o755)
    # Model "owned by someone else" by overriding the ownership predicate after sourcing.
    r = scan(fleet_env, "fleet_repo_owned_by_me() { return 1; }; fleet_pin_repos_with_own_hooks")
    assert r.returncode == 0, r.stderr
    got = fleet_env.git("-C", str(repo), "config", "--local", "core.hooksPath", check=False)
    assert got.stdout.strip() == "", "a repo the user does not own is never pinned"


def test_unwritable_hooks_dir_warns_and_does_not_abort(fleet_env):
    repo = fleet_env.make_clone(fleet_env.scan_root / "ro")
    hooks = repo / ".git" / "hooks"
    stale = "#!/usr/bin/env bash\n#  pre-commit-score — Git pre-commit hook (secondary logger)\nold\n"
    (hooks / "pre-commit").write_text(stale)
    (hooks / "pre-commit").chmod(0o444)
    (fleet_env.deploy / "scripts").mkdir(parents=True)
    (fleet_env.deploy / "scripts" / "pre-commit-score").write_bytes(
        (REPO / "ops/scripts/pre-commit-score").read_bytes())
    hooks.chmod(0o555)
    try:
        r = scan(fleet_env, "fleet_refresh_pinned_hook_files " + str(hooks) + "; echo AFTER")
    finally:
        hooks.chmod(0o755)
    assert r.returncode == 0, r.stderr
    assert "AFTER" in r.stdout, "set -e caller kept running"
    assert "could not refresh pre-commit hook" in r.stderr
    assert (hooks / "pre-commit").read_text() == stale


# ── push keepalive ───────────────────────────────────────────────────────────
def _ssh_command(env, repo):
    return env.run(["git", "-C", str(repo), "config", "--get", "core.sshCommand"]).stdout.strip()


def test_push_keepalive_is_set_once_and_reaches_worktrees(fleet_env):
    clone, wt, _bare = _repos(fleet_env)
    r = scan(fleet_env, f'fleet_ensure_push_keepalive "{clone}"')
    assert "set core.sshCommand" in r.stdout, r.stderr
    for repo in (clone, wt):
        assert "ServerAliveInterval=30" in _ssh_command(fleet_env, repo)
    r = scan(fleet_env, f'fleet_ensure_push_keepalive "{clone}"')
    assert r.returncode == 0 and r.stdout == "", "a second run changes nothing"


def test_push_keepalive_keeps_the_persons_own_ssh_command(fleet_env):
    clone, _wt, _bare = _repos(fleet_env)
    fleet_env.git("config", "--global", "core.sshCommand", "ssh -i /k")
    scan(fleet_env, f'fleet_ensure_push_keepalive "{clone}"')
    assert _ssh_command(fleet_env, clone) == "ssh -i /k"


def test_push_keepalive_skips_a_path_that_is_no_repo(fleet_env):
    r = scan(fleet_env, f'fleet_ensure_push_keepalive "{fleet_env.home}/none"; echo END')
    assert r.stdout.strip() == "END", r.stderr


def test_the_deploy_sets_the_push_keepalive():
    assert 'fleet_ensure_push_keepalive "$CANONICAL_REPO"' in FLEET_UPDATE.read_text(encoding="utf-8")
