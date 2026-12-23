#!/usr/bin/env python3
"""Regression: mycortex psql helpers must resolve the docker CLI under a
launchd-minimal PATH (agent-mycortex-sync cron, 2026-12-01, cycle #10634).

Launchd cron sessions inherit PATH=/usr/bin:/bin:/usr/sbin:/sbin — no
/usr/local/bin, where Docker Desktop installs its CLI. The mycortex CLI's
_psql_base() hardcoded the bare name "docker", so subprocess.run() raised
FileNotFoundError on every cron tick while the same command worked in an
interactive shell. The fix resolves docker via PATH first, then the Docker
Desktop install locations, and raises a diagnostic otherwise.

Discrimination: against the pre-fix CLI, cmd[0] == "docker" (not absolute) and
the probe asserts an absolute, existing path — so this case fails pre-fix and
passes post-fix.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CLI = REPO / "ops" / "scripts" / "manage" / "mycortex"
MINIMAL_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"  # launchd's default for cron


def _probe_cli(home: str) -> str:
    """Return the docker binary _psql_base() invokes under a launchd-minimal PATH.

    That is cmd[0] on macOS; on Linux the call is wrapped as `sg docker -c "<docker> exec …"`,
    so it is the first word of the wrapped command.
    """
    code = (
        "import runpy, json; "
        "ns = runpy.run_path(%r, run_name='mycortex_probe'); "
        "cmd = ns['_psql_base']('mycortex_reader', 'mycortex'); "
        "print(json.dumps(cmd[3].split()[0] if cmd[:3] == ['sg', 'docker', '-c'] else cmd[0]))"
        % str(CLI)
    )
    env = {"HOME": home, "PATH": MINIMAL_PATH, "TMPDIR": "/tmp"}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env, timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(f"CLI probe failed: {proc.stderr[-800:]}")
    return proc.stdout.strip().strip('"')


def test_psql_base_resolves_docker_under_minimal_path() -> None:
    with tempfile.TemporaryDirectory() as td:
        resolved = _probe_cli(td)
        # Post-fix: an absolute path to an existing binary.
        assert resolved != "docker", f"bare 'docker' still used: {resolved}"
        assert resolved.startswith("/"), f"not absolute: {resolved}"
        assert os.path.exists(resolved), f"resolved path missing: {resolved}"
        print(f"  PASS  _psql_base() docker = {resolved} (exists, absolute)")


def test_docker_bin_prefers_path_then_known_locations() -> None:
    """Under the same minimal PATH, _docker_bin() must return the CLI path
    Docker Desktop installs (a known candidate), not raise FileNotFoundError."""
    with tempfile.TemporaryDirectory() as td:
        code = (
            "import runpy, json; "
            "ns = runpy.run_path(%r, run_name='mycortex_probe'); "
            "print(json.dumps(ns['_docker_bin']()))" % str(CLI)
        )
        env = {"HOME": td, "PATH": MINIMAL_PATH, "TMPDIR": "/tmp"}
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, env=env, timeout=60,
        )
        assert proc.returncode == 0, f"docker_bin raised: {proc.stderr[-800:]}"
        path = proc.stdout.strip().strip('"')
        assert path.startswith("/") and os.path.exists(path), f"bad docker path: {path}"
        print(f"  PASS  _docker_bin() = {path}")


if __name__ == "__main__":
    test_psql_base_resolves_docker_under_minimal_path()
    test_docker_bin_prefers_path_then_known_locations()
    print("docker-resolution checks passed")
