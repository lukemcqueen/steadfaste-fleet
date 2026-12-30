#!/usr/bin/env python3
"""Provenance for docs/evidence/pii-gate-redaction-evidence.txt.

The artifact is a claim about a public file, so it must be ACTUAL script
output: this test re-runs the generator in --check mode and fails when the
committed evidence no longer matches the live derivation, or when the claim it
records does not hold. A hand-written table cannot pass.
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_MANAGE = _REPO / "ops" / "scripts" / "manage"
_GENERATOR = _MANAGE / "pii-gate-evidence.py"
_RUNNER = _MANAGE / "run-pii-gate-evidence.sh"
_ARTIFACT = _REPO / "docs" / "evidence" / "pii-gate-redaction-evidence.txt"


def test_the_generator_and_runner_are_both_present():
    assert _GENERATOR.is_file(), f"missing {_GENERATOR}"
    assert _RUNNER.is_file(), f"missing {_RUNNER}"


def test_the_committed_evidence_is_actual_script_output():
    proc = subprocess.run(
        [sys.executable, str(_GENERATOR), "--check"],
        cwd=str(_REPO), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_the_committed_artifact_records_a_pass():
    assert "**Verdict: PASS**" in _ARTIFACT.read_text(encoding="utf-8")


def _generator():
    spec = importlib.util.spec_from_file_location("pii_gate_evidence", _GENERATOR)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_slow_run_gives_the_same_evidence_as_a_fast_one():
    """pytest pads its summary to 80 columns, so the time also sets the "=" count.
    Known-bad case: with only the time removed, the 12 s line differs."""
    mod = _generator()
    fast, slow, minute = (
        f" 54 passed in {t} ".center(80, "=") for t in ("4.31s", "12.34s", "62.10s (0:01:02)"))
    assert mod._ELAPSED_RE.sub("", fast) != mod._ELAPSED_RE.sub("", slow)
    assert {mod._without_timing(x) for x in (fast, slow, minute)} == {"54 passed"}
    failed = " 1 failed, 53 passed in 4.31s ".center(80, "=")
    assert mod._without_timing(failed) == "1 failed, 53 passed"


def test_only_the_head_id_is_left_out_of_the_comparison():
    same = _generator()._same_but_for_head
    row = "| tests/x passes on the redacted revision | PASS | {}: === {} passed === |"
    assert same(row.format("aaaaaaa", 54)) == same(row.format("bbbbbbbbb", 54))
    assert same(row.format("aaaaaaa", 54)) != same(row.format("aaaaaaa", 53))
    assert same(row.format("aaaaaaa", 54)) != same(row.format("aaaaaaa", 54).replace("PASS", "FAIL"))
    other = "| The redacted revision carries no identifier component | PASS | {}: 0 |"
    assert same(other.format("aaaaaaa")) != same(other.format("bbbbbbb"))
