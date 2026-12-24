#!/usr/bin/env python3
"""Tests for pre-commit-score monorepo test-discovery fix.

Claude Code agent smoke test (2026-08-24, verified by Esther): pre-commit-score
fabricates pass-pct=100 for monorepos. It only measures when a ROOT-level
pytest.ini/setup.cfg/pyproject.toml exists AND tests live in tests/ at root.
Repos with apps/<svc>/ layout (client-av: tests in apps/api/tests, config in
apps/api/pyproject.toml, runner `./run test`) never trigger measurement —
every cycle scores pass-pct=100 unmeasured, inflating governance scores.

Fix (Claude Code agent proposal, verified sound):
1. Per-repo opt-in: ops/scripts/test-command.sh at repo root — the repo
   declares how tests run (e.g. `./run test`). Executed if present.
2. Fallback discovery: find test configs up to depth 3 (pytest.ini,
   pyproject.toml with [tool.pytest], setup.cfg) and measure each.
3. Warn when test infra exists but measurement fails — never silent 100.
4. Keep fail-open (100) only when NO test infra exists.

Run: python3 -m pytest tests/test_precommit_test_discovery.py -q
"""
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))

# Import the discovery logic (extracted to an importable module)
import ops.scripts.precommit_test_discovery as ptd  # noqa: E402


# ── Discovery tests ──────────────────────────────────────────

def test_finds_nested_pyproject(tmp_path):
    """A pyproject.toml at apps/api/ (depth 2) is discovered."""
    (tmp_path / "apps" / "api").mkdir(parents=True)
    (tmp_path / "apps" / "api" / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    dirs = ptd.discover_test_dirs(str(tmp_path), max_depth=3)
    assert (tmp_path / "apps" / "api") in dirs


def test_finds_nested_pytest_ini(tmp_path):
    (tmp_path / "services" / "auth" / "tests").mkdir(parents=True)
    (tmp_path / "services" / "auth" / "pytest.ini").write_text("[pytest]\n")
    dirs = ptd.discover_test_dirs(str(tmp_path), max_depth=3)
    assert (tmp_path / "services" / "auth") in dirs


def test_ignores_pyproject_without_pytest_tool(tmp_path):
    """A pyproject.toml without [tool.pytest] is NOT a test config."""
    (tmp_path / "apps" / "web").mkdir(parents=True)
    (tmp_path / "apps" / "web" / "pyproject.toml").write_text("[build-system]\n")
    dirs = ptd.discover_test_dirs(str(tmp_path), max_depth=3)
    assert (tmp_path / "apps" / "web") not in dirs


def test_respects_max_depth(tmp_path):
    """A config at depth 4 (beyond max_depth=3) is NOT discovered."""
    (tmp_path / "a" / "b" / "c" / "d").mkdir(parents=True)
    (tmp_path / "a" / "b" / "c" / "d" / "pytest.ini").write_text("[pytest]\n")
    dirs = ptd.discover_test_dirs(str(tmp_path), max_depth=3)
    assert not dirs


# ── Test-command opt-in tests ────────────────────────────────

def test_test_command_script_used_when_present(tmp_path):
    """ops/scripts/test-command.sh at repo root is preferred over discovery."""
    scripts = tmp_path / "ops" / "scripts"
    scripts.mkdir(parents=True)
    tc = scripts / "test-command.sh"
    tc.write_text("#!/usr/bin/env bash\necho '7 passed'\n")
    tc.chmod(0o755)
    cmd = ptd.resolve_test_command(str(tmp_path))
    assert cmd is not None
    assert "test-command.sh" in cmd


def test_test_command_absent_falls_back_to_discovery(tmp_path):
    """No test-command.sh → discovery is used."""
    cmd = ptd.resolve_test_command(str(tmp_path))
    assert cmd is None  # falls through to discovery path


# ── Measurement tests ────────────────────────────────────────

def test_measure_pass_pct_from_output():
    assert ptd.parse_pass_pct("8 passed, 2 failed in 0.3s") == 80
    assert ptd.parse_pass_pct("10 passed in 0.1s") == 100
    assert ptd.parse_pass_pct("5 failed in 0.2s") == 0


def test_parse_pass_pct_counts_errors_as_failures():
    """Claude Code agent finding (verified): 'N passed, M errors' scored 100."""
    assert ptd.parse_pass_pct("598 passed, 69 warnings, 15 errors in 13.38s") == 98
    assert ptd.parse_pass_pct("612 passed in 10.5s") == 100
    assert ptd.parse_pass_pct("598 passed, 14 failed in 13.38s") == 98


def test_parse_pass_pct_errors_only_is_zero():
    """No passed token but errors present → 0, never None (silent 100)."""
    assert ptd.parse_pass_pct("3 errors in 0.2s") == 0


def test_parse_pass_pct_no_summary_is_none():
    """Unparseable output → None (caller warns; never silent 100)."""
    assert ptd.parse_pass_pct("random output without summary") is None


def test_no_test_infra_is_fail_open():
    """No test configs found → pass_pct stays 100 (fail-open), no warning."""
    assert ptd.classify_measurement(100, found_infra=False, warned=False) == {
        "pass_pct": 100, "warned": False}


def test_infra_present_but_measurement_failed_warns():
    """Test infra exists but pytest output unparseable → warn, not silent 100."""
    result = ptd.classify_measurement(100, found_infra=True, warned=True)
    assert result["warned"] is True
    assert result["pass_pct"] == 100  # fail-open but flagged


# ── The commit reads a test receipt and runs no test (operator 2026-12-24) ──

def _repo_with_tests(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    scripts = tmp_path / "ops" / "scripts"
    scripts.mkdir(parents=True)
    tc = scripts / "test-command.sh"
    marker = tmp_path / "TESTS-RAN"
    tc.write_text(f"#!/usr/bin/env bash\ntouch '{marker}'\necho '7 passed'\n")
    tc.chmod(0o755)
    return tmp_path


def test_known_bad_a_commit_runs_no_test(tmp_path):
    """The old measurer ran the repo's test command inside every commit; it must not run any more."""
    root = _repo_with_tests(tmp_path)
    result = ptd.measure_passes(str(root), staged=lambda _r: {"pass_pct": 100, "measured": False, "reason": "none"})
    assert not (root / "TESTS-RAN").exists()
    assert result["pass_pct"] == 100 and result["warned"] is True and result["reason"] == "none"


def test_a_covering_receipt_is_a_measured_100_without_a_warning(tmp_path):
    root = _repo_with_tests(tmp_path)
    result = ptd.measure_passes(str(root), staged=lambda _r: {"pass_pct": 100, "measured": True, "reason": "ok"})
    assert result["pass_pct"] == 100 and result["warned"] is False


def test_known_bad_a_failed_run_of_the_staged_content_lowers_the_score(tmp_path):
    root = _repo_with_tests(tmp_path)
    result = ptd.measure_passes(str(root), staged=lambda _r: {"pass_pct": 50, "measured": True, "reason": "1 of 2"})
    assert result["pass_pct"] == 50 and result["warned"] is False


def test_no_receipt_in_a_repo_without_tests_is_100_without_a_warning(tmp_path):
    result = ptd.measure_passes(str(tmp_path), staged=lambda _r: {"pass_pct": 100, "measured": False, "reason": "x"})
    assert result == {"pass_pct": 100, "warned": False, "dirs_measured": [], "reason": ""}


def test_known_bad_a_broken_receipt_reader_warns_instead_of_a_silent_100(tmp_path):
    root = _repo_with_tests(tmp_path)

    def boom(_r):
        raise RuntimeError("no validator")
    result = ptd.measure_passes(str(root), staged=boom)
    assert result["warned"] is True and "no validator" in result["reason"]


def test_the_real_reader_loads_from_beside_the_module_and_the_hook_prints_the_reason():
    assert callable(ptd._receipts().staged)
    hook = (_REPO / "ops" / "scripts" / "pre-commit-score").read_text()
    assert "python3 -m pytest" not in hook, "the commit hook must not run tests"
    assert "no test receipt covers the staged change" in hook and "_MEASURE_REASON" in hook


def test_known_bad_the_unmeasured_warning_does_not_depend_on_ls_under_pipefail():
    """A pipe from ls into grep is false under pipefail whenever one of the files is missing, so a repo with only
    pytest.ini lost the 'measurer did not run' warning. The hook tests each file instead."""
    import subprocess
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent          # holds pytest.ini, no setup.cfg
    hook = (repo / "ops/scripts/pre-commit-score").read_text()
    assert "set -euo pipefail" in hook
    assert "ls pytest.ini setup.cfg pyproject.toml" not in hook
    line = "[[ -f pytest.ini || -f setup.cfg || -f pyproject.toml ]]"
    assert line in hook

    def warns(condition):
        script = "set -euo pipefail; if " + condition + "; then echo warn; fi"
        return subprocess.run(["bash", "-c", script], cwd=repo, capture_output=True, text=True).stdout.strip()

    assert warns("ls pytest.ini no-such-file.cfg 2>/dev/null | grep -q .") == ""
    assert warns(line.replace("setup.cfg", "no-such-file.cfg")) == "warn"
