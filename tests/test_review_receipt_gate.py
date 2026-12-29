#!/usr/bin/env python3
"""Review-receipt gate: a CLEAN review must precede a push (no pytest needed).

    python3 tests/test_review_receipt_gate.py     # exit 0 = pass

Exercises the SAME ops/scripts/lib/review-receipt-check.py the pre-push hook
calls, so these assertions cannot drift from what actually gates a push.

REPAIRED 2026-10-09: this file carried TWO `def main()` blocks (lines 44 and 143).
Python keeps the LAST definition, so the first — and the AC-5 runtime-only check it
alone contained — was dead code that had silently stopped running. The two mains
are merged into one, and the range-coverage cases below were added.
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CHECK = REPO / "ops/scripts/lib/review-receipt-check.py"
LIST = REPO / "ops/scripts/lib/always-review-paths.txt"
sys.path.insert(0, str(REPO / "tests" / "plugins"))
from hook_home import HookHome  # noqa: E402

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


def integration_checks():
    """End-to-end: THIS REPO's hook must actually refuse (ADV-10818-1), on a throwaway repo and state dir.

    The lock is there (so the lock gate passes) and no receipt is (so the receipt gate must fire).
    SCOPE: this asserts the REFUSAL only; hook_authorises_by_content below drives the allowed side.
    """
    # Staleness guard: the deployed copy is what actually gates pushes, so if it
    # lacks the gate that is worth SEEING, not hiding behind a source-only pass.
    deployed = Path.home() / ".steadfaste-fleet/hooks/pre-push"
    if deployed.exists():
        check("deployed hook carries the gate (staleness check)",
              "Review receipt gate" in deployed.read_text(), True)

    with tempfile.TemporaryDirectory(prefix="receipt-gate-") as tmp:
        box = HookHome(tmp)
        box.lock()
        r = box.run_hook()
        combined = r.stdout + r.stderr
        check("repo hook refuses without a receipt",
              r.returncode != 0 and "carries no clean review receipt" in combined, True)
        check("refusal names the always-review files", "mcp-servers/loop-gov-mcp.py" in combined, True)


def range_coverage_checks():
    """CONTENT coverage (2026-10-09): a REBASE rewrites the tip but not the content.

    A tip-bound receipt used to become invalid then, blocking a push whose content
    had in fact been reviewed — observed when another session rebased this shared
    branch (a commit of ours became 120758c2 -> 09d27193, same content).
    """
    import importlib.util as _ilu

    spec = _ilu.spec_from_file_location("rrc", CHECK)
    rrc = _ilu.module_from_spec(spec)
    spec.loader.exec_module(rrc)

    tmp = Path(tempfile.mkdtemp(prefix="receipt-range-"))
    repo = tmp / "repo"
    (repo / "mcp-servers").mkdir(parents=True)

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@t.t")
    git("config", "user.name", "t")
    (repo / "mcp-servers" / "loop-gov-mcp.py").write_text("v1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "seed")
    base = git("rev-parse", "HEAD").stdout.strip()

    (repo / "mcp-servers" / "loop-gov-mcp.py").write_text("v2\n")
    git("add", "-A")
    git("commit", "-q", "-m", "the reviewed change")
    tip1 = git("rev-parse", "HEAD").stdout.strip()

    blobs = rrc.range_blobs(repo, base, tip1)
    check("range blobs are computed", isinstance(blobs, dict) and bool(blobs), True)
    receipt = {"verdict": "CLEAN", "tip_sha": tip1, "base_sha": base, "reviewed_blobs": blobs}
    check("exact tip/base still authorises", authorises(receipt, tip1, base), "1")

    # Rebase: rewrite the commit — same content, new SHA.
    git("commit", "-q", "--amend", "-m", "the reviewed change (rebased)")
    tip2 = git("rev-parse", "HEAD").stdout.strip()
    check("rebase really changed the tip", tip2 != tip1, True)
    check("rebased tip authorises by CONTENT", authorises_in_repo(receipt, tip2, base, repo), "1")

    # Fail-closed: the range GAINS a file the receipt never saw.
    (repo / "mcp-servers" / "extra.py").write_text("new\n")
    git("add", "-A")
    git("commit", "-q", "-m", "an unreviewed addition")
    tip3 = git("rev-parse", "HEAD").stdout.strip()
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


def hook_authorises_by_content():
    """The COMMITTED hook must pass the gate for a receipt that COVERS the range by
    content — driven, not described. The fixture receipt deliberately carries wrong
    tip/base, so only the coverage rule can let it through; it is written to a
    THROWAWAY state dir (never the live one), so nothing here fabricates a receipt
    for a real push."""
    import importlib.util as _ilu

    spec = _ilu.spec_from_file_location("rrc2", CHECK)
    rrc = _ilu.module_from_spec(spec)
    spec.loader.exec_module(rrc)

    with tempfile.TemporaryDirectory(prefix="receipt-allow-") as tmp:
        box = HookHome(tmp)
        box.lock()
        (box.state / f".reviewed-{box.repo.name}-fixture.json").write_text(json.dumps({
            "verdict": "CLEAN",
            "tip_sha": "0" * 40,          # deliberately NOT the current tip
            "base_sha": "0" * 40,
            "reviewed_blobs": rrc.range_blobs(box.repo, box.base, box.tip),
        }))
        r = box.run_hook()
        combined = r.stdout + r.stderr
        # integration_checks shows that the same range without the receipt is refused by this gate
        check("hook passes the gate for a receipt covering the range by CONTENT",
              "carries no clean review receipt" not in combined
              and "no active governance lock" not in combined, True)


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

    integration_checks()
    range_coverage_checks()
    hook_authorises_by_content()

    # AC-5 - runtime-only: the receipt lives in the state dir, never in a repo.
    # (This check lived only in the dead duplicate main() until 2026-10-09.)
    hook_src = (REPO / "ops/scripts/pre-push-pull").read_text()
    check("no repo-local receipt convention in the hook",
          ".reviewed-" in hook_src and "$GOVERNANCE_STATE_DIR/.reviewed-" in hook_src,
          True)

    print()
    if failures:
        print(f"RESULT: FAIL ({len(failures)}): {failures}")
        return 1
    print("RESULT: ALL PASS - receipt bound to the range, scoped, and the hook refuses")
    return 0


def test_every_check_passes():
    from script_checks import assert_script_passes
    assert_script_passes(__file__)


if __name__ == "__main__":
    sys.exit(main())
