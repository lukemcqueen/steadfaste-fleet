#!/usr/bin/env python3
"""The pi write gate must be EXECUTED, not grepped.

Companion to `ops/install/harnesses/pi/verify-governance-extension.mjs`. That
script drives the real extension; this file makes the driving re-runnable by
anyone, and — the part that matters — asserts the driver DISCRIMINATES: pointed
at a broken gate it must FAIL.

Why a separate test rather than trusting the verifier's own green run: a guard
that has never failed on the broken artifact is a happy path, not a guard. The
second test writes the broken gate (the pre-fix shape: a `tool_call` handler
that never blocks) and requires a non-zero exit whose reason is a failed
ASSERTION — not a load error, which would "fail" for the wrong reason and prove
nothing.

Run:  python3 tests/test_pi_governance_gate.py
   or: pytest tests/test_pi_governance_gate.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
VERIFIER = REPO / "ops" / "install" / "harnesses" / "pi" / "verify-governance-extension.mjs"
EXTENSION = REPO / "ops" / "install" / "harnesses" / "pi" / "extensions" / "fleet-governance.ts"
PARITY = REPO / "ops" / "install" / "harnesses" / "pi" / "verify-classify-parity.mjs"

# The IMMUTABLE baseline for the before/after comparison in
# test_the_new_readonly_git_cases_were_real_defects: the tip this change was
# built on. Derived from `origin/main` it would stop being a "before" the moment
# the change is pushed (the probe would then compare the fix with itself and
# print success), so it is a pinned literal. PI_GOV_PRE_FIX_REV re-pins it.
PRE_FIX_REV = os.environ.get("PI_GOV_PRE_FIX_REV", "59a56a84")

# The baseline for the PARITY corpus: the adapter as it stood immediately before
# CR4 (the tip this change was built on). Pinned for the same reason — a moving
# ref would compare the change with itself once pushed.
PRE_CR4A_REV = os.environ.get("PI_GOV_PRE_CR4A_REV", "dacaf36c")

# The pre-fix shape: it loads, it registers a `tool_call` handler — it just
# never blocks. A grep-based guard passes this; the verifier must not.
BROKEN = """\
export default function (pi: any) {
  pi.on("tool_call", async () => {
    return; // every write sails through — no governance consulted
  });
}
"""


def _run(node: str, env_extra: dict) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(env_extra)
    return subprocess.run(
        [node, str(VERIFIER)],
        capture_output=True, text=True, env=env, timeout=300,
    )


def _node() -> str | None:
    return shutil.which("node")


def test_the_gate_is_executed_and_correct(tmp_path):
    """The real extension, driven: writes gated, reads lock-free, fail closed."""
    node = _node()
    if node is None:
        print("SKIP: node is not installed — cannot drive a TypeScript extension")
        return
    proc = _run(node, {})
    out = proc.stdout + proc.stderr
    # A host whose pi is a binary/mise install has no jiti loader: the verifier
    # reports EXTENSION SKIPPED and exits 0. That is an environment SKIP, not a
    # pass on the gate — say so rather than counting it as coverage.
    if "EXTENSION SKIPPED" in out:
        print("SKIP: this host's pi ships no jiti loader (binary/mise install)")
        return
    assert proc.returncode == 0, f"verifier failed:\n{out}"
    assert "GOVERNANCE GATE OK" in out, out
    # The ADV-1 class: write commands with no shell metacharacter. A gate that
    # classified by syntax let every one of these through. Match on the command
    # NAME so the check does not break when the verifier's fixture paths change.
    for cmd in ("cp ", "mv ", "rm ", "tee ", "dd ", "mkdir ", "touch "):
        assert f"blocked: `{cmd}" in out, f"the verifier does not cover `{cmd}...`:\n{out}"
    # And read-only must NOT be gated, or the gate is friction without security.
    assert "read-only bash stays lock-free" in out, out
    # The read-only GIT forms the gate must not gate (2026-11-30, titus):
    # a network read, an explicit-checkout read, a pager-free read, and the
    # reflog LISTING forms. Each is pinned by NAME so a regression is loud.
    for cmd in ("git ls-remote origin main", "git ls-remote --exit-code origin main",
                "git -C /tmp/fake-repo status", "git --no-pager log --oneline -5",
                "git reflog show"):
        assert f"read-only bash stays lock-free: `{cmd}`" in out, (
            f"the verifier does not pin `{cmd}` as lock-free:\n{out}")
    # …and their mutating siblings stay gated, or the exception is a hole.
    for cmd in ("git fetch origin main", "git reflog delete HEAD@{1}",
                "git reflog expire --expire=now --all", "git -C /tmp/fake-repo commit -m x"):
        assert f"blocked: `{cmd}`" in out, (
            f"the verifier does not pin `{cmd}` as write-classified:\n{out}")
    # The two MEDIUM gaps an independent reviewer filed, now pinned as claims:
    # a POSITIVE CONTROL that the governance CLI really is consulted (or the
    # "bootstrap does not call check_repo_lock" absence-claim above is vacuously
    # true), the refusal TELLING the reader how to lock another repo, and the
    # bootstrap's shape-scoping being an explicit decision rather than an
    # accident. Each line is printed by the verifier only when its own check
    # holds, so asserting it here keeps the assertion from being dropped.
    for claim in ("positive control: a governed write DOES invoke the governance CLI (the counter moves)",
                  "an absolute repo_path the gate cannot see is still bootstrapped (existence is the CLI's check, not the gate's)",
                  "the refusal explains how to open a lock for cross-repository work"):
        assert f"✅ {claim}" in out, f"the verifier no longer asserts: {claim}\n{out}"
    # The block must name the live lock that does NOT cover this repo — the
    # check exists in the verifier and must keep running.
    assert "the refusal names the locks that do NOT cover this repo" in out, out


def test_the_verifier_discriminates_on_the_named_lock_section(tmp_path):
    """A gate that blocks but names nothing must FAIL the verifier.

    The discrimination seam is the REAL extension with exactly the rendering
    line removed — the mutation the report is about (a refusal that says "no
    lock covers this repo" while a live lock sits beside it, unnamed).
    """
    node = _node()
    if node is None:
        print("SKIP: node is not installed")
        return
    source = EXTENSION.read_text()
    spread = "    ...foreignLockSection(detail),\n"
    assert spread in source, (
        "the mutation target is gone — update this test rather than letting it "
        "mutate nothing and pass"
    )
    mutant = tmp_path / "no-named-locks.ts"
    mutant.write_text(source.replace(spread, ""))
    proc = _run(node, {"PI_GOV_EXT": str(mutant)})
    out = proc.stdout + proc.stderr
    if "EXTENSION SKIPPED" in out:
        print("SKIP: this host's pi ships no jiti loader")
        return
    assert proc.returncode != 0, (
        "the verifier PASSED a gate whose refusal names no lock — the named-lock "
        f"check is a happy path:\n{out}"
    )
    assert "failed to LOAD" not in out, f"the mutant did not even load:\n{out}"
    assert "the refusal names the locks that do NOT cover this repo" in out, out


def test_the_verifier_discriminates(tmp_path):
    """Pointed at a broken gate, the verifier MUST fail — on an assertion."""
    node = _node()
    if node is None:
        print("SKIP: node is not installed")
        return
    broken = tmp_path / "broken-gate.ts"
    broken.write_text(BROKEN)
    proc = _run(node, {"PI_GOV_EXT": str(broken)})
    out = proc.stdout + proc.stderr
    if "EXTENSION SKIPPED" in out:
        print("SKIP: this host's pi ships no jiti loader")
        return
    assert proc.returncode != 0, (
        "the verifier PASSED a gate that blocks nothing — it is a happy path, "
        f"not a guard:\n{out}"
    )
    # Fail for the RIGHT reason: the broken gate must LOAD (so the assertions
    # run) and then fail them. A load error would also be non-zero and would
    # prove nothing about the assertions.
    assert "failed to LOAD" not in out, f"the broken gate did not even load:\n{out}"
    assert "GOVERNANCE GATE BROKEN" in out, out
    assert "NO lock => write BLOCKED" in out, out


def test_the_new_readonly_git_cases_were_real_defects(tmp_path):
    """The corpus must be able to FAIL on the code this change replaced.

    A corpus that only ever ran against the fixed classifier proves nothing:
    every case could have passed before the change too, and the "fix" would be
    decoration. So drive the verifier at the PRE-FIX extension, materialised
    from the pinned revision, and require the exact new read-only cases to fail
    there — while their mutating siblings (`fetch`, `reflog delete/expire`) kept
    passing, i.e. they were never the defect.
    """
    node = _node()
    if node is None:
        print("SKIP: node is not installed — cannot drive a TypeScript extension")
        return
    materialised = tmp_path / "pre-fix-fleet-governance.ts"
    proc = subprocess.run(
        ["git", "-C", str(REPO), "show", f"{PRE_FIX_REV}:{EXTENSION.relative_to(REPO)}"],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        print(f"COULD NOT VERIFY: {PRE_FIX_REV} is not in this repository "
              f"({proc.stderr.strip()[:200]}) — the baseline cannot be reproduced here")
        assert False, "the pre-fix revision is unavailable; the baseline is unproven"
    materialised.write_text(proc.stdout)
    run = _run(node, {"PI_GOV_EXT": str(materialised)})
    out = run.stdout + run.stderr
    if "EXTENSION SKIPPED" in out:
        print("SKIP: this host's pi ships no jiti loader (binary/mise install)")
        return
    assert run.returncode != 0, (
        "the verifier PASSED against the PRE-FIX extension — the new read-only "
        f"cases (and the reflog hole) do not discriminate:\n{out}"
    )
    assert "failed to LOAD" not in out, f"the baseline did not even load:\n{out}"
    for cmd in ("git ls-remote origin main", "git ls-remote --exit-code origin main",
                "git -C /tmp/fake-repo status", "git -C /tmp/fake-repo ls-remote origin main",
                "git --no-pager log --oneline -5"):
        assert f"❌ read-only bash stays lock-free: `{cmd}`" in out, (
            f"`{cmd}` was ALREADY allowed before the change — it is not a "
            f"regression this corpus can catch:\n{out}")
    # The reflog hole: pre-fix the gate ALLOWED these, which is the defect the
    # same change closes (a reflog rewrite can orphan commits).
    for cmd in ("git reflog delete HEAD@{1}", "git reflog expire --expire=now --all"):
        assert f"❌ NO lock => bash WRITE-CLASSIFIED blocked: `{cmd}`" in out, (
            f"pre-fix did not allow `{cmd}` — the hole claim is wrong:\n{out}")
    # …and the cases that were never broken stayed correct in both trees.
    for cmd in ("git fetch origin main", "git -C /tmp/fake-repo commit -m x"):
        assert f"✅ NO lock => bash WRITE-CLASSIFIED blocked: `{cmd}`" in out, out


def test_the_adapter_follows_the_contract_and_the_baseline_did_not(tmp_path):
    """The DRIFT GUARD, executed in both directions (plan slice CR4b).

    Run 1: every corpus case must agree with the REAL contract — the adapter
    follows the shared implementation, including the sanctioned lanes.
    Run 2: the SAME corpus at the pinned PRE-CR4a adapter must FAIL, or the corpus
    is not discriminating and the delegation is decoration.
    """
    node = _node()
    if node is None:
        print("SKIP: node is not installed")
        return
    run = subprocess.run([node, str(PARITY)], capture_output=True, text=True, timeout=900)
    out = run.stdout + run.stderr
    if "COULD NOT VERIFY" in out:
        print(f"SKIP: {out.strip().splitlines()[0] if out.strip() else 'not verifiable here'}")
        return
    assert run.returncode == 0, f"the adapter diverges from the shared contract:\n{out}"
    # A COUNT, not just a pass: the corpus must have spoken for every case.
    assert "CLASSIFY PARITY OK" in out, out
    tally = out.split("CLASSIFY PARITY OK — ")[1].split(" ")[0]   # "62/62"
    done, total = tally.split("/")
    assert done == total and int(total) >= 60, f"the corpus did not run whole: {tally}"

    materialised = tmp_path / "pre-cr4a-fleet-governance.ts"
    proc = subprocess.run(
        ["git", "-C", str(REPO), "show", f"{PRE_CR4A_REV}:{EXTENSION.relative_to(REPO)}"],
        capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        print(f"COULD NOT VERIFY: {PRE_CR4A_REV} is not in this repository")
        assert False, "the pre-CR4a revision is unavailable; the baseline is unproven"
    materialised.write_text(proc.stdout)
    base = subprocess.run(
        [node, str(PARITY)], capture_output=True, text=True, timeout=900,
        env={**os.environ, "PI_GOV_EXT": str(materialised)},
    )
    bout = base.stdout + base.stderr
    assert base.returncode != 0, (
        "the PRE-CR4a adapter PASSED the parity corpus — the corpus cannot fail, "
        f"so the delegation is unproven:\n{bout}"
    )
    assert "CLASSIFY PARITY BROKEN" in bout, bout
    # The exact divergence CR4a closes: the contract's sanctioned lanes, which the
    # adapter used to refuse. Named, so a corpus silently losing these cases fails.
    for diverged in ("rm -rf /tmp/x", "rm -f /tmp/x /tmp/y && echo cleaned"):
        assert f"❌ [sanctioned] `{diverged}`" in bout, (
            f"the baseline run did not diverge on `{diverged}`:\n{bout}")


if __name__ == "__main__":
    import tempfile

    failures = 0
    for fn in (
        test_the_gate_is_executed_and_correct,
        test_the_verifier_discriminates,
        test_the_verifier_discriminates_on_the_named_lock_section,
        test_the_new_readonly_git_cases_were_real_defects,
        test_the_adapter_follows_the_contract_and_the_baseline_did_not,
    ):
        with tempfile.TemporaryDirectory() as td:
            try:
                fn(Path(td))
                print(f"✅ {fn.__name__}")
            except AssertionError as exc:
                failures += 1
                print(f"❌ {fn.__name__}: {exc}")
    sys.exit(1 if failures else 0)
