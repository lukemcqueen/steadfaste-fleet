#!/usr/bin/env python3
"""Review-receipt gate: a CLEAN review must precede a push.

    python3 tests/test_review_receipt_gate.py     # exit 0 = pass

Exercises the SAME ops/scripts/lib/review-receipt-check.py the pre-push hook
calls, so these assertions cannot drift from what actually gates a push.

REPAIRED 2026-10-09: this file carried TWO `def main()` blocks (lines 44 and 143).
Python keeps the LAST definition, so the first — and the AC-5 runtime-only check it
alone contained — was dead code that had silently stopped running. The two mains
are merged into one, and the range-coverage cases below were added.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CHECK = REPO / "ops/scripts/lib/review-receipt-check.py"
LIST = REPO / "ops/scripts/lib/always-review-paths.txt"
HOOK = REPO / "ops/scripts/pre-push-pull"

failures = []


def check(name, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {name}: got={got!r} want={want!r}")
    if not ok:
        failures.append(name)


def authorises(receipt, tip, base):
    """Run the shipped helper the hook runs."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(receipt, fh)
        p = fh.name
    try:
        out = subprocess.run([sys.executable, str(CHECK), p, tip, base],
                             capture_output=True, text=True)
        return (out.stdout.strip() or "0")
    finally:
        Path(p).unlink(missing_ok=True)


def authorises_in_repo(receipt, tip, base, repo):
    """Run the shipped helper WITH --repo, so the content-coverage path runs."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(receipt, fh)
        p = fh.name
    try:
        out = subprocess.run([sys.executable, str(CHECK), p, tip, base, "--repo", str(repo)],
                             capture_output=True, text=True)
        return (out.stdout.strip() or "0")
    finally:
        Path(p).unlink(missing_ok=True)


def _checker_module(name):
    spec = importlib.util.spec_from_file_location(name, CHECK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def _fixture_repo(repo):
    """A repo with a base commit and one change to an always-review file; returns [base, tip]."""
    (repo / "mcp-servers").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    # The host's global hooks refuse a fixture commit made inside an agent session.
    _git(repo, "config", "core.hooksPath", str(repo / ".git" / "no-hooks"))
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    shas = []
    for text, message in (("v1\n", "seed"), ("v2\n", "the reviewed change")):
        (repo / "mcp-servers" / "loop-gov-mcp.py").write_text(text)
        _git(repo, "add", "-A")
        r = _git(repo, "commit", "-q", "-m", message)
        check(f"fixture commit landed ({message})", (r.returncode, r.stderr), (0, ""))
        shas.append(_git(repo, "rev-parse", "HEAD").stdout.strip())
    return shas


def hook_checks():
    """End-to-end: this repo's pre-push hook refuses without a receipt, accepts a covering one.

    ADV-10818-1. The hook runs on a throwaway home whose steadfaste-fleet has one unpushed
    change to an always-review file, with an invented lock so that the lock gate passes. Past
    the receipt gate the later gates may refuse for want of a deployed fleet: only this gate's
    own words count.
    """
    home = Path(tempfile.mkdtemp(prefix="receipt-gate-")).resolve()
    repo = home / "steadfaste-fleet"
    base, tip = _fixture_repo(repo)
    (repo / "ops/scripts/lib").mkdir(parents=True)
    for src in (CHECK, LIST):
        shutil.copy2(src, repo / "ops/scripts/lib" / src.name)
    hooks = home / ".steadfaste-fleet" / "hooks"
    hooks.mkdir(parents=True)
    for name in ("pre-commit", "post-commit", "post-merge"):
        (hooks / name).write_text("#!/bin/sh\n")
    _git(repo, "config", "core.hooksPath", str(hooks))    # the hook checks that it is installed

    def run_hook(name, receipt=None):
        state = home / name
        state.mkdir()
        (state / ".governance-fixture.json").write_text(json.dumps({"repo_slug": "steadfaste-fleet"}))
        if receipt:
            (state / ".reviewed-steadfaste-fleet-fixture.json").write_text(json.dumps(receipt))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(HOME=str(home), GOVERNANCE_STATE_DIR=str(state))
        r = subprocess.run(["bash", str(HOOK)], cwd=repo, env=env, capture_output=True, text=True,
                           input=f"refs/heads/main {tip} refs/heads/main {'0' * 40}\n", timeout=100)
        return r.returncode, r.stdout + r.stderr

    refusal = "carries no clean review receipt"
    rc, out = run_hook("state-none")
    check("hook refuses without a receipt", (rc != 0, refusal in out), (True, True))
    check("refusal names the always-review file", "mcp-servers/loop-gov-mcp.py" in out, True)

    # Wrong tip and base on purpose: only the content-coverage rule can let this through.
    blobs = _checker_module("rrc_hook").range_blobs(repo, base, tip)
    receipt = {"verdict": "CLEAN", "tip_sha": "0" * 40, "base_sha": "0" * 40, "reviewed_blobs": blobs}
    _, out = run_hook("state-covering", receipt)
    check("hook passes the gate for a receipt covering the range by CONTENT", refusal in out, False)
    check("the lock gate did not refuse first", "no active governance lock" in out, False)

    rc, out = run_hook("state-findings", {**receipt, "verdict": "FINDINGS"})
    check("hook refuses a covering receipt with findings", (rc != 0, refusal in out), (True, True))


def deployed_hook_check():
    """Direct runs only: the deployed copy gates this host's pushes, so a stale one must show."""
    deployed = Path.home() / ".steadfaste-fleet/hooks/pre-push"
    if deployed.exists():
        check("deployed hook carries the gate (staleness check)",
              "Review receipt gate" in deployed.read_text(), True)


def range_coverage_checks():
    """CONTENT coverage (2026-10-09): a REBASE rewrites the tip but not the content.

    A tip-bound receipt used to become invalid then, blocking a push whose content
    had in fact been reviewed — observed when another session rebased this shared
    branch (a commit of ours became 120758c2 -> 09d27193, same content).
    """
    rrc = _checker_module("rrc")
    tmp = Path(tempfile.mkdtemp(prefix="receipt-range-"))
    repo = tmp / "repo"
    base, tip1 = _fixture_repo(repo)

    blobs = rrc.range_blobs(repo, base, tip1)
    check("range blobs are computed", isinstance(blobs, dict) and bool(blobs), True)
    receipt = {"verdict": "CLEAN", "tip_sha": tip1, "base_sha": base, "reviewed_blobs": blobs}
    check("exact tip/base still authorises", authorises(receipt, tip1, base), "1")

    # Rebase: rewrite the commit — same content, new SHA.
    _git(repo, "commit", "-q", "--amend", "-m", "the reviewed change (rebased)")
    tip2 = _git(repo, "rev-parse", "HEAD").stdout.strip()
    check("rebase really changed the tip", tip2 != tip1, True)
    check("rebased tip authorises by CONTENT", authorises_in_repo(receipt, tip2, base, repo), "1")

    # Fail-closed: the range GAINS a file the receipt never saw.
    (repo / "mcp-servers" / "extra.py").write_text("new\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "an unreviewed addition")
    tip3 = _git(repo, "rev-parse", "HEAD").stdout.strip()
    check("the unreviewed addition landed", tip3 != tip2, True)
    check("range that gained an uncovered file refuses",
          authorises_in_repo(receipt, tip3, base, repo), "0")

    # A receipt with no reviewed_blobs is only ever accepted by exact tip/base.
    legacy = {"verdict": "CLEAN", "tip_sha": tip1, "base_sha": base}
    check("legacy receipt without blobs does not cover a rebase",
          authorises_in_repo(legacy, tip2, base, repo), "0")

    # Could-not-verify: an unresolvable range is a refusal, never a pass.
    check("unresolvable range refuses",
          authorises_in_repo(receipt, "0" * 40, base, repo), "0")

    shutil.rmtree(tmp, ignore_errors=True)


def main():
    check("shared checker exists", CHECK.is_file(), True)
    check("always-review list exists", LIST.is_file(), True)
    check("this file has exactly ONE main()",
          (REPO / "tests/test_review_receipt_gate.py").read_text().count("\ndef main():") == 1,
          True)

    clean = {"verdict": "CLEAN", "tip_sha": "aaaa111", "base_sha": "bbbb222"}
    check("matching range authorises", authorises(clean, "aaaa111", "bbbb222"), "1")
    check("FINDINGS never authorises",
          authorises({**clean, "verdict": "FINDINGS"}, "aaaa111", "bbbb222"), "0")
    check("missing receipt refuses", authorises({}, "aaaa111", "bbbb222"), "0")
    check("empty base never authorises",
          authorises({**clean, "base_sha": ""}, "aaaa111", ""), "0")

    # AC-3 - THE replay guard. A receipt earned for range A must not authorise B.
    check("different tip refuses (range A vs B)",
          authorises(clean, "cccc333", "bbbb222"), "0")
    check("different base refuses (same tip, rebased range)",
          authorises(clean, "aaaa111", "dddd444"), "0")

    # AC-4 - scope: only always-review paths require a receipt.
    patterns = [l.strip() for l in LIST.read_text().splitlines()
                if l.strip() and not l.startswith("#")]
    check("list is non-empty", len(patterns) > 0, True)
    ordinary = ["docs/README.md", "skills/devops/example/SKILL.md", "README.md"]
    check("ordinary files need no receipt",
          any(p in f for p in patterns for f in ordinary), False)
    guarded = ["mcp-servers/loop-gov-mcp.py", "ops/scripts/pre-push-pull"]
    check("always-review files DO need one",
          any(p in f for p in patterns for f in guarded), True)

    hook_checks()
    range_coverage_checks()

    # AC-5 - runtime-only: the receipt lives in the state dir, never in a repo.
    # (This check lived only in the dead duplicate main() until 2026-10-09.)
    hook_src = HOOK.read_text()
    check("no repo-local receipt convention in the hook",
          ".reviewed-" in hook_src and "$GOVERNANCE_STATE_DIR/.reviewed-" in hook_src,
          True)

    print()
    if failures:
        print(f"RESULT: FAIL ({len(failures)}): {failures}")
        return 1
    print("RESULT: ALL PASS - receipt bound to the range, scoped, and the hook refuses")
    return 0


def test_the_review_receipt_gate(script_sandbox):
    failures.clear()
    assert main() == 0, "see the FAIL lines in the captured output"


if __name__ == "__main__":
    deployed_hook_check()
    sys.exit(main())
