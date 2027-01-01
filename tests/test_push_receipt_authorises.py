#!/usr/bin/env python3
"""A CLEAN review receipt authorises a lock-free push — hook + enforcer, ONE rule.

    python3 tests/test_push_receipt_authorises.py     # exit 0 = pass

WHY (friction, 2026-10-10): closing a cycle RELEASES the lock, and the push gate
demands an ACTIVE one — so every close needed a second, no-content 'push-<what>'
cycle purely to carry the lock. That is the mis-framed-cycle shape cycle 12012 was
refused for, and it cost 3 such cycles in one session (12009, 12010, 12021).

A CLEAN review receipt is a STRONGER authorisation than a lock: the close writes it
only after the self-adversarial review of that range returns CLEAN, and it is bound
to the content being pushed (reviewed_blobs), so a commit added after the close
invalidates it. This test asserts the carve-out in BOTH directions, at all three
layers that must agree:

  1. the shared rule  — ops/scripts/lib/review-receipt-check.py (scan_covering + --scan)
  2. the hook         — ops/scripts/pre-push-pull (wiring, then the hook itself run on a
                        throwaway home and repo, refusing and allowing)
  3. the enforcer     — plugins/governance-enforcer/__init__.py (decision function,
                        driven hermetically with a throwaway state dir + temp repo)

Hermetic by construction: every receipt lives in a tempfile state dir and every repo
is a throwaway git repo. Nothing here reads or writes the live governance state, so it
cannot pass or fail by accident — and it cannot fabricate a receipt for a real push.
"""
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CHECK = REPO / "ops/scripts/lib/review-receipt-check.py"
HOOK = REPO / "ops/scripts/pre-push-pull"
ENFORCER = REPO / "plugins/governance-enforcer/__init__.py"

failures = []


def check(name, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {name}: got={got!r} want={want!r}")
    if not ok:
        failures.append(name)


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def _mk_repo(tmp):
    """A repo with a base commit and one reviewed commit; returns (repo, base, tip).

    Each call gets its OWN directory (mkdtemp): the sections below each need a repo
    and a shared path would collide on the second call.
    """
    repo = Path(tempfile.mkdtemp(prefix="repo-", dir=str(tmp)))
    (repo / "mcp-servers").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    # This throwaway repo gets no hooks, as in tests/test_write_gate_core.py: the host's global
    # hooks refuse a fixture commit by "t" inside an agent session (seen 2026-12-24: every check
    # that needs the two commits failed with "range blobs resolve"). The hook under test is run
    # by the tests that name it, never through this repo's config.
    _git(repo, "config", "core.hooksPath", os.path.join(str(repo), ".git", "no-hooks"))
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    (repo / "mcp-servers" / "loop-gov-mcp.py").write_text("v1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "mcp-servers" / "loop-gov-mcp.py").write_text("v2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "the reviewed change")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, base, tip


def _write_receipt(state_dir, slug, receipt):
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    p = Path(state_dir) / f".reviewed-{slug}-{receipt.get('tip_sha', 'x')}.json"
    p.write_text(json.dumps(receipt))
    return p


# ── 1. the shared rule ──────────────────────────────────────────────────────

def rule_checks(rrc, tmp):
    repo, base, tip = _mk_repo(tmp)
    blobs = rrc.range_blobs(repo, base, tip)
    check("range blobs resolve", isinstance(blobs, dict) and bool(blobs), True)
    covering = {"verdict": "CLEAN", "tip_sha": tip, "base_sha": base, "reviewed_blobs": blobs}
    state = Path(tmp) / "state"

    check("scan_covering has no rule of its own (uses authorises)",
          hasattr(rrc, "scan_covering"), True)

    _write_receipt(state, "steadfaste-fleet", covering)
    ok, path = rrc.scan_covering(state, "steadfaste-fleet", tip, base, repo=repo)
    check("a covering receipt authorises", ok, True)
    check("scan names the receipt it used", bool(path) and str(path).endswith(".json"), True)
    scoped = {**covering, "review_scope": "path-and-diff"}
    check("bulk receipt without verdict versions cannot authorise even its exact range",
          rrc.authorises(scoped, tip, base, blobs), False)
    database = Path(tmp) / "bulk-verdicts.sqlite3"
    versions = {path: f"version-{index}" for index, path in enumerate(blobs)}
    diffs = {path: f"diff-{index}" for index, path in enumerate(blobs)}
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE bulk_path_reviews (repo_key TEXT, path TEXT, blob_sha TEXT,"
                     " diff_hash TEXT, rules_rev TEXT, write_id TEXT, verdict TEXT)")
        conn.executemany("INSERT INTO bulk_path_reviews VALUES (?, ?, ?, ?, ?, ?, ?)",
                         [("test-repo", path, sha, diffs[path], "test-rules", versions[path], "CLEAN")
                          for path, sha in blobs.items()])
    scoped["bulk_verdicts"] = {"database": str(database), "repo_key": "test-repo",
                               "rules_rev": "test-rules", "diffs": diffs, "versions": versions}
    check("a versioned bulk receipt authorises its exact range", rrc.authorises(scoped, tip, base, blobs), True)
    check("bulk receipt requires resolvable path coverage", rrc.authorises(scoped, tip, base), False)
    check("bulk receipt cannot authorise an extra path even at the exact tip",
          rrc.authorises(scoped, tip, base, {**blobs, "extra.py": next(iter(blobs.values()))}), False)
    check("bulk receipt cannot authorise the same blobs against a different base",
          rrc.authorises(scoped, tip, "different-base", blobs), False)

    # Fail-closed directions.
    ok, _ = rrc.scan_covering(state, "steadfaste-fleet", tip, base, repo=repo)
    check("CONTROL: the same call is the one that passed", ok, True)
    ok2, _ = rrc.scan_covering(state, "other-repo", tip, base, repo=repo)
    check("a receipt for another repo never authorises", ok2, False)
    empty = Path(tmp) / "empty-state"
    empty.mkdir()
    ok3, _ = rrc.scan_covering(empty, "steadfaste-fleet", tip, base, repo=repo)
    check("no receipt at all refuses", ok3, False)
    ok4, _ = rrc.scan_covering(state, "steadfaste-fleet", "0" * 40, base, repo=repo)
    check("an unresolvable range refuses", ok4, False)

    # An EMPTY range (tip == base) never authorises: there is nothing to push, and
    # a receipt naming tip==base would otherwise pass the exact-match rule.
    empty_range = {"verdict": "CLEAN", "tip_sha": tip, "base_sha": tip,
                   "reviewed_blobs": blobs}
    _write_receipt(Path(tmp) / "state-empty", "steadfaste-fleet", empty_range)
    ok_e, _ = rrc.scan_covering(Path(tmp) / "state-empty", "steadfaste-fleet", tip, tip, repo=repo)
    check("a receipt for an EMPTY range never authorises", ok_e, False)

    # The range GAINS an unreviewed file → the receipt no longer covers it.
    (repo / "mcp-servers" / "extra.py").write_text("new\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "unreviewed addition")
    tip2 = _git(repo, "rev-parse", "HEAD").stdout.strip()
    ok5, _ = rrc.scan_covering(state, "steadfaste-fleet", tip2, base, repo=repo)
    check("a range that gained an uncovered file refuses", ok5, False)

    # The CLI the HOOK calls — same module, so the two can never disagree.
    out = subprocess.run([sys.executable, str(CHECK), "--scan", str(state),
                          "steadfaste-fleet", tip2, base, "--repo", str(repo)],
                         capture_output=True, text=True)
    check("--scan CLI refuses an uncovered range", (out.stdout.strip() or "0").split()[0], "0")
    out = subprocess.run([sys.executable, str(CHECK), "--scan", str(empty),
                          "steadfaste-fleet", tip2, base, "--repo", str(repo)],
                         capture_output=True, text=True)
    check("--scan CLI on an empty state dir refuses", (out.stdout.strip() or "0").split()[0], "0")
    ok6, path = rrc.scan_covering(state, "steadfaste-fleet", tip2, base, repo=repo)
    check("CONTROL: uncovered really is uncovered", ok6, False)
    blobs2 = rrc.range_blobs(repo, base, tip2)
    _write_receipt(Path(tmp) / "state2", "steadfaste-fleet",
                   {"verdict": "CLEAN", "tip_sha": tip2, "base_sha": base,
                    "reviewed_blobs": blobs2})
    out = subprocess.run([sys.executable, str(CHECK), "--scan", str(Path(tmp) / "state2"),
                          "steadfaste-fleet", tip2, base, "--repo", str(repo)],
                         capture_output=True, text=True)
    fields = (out.stdout.strip() or "0").split()
    check("--scan CLI allows a covering receipt", fields[0] if fields else "0", "1")
    check("--scan CLI names the receipt it used", len(fields) == 2, True)


# ── 2. the hook ─────────────────────────────────────────────────────────────

def hook_wiring_checks():
    src = HOOK.read_text()
    check("hook calls the shared rule, not a second copy of it",
          "--scan" in src and "review-receipt-check.py" in src, True)
    check("hook uses the receipt as a LOCK alternative",
          "review receipt authorises this push" in src.lower()
          or "receipt" in src.lower() and "LOCK_FOUND=1" in src, True)
    check("hook still blocks with no lock and no receipt",
          "Push blocked: no active governance lock" in src, True)
    check("hook still requires the always-review receipt",
          "carries no clean review receipt" in src, True)


def hook_decision_checks(tmp):
    """The shipped hook, run on a throwaway home whose steadfaste-fleet has one unpushed commit.

    The hook asks for a lock only in $HOME/steadfaste-fleet, so running it on the real checkout
    tested nothing on another host and skipped with nothing unpushed. Here it always runs, both
    ways. Past the lock gate the later gates may refuse for want of a deployed fleet: only the
    lock gate's own words count.
    """
    home = Path(tempfile.mkdtemp(prefix="home-", dir=str(tmp)))
    fixture, base, tip = _mk_repo(tmp)
    repo = home / "steadfaste-fleet"
    fixture.rename(repo)
    (repo / "ops/scripts/lib").mkdir(parents=True)
    shutil.copy2(CHECK, repo / "ops/scripts/lib" / CHECK.name)
    hooks = home / ".steadfaste-fleet" / "hooks"
    hooks.mkdir(parents=True)
    for name in ("pre-commit", "post-commit", "post-merge"):
        (hooks / name).write_text("#!/bin/sh\n")
    _git(repo, "config", "core.hooksPath", str(hooks))    # the hook checks that it is installed

    def run_hook(state):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(HOME=str(home), GOVERNANCE_STATE_DIR=str(state))
        r = subprocess.run(["bash", str(HOOK)], cwd=repo, env=env, capture_output=True, text=True,
                           input=f"refs/heads/main {tip} refs/heads/main {'0' * 40}\n", timeout=100)
        return r.returncode, r.stdout + r.stderr

    refusal = "Push blocked: no active governance lock"
    allowed = "a CLEAN review receipt covers this range"
    empty = home / "state-empty"
    empty.mkdir()
    rc, out = run_hook(empty)
    check("hook refuses when neither a lock nor a receipt exists", (rc != 0, refusal in out), (True, True))

    receipt = {"verdict": "CLEAN", "tip_sha": tip, "base_sha": base,
               "reviewed_blobs": _load(CHECK, "rrc_hook").range_blobs(repo, base, tip)}
    covering = home / "state-covering"
    _write_receipt(covering, "steadfaste-fleet", receipt)
    _, out = run_hook(covering)
    check("hook lets a covering receipt past the lock gate", (allowed in out, refusal in out), (True, False))

    findings = home / "state-findings"
    _write_receipt(findings, "steadfaste-fleet", {**receipt, "verdict": "FINDINGS"})
    rc, out = run_hook(findings)
    check("hook refuses a receipt with findings", (rc != 0, refusal in out), (True, True))


# ── 3. the enforcer ────────────────────────────────────────────────────────

def enforcer_checks(tmp):
    enf = _load(ENFORCER, "gov_enforcer_under_test")

    # The matcher must accept exactly ONE shape: a lone git push, nothing else.
    for cmd, want in [
        ("git push", True),
        ("git push origin main", True),
        ("git -C /srv/repo push origin main", True),
        ("cd /srv/repo && git push origin main", True),
        ("git push --no-verify", False),          # skips the hook: never carved out
        ("git push && rm -rf /tmp/x", False),     # a compound change, not a push
        ("echo hi && git push", False),
        ("git push | tee /tmp/log", False),
        ("git push > /tmp/log", False),
        ("git commit -m 'push the thing'", False),
        ("git status", False),
        ("git log --grep=push", False),
        ("rsync -a . remote:", False),
    ]:
        got = enf._git_push_repo_hint(cmd) is not None
        check(f"matcher {cmd!r}", got, want)

    repo, base, tip = _mk_repo(tmp)
    blobs = _load(CHECK, "rrc_enforcer").range_blobs(repo, base, tip)
    state = Path(tmp) / "enf-state"

    args = {"command": f"git -C {repo} push origin main"}
    check("no receipt → no carve-out",
          enf._push_authorised_by_receipt(args, "", state), False)

    _write_receipt(state, Path(repo).name,
                   {"verdict": "CLEAN", "tip_sha": tip, "base_sha": base,
                    "reviewed_blobs": blobs})
    check("covering receipt → carve-out",
          enf._push_authorised_by_receipt(args, "", state), True)
    # Known-bad case (2026-12-24): from a linked worktree the enforcer asked for a receipt named
    # after the worktree's folder. The close files it under the repo's name (its main checkout).
    tree = Path(tmp) / "enf-worktree"
    _git(repo, "worktree", "add", "-q", "-b", "enf-feature", str(tree))
    (tree / "c.txt").write_text("c\n")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-q", "-m", "reviewed in the worktree")
    wt_tip = _git(tree, "rev-parse", "HEAD").stdout.strip()
    wt_base = _git(tree, "rev-list", "--max-parents=0", "HEAD").stdout.strip()
    wt_state = Path(tmp) / "enf-state-worktree"
    _write_receipt(wt_state, Path(repo).name,
                   {"verdict": "CLEAN", "tip_sha": wt_tip, "base_sha": wt_base,
                    "reviewed_blobs": _load(CHECK, "rrc_wt").range_blobs(tree, wt_base, wt_tip)})
    wt_args = {"command": f"git -C {tree} push origin enf-feature"}
    check("a worktree push finds the receipt filed under the repo's name",
          enf._push_authorised_by_receipt(wt_args, "", wt_state), True)
    check("a worktree push with no receipt for its repo → no carve-out",
          enf._push_authorised_by_receipt(wt_args, "", Path(tmp) / "empty-state-dir"), False)

    check("FINDINGS verdict → no carve-out",
          enf._push_authorised_by_receipt(
              args, "", _state_with(tmp, "findings", repo,
                                    {"verdict": "FINDINGS", "tip_sha": tip,
                                     "base_sha": base, "reviewed_blobs": blobs})),
          False)
    check("--no-verify push → no carve-out",
          enf._push_authorised_by_receipt(
              {"command": f"git -C {repo} push --no-verify origin main"}, "", state),
          False)
    check("a non-push command → no carve-out",
          enf._push_authorised_by_receipt({"command": "rm -rf /tmp/x"}, "", state), False)
    check("a receipt for another repo → no carve-out",
          enf._push_authorised_by_receipt({"command": "git -C /tmp push"}, "", state), False)
    check("the carve-out is scoped to a covering receipt, never to the command alone",
          enf._push_authorised_by_receipt(
              {"command": f"git -C {repo} push origin main"}, "",
              Path(tmp) / "empty-state-dir"),
          False)


def _state_with(tmp, name, repo, receipt):
    """A throwaway state dir holding exactly one receipt for `repo`'s slug."""
    state = Path(tmp) / f"state-{name}"
    _write_receipt(state, Path(repo).name, receipt)
    return state


def test_the_shared_rule(tmp_path):
    failures.clear()
    rule_checks(_load(CHECK, "rrc_rule"), tmp_path)
    assert failures == []


def test_an_unedited_merge_of_reviewed_branches(tmp_path):
    failures.clear()
    merge_rule_checks(_load(CHECK, "rrc_merge"), tmp_path)
    assert failures == []


def test_the_hook(tmp_path):
    failures.clear()
    hook_wiring_checks()
    hook_decision_checks(tmp_path)
    assert failures == []


def test_the_enforcer(tmp_path):
    failures.clear()
    enforcer_checks(tmp_path)
    assert failures == []


def _commit(repo, name, text, msg):
    (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def merge_rule_checks(rrc, tmp):
    """Rule 3: git's own merge of two reviewed branches needs no review of its own; anything else does."""
    slug, state = "steadfaste-fleet", Path(tmp) / "merge-state"
    lines = [f"line {i}\n" for i in range(12)]
    repo, _, _ = _mk_repo(tmp)
    base = _commit(repo, "shared.py", "".join(lines), "a file both branches change")

    def branch(name, index, extra=None):
        _git(repo, "checkout", "-q", "-b", name, base)
        return _commit(repo, "shared.py", "".join([*lines[:index], f"{name}\n", *lines[index + 1:]]), name)

    def receipt(tip, verdict="CLEAN"):
        return _write_receipt(state, slug, {"verdict": verdict, "tip_sha": tip, "base_sha": base,
                                            "reviewed_blobs": rrc.range_blobs(repo, base, tip)})

    def merge(name, *refs):
        _git(repo, "checkout", "-q", "-b", name, base)
        for ref in refs:
            _git(repo, "merge", "-q", "--no-ff", "-m", f"merge {ref}", ref)
        return _git(repo, "rev-parse", "HEAD").stdout.strip()

    def allowed(tip, against=base):
        return rrc.scan_covering(state, slug, tip, against, repo=repo)[0]

    one, two = branch("one", 1), branch("two", 10)
    both = merge("both", "one", "two")
    receipt(one)
    check("merge: one parent has no receipt", allowed(both), False)
    receipt(two, "SKIPPED")
    check("merge: one parent's review was skipped", allowed(both), False)
    receipt(two)
    check("merge: a file changed on two reviewed branches", allowed(both), True)
    depth, rrc.MAX_MERGE_DEPTH = rrc.MAX_MERGE_DEPTH, 0
    check("merge: rules 1 and 2 alone refuse it", allowed(both), False)
    rrc.MAX_MERGE_DEPTH = depth

    _git(repo, "checkout", "-q", "-b", "edited", both)
    (repo / "shared.py").write_text((repo / "shared.py").read_text() + "slipped in\n")
    _git(repo, "commit", "-q", "-a", "--amend", "-m", "merge two")
    check("merge: edited by hand", allowed(_git(repo, "rev-parse", "HEAD").stdout.strip()), False)
    check("merge: a commit after it", allowed(_commit(repo, "later.py", "x\n", "after")), False)

    three = branch("three", 5)
    receipt(three)
    octopus = _git(repo, "commit-tree", f"{both}^{{tree}}", "-p", one, "-p", two, "-p", three, "-m", "x").stdout.strip()
    check("merge: three parents at once", allowed(octopus), False)
    check("merge: three branches one after another", allowed(merge("chain", "one", "two", "three")), True)

    # main moved on: its commits are on the base's side and need no receipt here.
    _git(repo, "checkout", "-q", "main")
    moved = _commit(repo, "other.py", "main\n", "main moved")
    _git(repo, "checkout", "-q", "-b", "late", moved)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge one", "one")
    late = _git(repo, "rev-parse", "HEAD").stdout.strip()
    check("merge: main moved on", allowed(late, moved), True)

    branch("clash", 1)
    clash = _commit(repo, "shared.py", (repo / "shared.py").read_text().replace("line 10\n", "clash too\n"), "more")
    receipt(clash)
    _git(repo, "checkout", "-q", "-b", "resolved", one)
    _git(repo, "merge", "-q", "--no-ff", "-X", "ours", "-m", "merge clash", "clash")
    check("merge: a conflict settled by an option", allowed(_git(repo, "rev-parse", "HEAD").stdout.strip()), False)
    check("merge: without the repo nothing is assumed", rrc.scan_covering(state, slug, both, base)[0], False)


def main():
    check("shared checker exists", CHECK.is_file(), True)
    check("enforcer exists", ENFORCER.is_file(), True)
    check("this file has exactly ONE main()",
          Path(__file__).read_text().count("\ndef main():") == 1, True)

    tmp = Path(tempfile.mkdtemp(prefix="push-receipt-"))
    try:
        rule_checks(_load(CHECK, "rrc_rule"), tmp)
        merge_rule_checks(_load(CHECK, "rrc_merge"), tmp)
        hook_wiring_checks()
        hook_decision_checks(tmp)
        enforcer_checks(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if failures:
        print(f"RESULT: FAIL ({len(failures)}): {failures}")
        return 1
    print("RESULT: ALL PASS — a CLEAN receipt authorises a lock-free push at all three "
          "layers, and every uncovered/compound/--no-verify shape still refuses")
    return 0


if __name__ == "__main__":
    sys.exit(main())
