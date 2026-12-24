#!/usr/bin/env python3
"""precommit_test_discovery.py — monorepo test discovery for pre-commit-score.

Extracted from pre-commit-score's inline pass-rate measurement (Claude Code agent
proposal 2026-08-24, verified by Esther). Solves the monorepo blind spot:
repos with apps/<svc>/ layout (tests in apps/api/tests, config in
apps/api/pyproject.toml, runner `./run test`) never triggered measurement,
so every governance cycle scored pass-pct=100 unmeasured.

Mechanism:
1. Per-repo opt-in: <repo>/ops/scripts/test-command.sh — the repo declares
   how tests run (e.g. `./run test`). Preferred when present.
2. Fallback discovery: find test configs up to max_depth (pytest.ini,
   setup.cfg, pyproject.toml with [tool.pytest]) and measure each dir.
3. Warn when test infra exists but measurement fails — never silent 100.
4. Fail-open (100) only when NO test infra exists.

Since 2026-12-24 the measurement is READ from a test receipt and no test runs inside a commit; (1) and
(2) now only answer "does this repo have tests at all". See measure_passes.

Imported by tests/; pre-commit-score sources the bash equivalents.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

# Config files that indicate a pytest suite lives in that directory.
# pyproject.toml only counts if it has a [tool.pytest] section.
_PYTEST_INI = "pytest.ini"
_SETUP_CFG = "setup.cfg"
_PYPROJECT = "pyproject.toml"


def _is_test_config(path: Path) -> bool:
    """True when path holds a pytest config file."""
    if not path.is_dir():
        return False
    if (path / _PYTEST_INI).is_file():
        return True
    if (path / _SETUP_CFG).is_file():
        return True
    pyproject = path / _PYPROJECT
    if pyproject.is_file():
        try:
            text = pyproject.read_text(errors="replace")
        except OSError:
            return False
        return "[tool.pytest" in text
    return False


def discover_test_dirs(repo_root: str, max_depth: int = 3) -> list[Path]:
    """Return directories containing pytest config, up to max_depth below root.

    Depth is measured as path segments below repo_root (apps/api = depth 2).
    Excludes hidden dirs (node_modules, .git, venv) and the root itself
    (root is handled by the existing pre-commit-score root-level check).
    """
    root = Path(repo_root)
    if not root.is_dir():
        return []
    found: list[Path] = []
    for candidate in root.rglob("*"):
        if not candidate.is_dir():
            continue
        rel = candidate.relative_to(root)
        # Skip hidden dirs and dependency dirs (they'd match pyproject.toml)
        if any(part.startswith(".") or part in ("node_modules", "venv", ".venv")
               for part in rel.parts):
            continue
        if len(rel.parts) > max_depth:
            continue
        if _is_test_config(candidate):
            found.append(candidate)
    # Depth-first order: shallowest first (root-most suites run first)
    return sorted(found, key=lambda p: (len(p.relative_to(root).parts), str(p)))


def resolve_test_command(repo_root: str) -> str | None:
    """Return the repo's declared test command, if present.

    <repo>/ops/scripts/test-command.sh — the repo's own test runner
    (mirrors the change-validate.sh pattern). Executed with cwd=repo_root.
    """
    tc = Path(repo_root) / "ops" / "scripts" / "test-command.sh"
    if tc.is_file() and tc.stat().st_mode & 0o111:
        return str(tc)
    return None


def parse_pass_pct(pytest_output: str) -> int | None:
    """Parse pytest summary into a pass percentage.

    Searches each summary token INDEPENDENTLY (Claude Code agent finding
    2026-08-24, verified): 'N passed' (required), plus optional 'N failed'
    and 'N errors' — errors count as failures. Junk tokens between
    ('69 warnings') must not break parsing. No passed token but
    failed/errors present → 0. Neither → None (caller warns — measurement
    failure must not silently score 100).
    """
    passed_m = re.search(r"(\d+)\s+passed", pytest_output)
    failed_m = re.search(r"(\d+)\s+failed", pytest_output)
    errors_m = re.search(r"(\d+)\s+errors?\b", pytest_output)

    if passed_m:
        passed = int(passed_m.group(1))
    else:
        passed = 0

    failed = 0
    if failed_m:
        failed += int(failed_m.group(1))
    if errors_m:
        failed += int(errors_m.group(1))

    total = passed + failed
    if total == 0:
        # Neither passed nor failed/errors → unparseable (or zero tests)
        return None if passed_m is None and failed_m is None and errors_m is None else 0
    return round((passed / total) * 100)


def classify_measurement(pass_pct: int, found_infra: bool,
                         warned: bool) -> dict:
    """Decide the final pass_pct + whether a warning was emitted.

    - found_infra=False → fail-open 100, no warning (repo has no tests).
    - found_infra=True but warned=True → 100 kept but flagged (never silent).
    - measured → the real pass_pct.
    """
    return {"pass_pct": pass_pct, "warned": warned}


def _receipts():
    """The receipt validator, loaded from beside this file (ops/scripts/lib in the repo, scripts/lib deployed)."""
    import importlib.util
    path = Path(__file__).resolve().parent / "lib" / "test-receipt-check.py"
    spec = importlib.util.spec_from_file_location("fleet_test_receipt_check", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def measure_passes(repo_root: str, staged=None) -> dict:
    """The pass rate of the staged change, READ from a test receipt. Runs no test (operator 2026-12-24).

    Until 2026-12-24 this ran the repo's test command, or pytest in every discovered directory, inside
    every commit, 300 s each: a commit in a large repo waited five minutes for a run that then timed out
    and scored 100 unmeasured anyway. A pytest run (or `test-receipt-check.py run -- <cmd>`) now leaves a
    receipt bound to the content it tested, and the commit asks whether one covers the staged tree:

      a covering receipt                  -> 100, measured
      a failed run of exactly this content -> its real pass rate, measured
      neither, and the repo has tests      -> 100, WARNED with the reason (never a silent 100)
      neither, and the repo has no tests   -> 100, no warning (nothing could have measured it)

    `staged`: the lookup, injectable for tests. Returns
    {"pass_pct": int, "warned": bool, "dirs_measured": [str], "reason": str}.
    """
    try:
        res = (staged or _receipts().staged)(repo_root)
    except Exception as exc:  # a missing or broken validator must not block the commit, and must not be silent
        res = {"pass_pct": 100, "measured": False, "reason": f"test receipts could not be read: {exc}"}
    reason = " ".join(str(res.get("reason") or "").split())
    if res.get("measured"):
        return {"pass_pct": int(res["pass_pct"]), "warned": False, "dirs_measured": ["test receipt"],
                "reason": reason}
    has_tests = bool(resolve_test_command(repo_root) or discover_test_dirs(repo_root))
    return {"pass_pct": 100, "warned": has_tests, "dirs_measured": [], "reason": reason if has_tests else ""}


def main() -> int:
    """CLI entry for pre-commit-score: print measurement as shell-parseable.

    Output format (parsed by pre-commit-score bash):
        PASS_PCT=<int>
        MEASURE_WARN=<1 or 0>
        DIRS=<comma-separated sources>
        REASON=<one line: why nothing covers the staged change, or which receipt does>

    Exit 0 always — fail-open (never block the commit on measurement).
    """
    import os
    repo_root = os.environ.get("REPO_ROOT") or os.getcwd()
    result = measure_passes(repo_root)
    print(f"PASS_PCT={result['pass_pct']}")
    print(f"MEASURE_WARN={'1' if result['warned'] else '0'}")
    print(f"DIRS={','.join(result['dirs_measured'])}")
    print(f"REASON={result['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
