#!/usr/bin/env python3
"""The pi write gate must be EXECUTED, not grepped.

Runs `ops/install/harnesses/pi/verify-governance-extension.mjs`, which drives the real extension
over the repo's `ops/scripts/lib/write-gate.py`, and then asserts that the driver DISCRIMINATES:
pointed at a broken extension or a broken gate it must FAIL, on a failed assertion and not on a
load error. The gate's own decisions are tested in tests/test_write_gate_core.py.

Run:  python3 tests/test_pi_governance_gate.py
   or: pytest tests/test_pi_governance_gate.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
VERIFIER = REPO / "ops" / "install" / "harnesses" / "pi" / "verify-governance-extension.mjs"
EXTENSION = REPO / "ops" / "install" / "harnesses" / "pi" / "extensions" / "fleet-governance.ts"
CORE = REPO / "ops" / "scripts" / "lib" / "write-gate.py"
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


# The extension gives a gate 30 s to answer, and the verifier's hang check waits that limit out in
# every run. Only test_the_gate_is_executed_and_correct needs the shipped limit; the runs below, which
# show that the verifier FAILS on a faulty copy, give the copy a shorter one and tell the verifier.
SHIPPED_LIMIT = "const GATE_TIMEOUT_MS = 30_000;"
FAST_LIMIT_MS = 8_000


def _fast_limit(source: str) -> str:
    """The extension source with only its gate time limit shortened to FAST_LIMIT_MS."""
    assert source.count(SHIPPED_LIMIT) == 1, (
        f"the extension's time limit moved, update this test: {SHIPPED_LIMIT}")
    return source.replace(SHIPPED_LIMIT, f"const GATE_TIMEOUT_MS = {FAST_LIMIT_MS};")


FAST = {"PI_GOV_LIMIT_MS": str(FAST_LIMIT_MS)}


def _run(node: str, env_extra: dict) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("PI_GOV_LIMIT_MS", None)   # only a test that shortened its copy may name another limit
    env.pop("PI_GOV_STOP_AT", None)    # only a test that asserts ONE failed check may stop at it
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
    # What only the adapter can get wrong: a gate with no verdict, and a lone reviewed push.
    for claim in ("the gate exits 2 => write BLOCKED, with the cause and the operator's remedy",
                  "the gate prints garbage => write BLOCKED, with the cause and the operator's remedy",
                  "the gate hangs => write BLOCKED at the extension's own limit",
                  "NO lock, no review receipt => a lone git push is BLOCKED",
                  "NO lock, a CLEAN receipt covers the range => a lone git push is ALLOWED"):
        assert f"✅ {claim}" in out, f"the verifier no longer asserts: {claim}\n{out}"


# One fault each in the REAL extension -> the check that must catch it.
ADAPTER_FAULTS = {
    "a non-zero exit is ignored": (
        "if (code !== 0) {", "if (false) {",
        "the gate exits 2 => write BLOCKED"),
    "no verdict lets the call through": (
        "    return { block: true, reason: refusal };\n  });", "    return;\n  });",
        "the gate prints garbage => write BLOCKED"),
    "an unknown decision is accepted": (
        'if (verdict?.decision !== "allow" && verdict?.decision !== "deny") {', "if (false) {",
        "the gate returns an unknown decision => write BLOCKED"),
    "the gate's message is dropped": (
        'String(verdict.message || verdict.reason || "write refused")', '"write refused"',
        "the block is the gate's message"),
    "a recovery literal overrides a decided refusal": (
        'if (verdict.reason !== "classify-unavailable") return', "if (false) return",
        "a refusal the gate DID decide is final"),
    "only the direct child is killed": (
        "process.kill(-child.pid!, ", "process.kill(child.pid!, ",
        "the hung gate's own children are killed with it"),
    "the begin_change recovery literal accepts a shell expansion": (
        "(?:--repo\\s+[^\\s;&|<>$`()]+\\s+)?", "(?:--repo\\s+[^\\s;&|<>]+\\s+)?",
        "the gate exits 2 => nothing near those literals runs"),
    "a leading @ hides the real path": (
        'given.replace(/^@/, "")', "given",
        "a path with a leading @ is also checked without it"),
    "edit is not gated": (
        ' && toolName !== "edit"', "",
        "NO lock => edit BLOCKED"),
}


@pytest.mark.parametrize("fault", ADAPTER_FAULTS)
def test_the_verifier_catches_a_faulty_adapter(tmp_path, fault):
    node = _node()
    if node is None:
        pytest.skip("node is not installed")
    old, new, check = ADAPTER_FAULTS[fault]
    source = EXTENSION.read_text()
    assert source.count(old) == 1, f"the mutation target is gone, update this test: {old}"
    mutant = tmp_path / "mutant.ts"
    mutant.write_text(_fast_limit(source.replace(old, new)))
    # The run ends when `check` fails; if it passes, the run goes on and this test fails as before.
    proc = _run(node, {"PI_GOV_EXT": str(mutant), "PI_GOV_STOP_AT": check, **FAST})
    out = proc.stdout + proc.stderr
    if "EXTENSION SKIPPED" in out:
        pytest.skip("this host's pi ships no jiti loader")
    assert "failed to LOAD" not in out, out
    assert proc.returncode != 0 and f"❌ {check}" in out, out


def test_the_verifier_discriminates_on_the_named_lock_section(tmp_path):
    """A gate that blocks but names nothing must FAIL the verifier.

    The mutant is the REAL gate with exactly the rendering line removed: a
    refusal that says "no lock covers this repo" while a live lock sits beside
    it, unnamed.
    """
    node = _node()
    if node is None:
        print("SKIP: node is not installed")
        return
    source = CORE.read_text()
    spread = "        *_other_locks(detail),\n"
    assert spread in source, (
        "the mutation target is gone — update this test rather than letting it "
        "mutate nothing and pass"
    )
    mutant = tmp_path / "no-named-locks.py"
    mutant.write_text(source.replace(spread, ""))
    # The extension is the real one with only its time limit shortened; the fault is in the gate.
    adapter = tmp_path / "fleet-governance-fast.ts"
    adapter.write_text(_fast_limit(EXTENSION.read_text()))
    named = "the refusal names the locks that do NOT cover this repo"
    proc = _run(node, {"PI_GOV_CORE": str(mutant), "PI_GOV_EXT": str(adapter),
                       "PI_GOV_STOP_AT": named, **FAST})
    out = proc.stdout + proc.stderr
    if "EXTENSION SKIPPED" in out:
        print("SKIP: this host's pi ships no jiti loader")
        return
    assert proc.returncode != 0, (
        "the verifier PASSED a gate whose refusal names no lock — the named-lock "
        f"check is a happy path:\n{out}"
    )
    assert f"❌ {named}" in out, out


def test_a_shortened_copy_of_the_real_extension_passes_every_check(tmp_path):
    """The control for every test here that shortens the limit: nothing but the limit differs, so all pass.

    Without it a shortened limit that broke ordinary gate calls would make each mutant "caught" for
    the wrong reason, and a hang check that failed for every named limit would go unseen.
    """
    node = _node()
    if node is None:
        pytest.skip("node is not installed")
    copy = tmp_path / "fleet-governance-fast.ts"
    copy.write_text(_fast_limit(EXTENSION.read_text()))
    # Naming a check that PASSES must not end the run: every check still speaks.
    proc = _run(node, {"PI_GOV_EXT": str(copy), "PI_GOV_STOP_AT": "NO lock => write BLOCKED", **FAST})
    out = proc.stdout + proc.stderr
    if "EXTENSION SKIPPED" in out:
        pytest.skip("this host's pi ships no jiti loader")
    assert proc.returncode == 0, f"verifier failed on a copy that differs only in its limit:\n{out}"
    assert "❌" not in out, out
    assert "✅ NO lock => write BLOCKED" in out and "GOVERNANCE GATE OK" in out, out


def test_the_hang_check_measures_the_limit_it_was_told(tmp_path):
    """Naming a limit to the verifier must not let an extension with ANOTHER limit pass.

    The copy gives up after half the limit the verifier is told, so the hang check has to fail. (The
    same holds for the shipped 30 s extension run with a limit named; this is the quick form of it.)
    """
    node = _node()
    if node is None:
        pytest.skip("node is not installed")
    other = tmp_path / "fleet-governance-other-limit.ts"
    other.write_text(_fast_limit(EXTENSION.read_text()).replace(
        f"const GATE_TIMEOUT_MS = {FAST_LIMIT_MS};", f"const GATE_TIMEOUT_MS = {FAST_LIMIT_MS // 2};"))
    proc = _run(node, {"PI_GOV_EXT": str(other), **FAST})
    out = proc.stdout + proc.stderr
    if "EXTENSION SKIPPED" in out:
        pytest.skip("this host's pi ships no jiti loader")
    assert "failed to LOAD" not in out, out
    assert proc.returncode != 0 and "❌ the gate hangs => write BLOCKED" in out, out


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
    sys.exit(pytest.main([__file__, "-q"]))
