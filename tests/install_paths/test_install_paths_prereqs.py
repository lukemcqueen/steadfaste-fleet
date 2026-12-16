"""prereqs.inc.sh (plan H2) and the fleet-update.sh bash-4 re-exec block that inlines it."""
from __future__ import annotations

import re

import pytest

from fleet_fixture import BASH32, REPO, needs_bash32

FLEET_UPDATE = REPO / "ops" / "scripts" / "fleet-update.sh"
GIT_MSG = "git is required — macOS: xcode-select --install; Linux: your package manager"


def pre(env, body, **kw):
    return env.bash(f'set -euo pipefail; . "$INSTALL/prereqs.inc.sh"; {body}', **kw)


def fake_bash(env, name: str, major: int):
    """An executable that answers the version probe like bash <major>."""
    p = env.tmp / name
    p.write_text(f'#!/bin/sh\n[ "$1" = "-c" ] && exit $([ {major} -ge 4 ] && echo 0 || echo 1)\n'
                 f'echo "fake-bash{major} $*"\n')
    p.chmod(0o755)
    return p


def python_stub(env, version: str):
    """python3 that reports `version` and passes/fails the >=3.11 gate like the real one."""
    major, minor = (int(x) for x in version.split("."))
    env.stub("python3", f'echo "{version}"; exit 0')
    return major, minor


# ── git / python ────────────────────────────────────────────────────────────

def test_git_ok_and_failing_shim_counts_as_missing(fleet_env):
    assert pre(fleet_env, "fleet_check_git").returncode == 0
    fleet_env.stub("git", rc=1)    # a CLT shim that exists but cannot run
    r = pre(fleet_env, "fleet_check_git")
    assert r.returncode == 1 and r.stderr.strip() == GIT_MSG


@pytest.mark.parametrize("version,ok", [("3.10", False), ("3.11", True), ("3.12", True),
                                        ("2.7", False)])
def test_python_version_gate(fleet_env, version, ok):
    python_stub(fleet_env, version)
    r = pre(fleet_env, "fleet_check_python")
    assert (r.returncode == 0) is ok
    if not ok:
        assert r.stderr.strip() == (f"python3 >= 3.11 is required (found {version}) — "
                                    "macOS: brew install python@3.12")


def test_python_missing_reports_none(fleet_env):
    fleet_env.stub("python3", rc=127)
    r = pre(fleet_env, "fleet_check_python")
    assert r.returncode == 1 and "(found none)" in r.stderr


# ── bash 4 ──────────────────────────────────────────────────────────────────

def test_finds_bash4_from_candidates(fleet_env):
    b3 = fake_bash(fleet_env, "b3", 3)
    b5 = fake_bash(fleet_env, "b5", 5)
    r = pre(fleet_env, "fleet_find_bash4",
            extra_env={"FLEET_BASH4_CANDIDATES": f"/nope:{b3}:{b5}"})
    assert r.stdout.strip() == str(b5)


def _no_bash4(env):
    return {"FLEET_BASH4_CANDIDATES": f"{env.tmp}/none1:{env.tmp}/none2"}


def test_no_bash4_no_brew_prints_command_and_fails(fleet_env):
    r = pre(fleet_env, "fleet_ensure_bash4", extra_env=_no_bash4(fleet_env))
    assert r.returncode == 1 and "brew install bash" in r.stderr
    assert "never installs Homebrew" in r.stderr


def test_assume_yes_installs_with_brew_stdin_devnull(fleet_env):
    b5 = fake_bash(fleet_env, "b5", 5)
    # brew "installs" bash by creating the candidate; records whether stdin was a tty/pipe.
    fleet_env.stub("brew", f'cp "{b5}" "{fleet_env.tmp}/none1"; '
                           f'[ -t 0 ] && echo tty >> "$FLEET_STUB_LOG"; '
                           f'cat >> "$FLEET_STUB_LOG"')
    r = pre(fleet_env, "fleet_ensure_bash4",
            extra_env={**_no_bash4(fleet_env), "FLEET_ASSUME_YES": "1"},
            stdin=None)
    assert r.returncode == 0, r.stderr
    assert fleet_env.calls_of("brew") == ["brew install bash"]
    assert "tty" not in fleet_env.calls.read_text()


def test_tty_answer_drives_brew_and_no_tty_never_prompts(fleet_env):
    fleet_env.stub("brew")
    tty = fleet_env.tmp / "tty"
    tty.write_text("n\n")
    r = pre(fleet_env, "fleet_ensure_bash4",
            extra_env={**_no_bash4(fleet_env), "FLEET_TTY": str(tty)})
    assert r.returncode == 1 and fleet_env.calls_of("brew") == []
    assert "[y/N]" in tty.read_text(), "the question goes to the tty"
    tty.write_text("y\n")
    r = pre(fleet_env, "fleet_ensure_bash4",
            extra_env={**_no_bash4(fleet_env), "FLEET_TTY": str(tty)})
    assert fleet_env.calls_of("brew") == ["brew install bash"]
    # An unopenable tty: no prompt, no brew, the command is printed.
    fleet_env.calls.unlink()
    r = pre(fleet_env, "fleet_ensure_bash4",
            extra_env={**_no_bash4(fleet_env), "FLEET_TTY": str(fleet_env.tmp / "no" / "tty")})
    assert r.returncode == 1 and fleet_env.calls_of("brew") == []
    assert "brew install bash" in r.stderr
    assert not (fleet_env.tmp / "no").exists(), "the open-test creates nothing"


def test_check_mode_only_reports(fleet_env):
    fleet_env.stub("brew")
    before = fleet_env.snapshot()
    r = pre(fleet_env, "fleet_preflight --check",
            extra_env={**_no_bash4(fleet_env), "FLEET_ASSUME_YES": "1"})
    assert r.returncode == 1 and "bash >= 4 is required" in r.stderr
    assert fleet_env.calls_of("brew") == []
    assert fleet_env.snapshot() == before


def test_preflight_stops_at_first_failure_before_bash4(fleet_env):
    fleet_env.stub("git", rc=1)
    fleet_env.stub("brew")
    r = pre(fleet_env, "fleet_preflight",
            extra_env={**_no_bash4(fleet_env), "FLEET_ASSUME_YES": "1"})
    assert r.returncode == 1 and r.stderr.strip() == GIT_MSG
    assert fleet_env.calls_of("brew") == []


def test_never_installs_homebrew():
    src = (REPO / "ops/scripts/install/prereqs.inc.sh").read_text()
    assert "Homebrew/install" not in src and "brew.sh/install" not in src


def test_seam_ignored_without_fleet_test(fleet_env):
    b5 = fake_bash(fleet_env, "b5", 5)
    r = pre(fleet_env, "fleet_bash4_candidates",
            extra_env={"FLEET_BASH4_CANDIDATES": str(b5)}, unset=("FLEET_TEST",))
    assert r.stdout.strip() == "/opt/homebrew/bin/bash:/usr/local/bin/bash:/opt/local/bin/bash"
    assert "ignoring FLEET_BASH4_CANDIDATES" in r.stderr


# ── fleet-update.sh's inlined bash-4 block ──────────────────────────────────

def _inline_block() -> str:
    src = FLEET_UPDATE.read_text()
    m = re.search(r"^# >>> fleet-inline:bash4-reexec\n(.*?)^# <<< fleet-inline:bash4-reexec$",
                  src, re.S | re.M)
    assert m, "fleet-update.sh must carry the marker-delimited bash4-reexec block"
    return m.group(1)


@pytest.mark.parametrize("fleet_test,value", [("1", "SET"), (None, "SET"), ("1", None),
                                              (None, None), ("0", "SET")])
def test_inline_candidates_equal_prereqs(fleet_env, fleet_test, value):
    """Same stdout AND stderr as prereqs.inc.sh's fleet_bash4_candidates."""
    block = _inline_block()
    fn = block[:block.index("\nif [[ -z")]   # the candidate function only
    extra = {}
    unset = ["FLEET_TEST"]
    if fleet_test is not None:
        extra["FLEET_TEST"] = fleet_test
        unset = []
    if value:
        extra["FLEET_BASH4_CANDIDATES"] = f"{fleet_env.tmp}/a:{fleet_env.tmp}/b"
    a = fleet_env.bash(f"{fn}\n_fu_bash4_candidates", extra_env=extra, unset=unset)
    b = pre(fleet_env, "fleet_bash4_candidates", extra_env=extra, unset=unset)
    assert (a.stdout, a.stderr) == (b.stdout, b.stderr)


@needs_bash32
def test_reexec_under_bash32_uses_the_seam(fleet_env):
    b5 = fake_bash(fleet_env, "b5", 5)
    r = fleet_env.run([BASH32, FLEET_UPDATE, "--status"],
                      extra_env={"FLEET_BASH4_CANDIDATES": f"{fleet_env.tmp}/none:{b5}"})
    assert r.stdout.startswith(f"fake-bash5 {FLEET_UPDATE} --status"), (r.stdout, r.stderr)


@needs_bash32
def test_reexec_seam_ignored_without_fleet_test(fleet_env):
    b5 = fake_bash(fleet_env, "b5", 5)
    r = fleet_env.run([BASH32, FLEET_UPDATE, "--help"],
                      extra_env={"FLEET_BASH4_CANDIDATES": str(b5)}, unset=("FLEET_TEST",))
    # --help is answered before the re-exec, so the seam is not even read.
    assert r.returncode == 0 and "Usage" in r.stdout and "fake-bash5" not in r.stdout
    script = fleet_env.tmp / "block.sh"
    script.write_text(_inline_block() + '\necho "ran under ${BASH_VERSINFO[0]}"\n')
    r = fleet_env.run([BASH32, script],
                      extra_env={"FLEET_BASH4_CANDIDATES": str(b5)}, unset=("FLEET_TEST",))
    assert "fake-bash5" not in r.stdout, "the seam must not be honoured without FLEET_TEST"
    assert "ignoring FLEET_BASH4_CANDIDATES" in r.stderr


@needs_bash32
def test_no_bash4_anywhere_fails_with_message(fleet_env):
    r = fleet_env.run([BASH32, FLEET_UPDATE, "--status"],
                      extra_env={"FLEET_BASH4_CANDIDATES": f"{fleet_env.tmp}/none"})
    assert r.returncode == 1 and "requires bash >= 4.0" in r.stdout


@needs_bash32
def test_preflight_under_bash32(fleet_env):
    b5 = fake_bash(fleet_env, "b5", 5)
    r = pre(fleet_env, 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"; fleet_preflight --check',
            interp=BASH32, extra_env={"FLEET_BASH4_CANDIDATES": str(b5)})
    assert r.stdout.strip() == "3.2"
    assert r.returncode == 0, r.stderr
