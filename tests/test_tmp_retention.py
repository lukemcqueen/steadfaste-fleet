"""A test run must leave no temp trees behind (pytest.ini retention, conftest.py dead-run locks).

Each case runs a real inner pytest against its own temp root. The known-bad cases run the same thing
without the fix and must leave files: that shows the check can fail.
"""
import configparser
import getpass
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
KEYS = ("tmp_path_retention_policy", "tmp_path_retention_count")

INNER = """
def test_writes(tmp_path, tmp_path_factory):
    (tmp_path / "payload").write_text("x")
    (tmp_path_factory.mktemp("src-template") / "payload").write_text("x")
"""


def _repo_settings():
    ini = configparser.ConfigParser(interpolation=None)
    ini.read(REPO / "pytest.ini")
    return {k: ini["pytest"][k] for k in KEYS if k in ini["pytest"]}


def _run(tmp_path, settings, *, conftest):
    """Run the inner suite; return every file left under its temp root."""
    project, temproot = tmp_path / "project", tmp_path / "temproot"
    project.mkdir()
    temproot.mkdir(exist_ok=True)
    (project / "pytest.ini").write_text("[pytest]\n" + "".join(f"{k} = {v}\n" for k, v in settings.items()))
    (project / "test_inner.py").write_text(INNER)
    if conftest:
        shutil.copy2(REPO / "conftest.py", project / "conftest.py")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")}
    env["PYTEST_DEBUG_TEMPROOT"] = str(temproot)
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                       cwd=project, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    return sorted(p.relative_to(temproot).as_posix() for p in temproot.rglob("*")
                  if p.is_file() and not p.is_symlink())


def _dead_run(tmp_path, pid, number=0):
    """What a killed run leaves: a numbered directory that still holds its lock."""
    run = tmp_path / "temproot" / f"pytest-of-{getpass.getuser()}" / f"pytest-{number}"
    run.mkdir(parents=True, mode=0o700)
    (run / ".lock").write_text(str(pid))
    (run / "leftover").write_text("x")
    return run


def _exited_pid():
    proc = subprocess.Popen([sys.executable, "-c", ""])
    proc.wait()
    return proc.pid


def test_a_passing_run_leaves_no_files(tmp_path):
    assert _run(tmp_path, _repo_settings(), conftest=True) == []


def test_known_bad_pytest_defaults_leave_files(tmp_path):
    left = _run(tmp_path, {}, conftest=True)
    assert len([p for p in left if p.endswith("payload")]) == 2, left


def _two_killed_runs(tmp_path, *, conftest):
    pid = _exited_pid()
    runs = [_dead_run(tmp_path, pid, n) for n in (0, 1)]
    _run(tmp_path, _repo_settings(), conftest=conftest)
    return [(r / "leftover").exists() for r in runs]


@pytest.mark.skipif(os.name != "posix", reason="the lock sweep needs POSIX pids")
def test_killed_runs_do_not_pile_up(tmp_path):
    # The newest one is the single run the retention count keeps.
    assert _two_killed_runs(tmp_path, conftest=True) == [False, True]


@pytest.mark.skipif(os.name != "posix", reason="the lock sweep needs POSIX pids")
def test_known_bad_without_the_sweep_killed_runs_pile_up(tmp_path):
    assert _two_killed_runs(tmp_path, conftest=False) == [True, True]


def test_a_live_runs_tree_is_left_alone(tmp_path):
    run = _dead_run(tmp_path, os.getpid())
    _run(tmp_path, _repo_settings(), conftest=True)
    assert (run / "leftover").exists() and (run / ".lock").exists()


@pytest.mark.skipif(os.name != "posix", reason="the lock sweep needs POSIX pids")
@pytest.mark.parametrize("error", [KeyError, OSError])
def test_the_sweep_survives_a_uid_with_no_user_name(tmp_path, monkeypatch, error):
    spec = importlib.util.spec_from_file_location("root_conftest", REPO / "conftest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    run = tmp_path / "pytest-of-unknown" / "pytest-0"
    run.mkdir(parents=True)
    (run / ".lock").write_text(str(_exited_pid()))

    def no_user():
        raise error("no passwd entry")

    monkeypatch.setattr(getpass, "getuser", no_user)
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path))
    module._release_dead_run_locks()
    assert not (run / ".lock").exists()
