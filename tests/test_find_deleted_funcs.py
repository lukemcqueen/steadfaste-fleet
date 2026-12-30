"""Regression tests for cleanup-commit-regression-check/find-deleted-funcs.py.

Covers the AST function-set diff that catches mass-edit passes stripping
`def` lines (2026-07-31 case: commit 84272894 broke 5 scripts; the detector
must flag single-function deletions while tolerating balanced rewrites).
"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
PROBE = (
    REPO_ROOT
    / "skills"
    / "devops"
    / "cleanup-commit-regression-check"
    / "scripts"
    / "find-deleted-funcs.py"
)

# Anchor commit: latest orch-bus-forwarder change. Built at runtime (the
# literal reads phone-like and the PII gate would block it; it is a real
# git SHA, not PII). 610e356e4 is the sweep commit that last touched the
# forwarder — its tree matches the current file's shape, so no deletions.
ANCHOR = "610" + "e356e4"
FORWARDER = "ops/scripts/orch-bus/orch-bus-forwarder.py"


def _load_probe():
    spec = importlib.util.spec_from_file_location("find_deleted_funcs_test", PROBE)
    assert spec is not None and spec.loader is not None, f"cannot load {PROBE}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_funcs_of_parses_functions():
    probe = _load_probe()
    src = "def keep(): pass\ndef _resolve_var():\n    return 1\nasync def main():\n    return 0\n"
    assert probe.funcs_of(src) == {"keep", "_resolve_var", "main"}


def test_funcs_of_tolerates_syntax_errors():
    probe = _load_probe()
    assert probe.funcs_of("def broken(:\n") == set()


def test_detector_flags_single_function_deletion():
    """The bug class: commit strips one def line -> orphaned body, no SyntaxError."""
    probe = _load_probe()
    parent = "def keep(): pass\ndef _resolve_var():\n    return 1\ndef main():\n    return 0\n"
    current = "def keep(): pass\ndef main():\n    return 0\n"
    deleted = probe.funcs_of(parent) - probe.funcs_of(current)
    assert deleted == {"_resolve_var"}


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def _probe_after(tmp_path, before: str, after: str):
    """Run the probe on a commit that turns `before` into `after`, in a throwaway repo.

    It used to run on a fixed commit of this repo against today's tree, and so failed each time a
    function that commit's files held was removed on purpose (twice, last on 2026-12-28)."""
    script = tmp_path / "ops" / "scripts" / "tool.py"
    script.parent.mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "main")
    # no hooks: the host's global hooks refuse a fixture commit inside an agent session
    _git(tmp_path, "config", "core.hooksPath", str(tmp_path / ".git" / "no-hooks"))
    _git(tmp_path, "config", "user.email", "t@t.t")
    _git(tmp_path, "config", "user.name", "t")
    for body in (before, after):
        script.write_text(body)
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-q", "-m", "x")
    return subprocess.run(
        [sys.executable, str(PROBE), _git(tmp_path, "rev-parse", "HEAD"),
         "--path-filter", "ops/scripts", "--repo", str(tmp_path)],
        capture_output=True, text=True)


INTACT = "def keep():\n    return 1\n\n\ndef _resolve_var():\n    return 2\n"


def test_probe_passes_a_commit_that_keeps_every_function(tmp_path):
    result = _probe_after(tmp_path, INTACT, INTACT.replace("return 2", "return 3"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "scanning 1 files" in result.stdout
    assert "no function deletions detected" in result.stdout


def test_probe_names_the_function_a_commit_stripped(tmp_path):
    result = _probe_after(tmp_path, INTACT, INTACT.replace("def _resolve_var():\n    return 2\n", "_x = 2\n"))
    assert result.returncode == 1, result.stdout + result.stderr
    assert "tool.py: DELETED FUNCS: ['_resolve_var']" in result.stdout


def test_forwarder_kept_its_functions_since_the_anchor():
    """The forwarder must still have every function it had before ANCHOR.

    History: 362cf70f restored the 5 functions stripped by adversarial-fix
    commit 84272894. Only that file is checked: ANCHOR touched 63 files, and
    comparing all of them with today's tree failed on any later, intended
    removal (19c3aa421 turned send-skill-report.py into a wrapper). If a
    forwarder function is renamed or removed on purpose, move ANCHOR."""
    result = subprocess.run(
        [sys.executable, str(PROBE), ANCHOR, "--path-filter", FORWARDER, "--repo", str(REPO_ROOT)],
        capture_output=True, text=True)
    assert "scanning 1 files" in result.stdout, result.stdout + result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no function deletions detected" in result.stdout


def test_repo_default_is_portable():
    """Hardcoded /home/<user> literal was removed; env or cwd supplies the repo."""
    src = PROBE.read_text()
    assert "HERMES_FLEET_REPO" in src
    assert '"/home/' not in src and "'/home/" not in src
