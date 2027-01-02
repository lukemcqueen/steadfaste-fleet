"""Real inherited locks and interrupted landings in isolated repositories."""
import fcntl
import os
import subprocess
import sys
import time

import pytest

from test_fleet_land import Host, git


@pytest.mark.parametrize("payload", [
    '{"boot":"same-boot","boot":"another-boot"}', '{',
    '{"boot":"same-boot","protocol":"inherited-v1","job_id":"invalid"}',
])
def test_damaged_holds_cannot_authorize_recovery(tmp_path, monkeypatch, payload):
    land = Host(tmp_path, monkeypatch).land
    path = tmp_path / "run.lock"
    path.write_text(payload)
    with path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert land._process_hold_pending(lock)
    assert path.read_text() == payload


@pytest.mark.parametrize("field", ["repo_common", "job_id"])
def test_recovery_requires_the_launch_identity_even_with_a_free_lease(tmp_path, monkeypatch, field):
    host = Host(tmp_path, monkeypatch)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    path = repo.dir / "run.lock"
    with path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        host.land._arm_process_hold(lock.fileno(), repo.common)
        with host.land._job_lease(lock.fileno()) as lease_path, lease_path.open("rb") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            proc = host.land._start_guarded_job(
                ["git", "-C", str(host.main), "rev-parse", "HEAD"], lock.fileno(), None, lease.fileno())
            proc.communicate(timeout=3)
            assert proc.returncode == 0
        evidence = host.land.read_json(path)
        assert evidence["protocol"] == "inherited-v1"
        changed = {"repo_common": host.land.common_dir(host.origin), "job_id": os.urandom(16).hex()}
        host.land._write_process_hold(lock.fileno(), {**evidence, field: changed[field]})
    with path.open("a+") as lock:
        assert host.land._process_hold_pending(lock)
    assert host.land.read_json(path)[field] == changed[field]


def test_ordinary_startup_does_not_hold_withdrawal_after_staging(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch)
    repo = host.land.Repo(host.main)
    topic = host.branch("staged", 1)
    host.close(topic)
    with (repo.dir / "run.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with repo.queue_lock() as queue_fd:
            result = host.land._timed_command(["git", "-C", str(host.main), "rev-parse", "HEAD"], 5,
                                              lock.fileno(), queue_fd=queue_fd, capture=True)
            assert result.returncode == 0
        original = host.land._spawn_job

        def withdraw_before_launch(*args, **kwargs):
            assert "held back" in host.close(topic, "withdraw")
            return original(*args, **kwargs)

        monkeypatch.setattr(host.land, "_spawn_job", withdraw_before_launch)
        result = host.land._timed_command(["git", "-C", str(host.main), "rev-parse", "HEAD"], 5,
                                          lock.fileno(), capture=True)
        assert result.returncode == 0
    assert not repo.record_path("staged").exists()


@pytest.mark.parametrize("staging", [False, True])
def test_first_lease_creation_interrupted_before_dispatch_is_recoverable(tmp_path, monkeypatch, staging):
    host = Host(tmp_path, monkeypatch)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    path = repo.dir / "run.lock"
    with path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        host.land._arm_process_hold(lock.fileno(), repo.common, staging=staging)
        with host.land._job_lease(lock.fileno(), staging=staging) as lease:
            assert lease.exists()
            # Simulate supervisor loss immediately after the first lease is created,
            # before _start_guarded_job can dispatch or publish a launch record.
    assert not host.land.landing_running(repo)
    assert host.land.run(repo, True) == 0
    assert not path.read_bytes()
    if staging:
        with repo.queue_lock():
            pass
        topic = host.branch("staged", 1)
        host.close(topic)
        original = host.land._spawn_job

        def withdraw_before_launch(*args, **kwargs):
            assert "held back" in host.close(topic, "withdraw")
            return original(*args, **kwargs)

        monkeypatch.setattr(host.land, "_spawn_job", withdraw_before_launch)
    with path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = host.land.git(host.main, "ls-remote", str(host.origin), lock_fd=lock.fileno())
        assert result.returncode == 0


@pytest.mark.parametrize("staging", [False, True])
@pytest.mark.parametrize("boundary", ["before-guard", "between-writes"])
def test_interrupted_dispatch_recovers_without_running_the_job(tmp_path, monkeypatch, staging, boundary):
    host = Host(tmp_path, monkeypatch)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    path = repo.dir / "run.lock"
    ready = tmp_path / "executed"
    command = [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()", str(ready)]
    with path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if boundary == "before-guard":
            # A completed earlier command already owns an established lease.
            prior = host.land.git(host.main, "ls-remote", str(host.origin), lock_fd=lock.fileno())
            assert prior.returncode == 0
        host.land._arm_process_hold(lock.fileno(), repo.common, staging=staging)
        if boundary == "between-writes":
            monkeypatch.chdir(host.main)
            with host.land._job_lease(lock.fileno(), staging=staging) as lease, lease.open("rb") as owner:
                fcntl.flock(owner, fcntl.LOCK_EX)
                def interrupt(*_):
                    raise InterruptedError

                with monkeypatch.context() as crash:
                    crash.setattr(host.land, "_write_process_hold", interrupt)
                    with pytest.raises(InterruptedError):
                        host.land._start_guarded_job(command, lock.fileno(), lock.fileno() if staging else None,
                                                     owner.fileno())
    assert not ready.exists()
    assert host.land.run(repo, True) == 0
    assert not path.read_bytes()
    assert not host.land.landing_running(repo)


@pytest.mark.parametrize("damage", ["no-repo", "no-job", "no-identity", "no-protocol", "bad-lock", "bad-scope",
                                    "duplicate", "extra"])
def test_damaged_preparation_cannot_dispatch(tmp_path, monkeypatch, damage):
    host = Host(tmp_path, monkeypatch)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    path = repo.dir / "run.lock"
    ready = tmp_path / "executed"
    cmd = [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()", str(ready)]
    with path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        host.land._arm_process_hold(lock.fileno(), repo.common)
        evidence = host.land.read_json(path)
        if damage in {"no-repo", "no-identity"}:
            del evidence["repo_common"]
        if damage in {"no-job", "no-identity"}:
            del evidence["job_id"]
        if damage == "no-protocol":
            del evidence["protocol"]
        if damage == "bad-lock":
            evidence["lock"] = "wrong-inode"
        if damage == "bad-scope":
            evidence["staging"] = 0
        assert "boot" not in evidence
        if damage == "extra":
            evidence["extra"] = True
        host.land._write_process_hold(lock.fileno(), evidence)
        if damage == "duplicate":
            path.write_text(path.read_text().replace("{", '{"staging":null,', 1))
        original = path.read_bytes()
        guard = [sys.executable, str(host.scripts / "fleet-land.py"), "_guard", "3", "capture",
                 f"--lock-fd={lock.fileno()}", *cmd]
        result = subprocess.run(guard, cwd=host.main, pass_fds=(lock.fileno(),), capture_output=True, timeout=5)
        assert result.returncode != 0
        assert not ready.exists()
        assert path.read_bytes() == original


@pytest.mark.parametrize("damage", ["boolean", "malformed", "extra", "duplicate"])
def test_damaged_staging_launch_blocks_withdrawal_without_worker_record(tmp_path, monkeypatch, damage):
    host = Host(tmp_path, monkeypatch)
    topic = host.branch("staged", 1)
    host.close(topic)
    repo = host.land.Repo(host.main)
    lease = host.land._job_lease_path(repo.common, staging=True)
    lease.parent.mkdir(parents=True, exist_ok=True)
    launch = lease.with_suffix(".json")
    with lease.open("wb") as owner:
        record = {"repo_common": repo.common, "job_id": os.urandom(16).hex(),
                  "lease": host.land._lock_identity(owner.fileno())}
    if damage == "boolean":
        record["job_id"] = True
    if damage == "malformed":
        record["job_id"] = "invalid"
    if damage == "extra":
        record["extra"] = True
    host.land.write_json(launch, record)
    if damage == "duplicate":
        launch.write_text(launch.read_text().replace("{", '{"job_id":null,', 1))
    with pytest.raises(host.land.Stop, match="staging"):
        host.close(topic, "withdraw")
    assert repo.record_path("staged").exists()


@pytest.mark.parametrize("staging", [False, True])
def test_old_supervisor_uses_current_inherited_lease(tmp_path, monkeypatch, staging):
    host = Host(tmp_path, monkeypatch)
    land = host.land
    repo = land.Repo(host.main)
    legacy = tmp_path / "legacy-guard.py"
    legacy.write_text("raise AssertionError('legacy guard must not run')\n")
    with repo.queue_lock() as queue_fd, (repo.dir / "run.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = land._timed_command(["git", "-C", str(host.main), "rev-parse", "HEAD"], 5,
                                     lock.fileno(), guard_script=legacy, capture=True,
                                     queue_fd=queue_fd if staging else None)
        assert result.returncode == 0
        assert result.stdout.strip() == git(host.main, "rev-parse", "HEAD")
        assert not os.fstat(lock.fileno()).st_size
        lease = land._job_lease_path(repo.common, staging=staging)
        assert lease.exists() and land._read_launch(lease.with_suffix(".json"), repo.common)


@pytest.mark.parametrize("staging", [False, True])
@pytest.mark.parametrize("payload", ["", '{"boot":"old"}', '{"boot":"old","darwin_root":100}'])
def test_unfinished_legacy_record_cannot_hold_a_free_release(tmp_path, monkeypatch, staging, payload):
    host = Host(tmp_path, monkeypatch)
    topic = host.branch("staged", 1)
    host.close(topic)
    land = host.land
    repo = land.Repo(host.main)
    path = repo.dir / "run.lock"
    path.write_text(payload)
    reservation = land._job_lease_path(repo.common, staging=staging).with_suffix(".legacy.json")
    land.write_json(reservation, {"boot": "old", "repo_common": repo.common, "staging": staging,
                                  "state": "pending"})
    assert not land.landing_running(repo)
    with path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert land.landing_running(repo)
        if payload or staging:
            with pytest.raises(land.Stop, match="staging"):
                host.close(topic, "withdraw")
            assert repo.record_path("staged").exists()
    assert "held back" in host.close(topic, "withdraw")
    assert land.run(repo, True) == 0
    assert not path.read_bytes()
    assert repo.last.exists()


@pytest.mark.parametrize("historical", [False, True])
def test_free_inherited_lease_recovers_without_boot_identity(tmp_path, monkeypatch, historical):
    host = Host(tmp_path, monkeypatch)
    land = host.land
    repo = land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    with (repo.dir / "run.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        land._arm_process_hold(lock.fileno(), repo.common)
        hold = land.read_json(repo.dir / "run.lock")
        assert "boot" not in hold
        if historical:
            land._write_process_hold(lock.fileno(), {**hold, "boot": "old metadata"})
        assert not land._process_hold_pending(lock)
        assert not os.fstat(lock.fileno()).st_size


def test_output_failure_during_final_completion_cannot_report_success(tmp_path, monkeypatch):
    import threading
    from types import SimpleNamespace

    host = Host(tmp_path, monkeypatch)
    failure = threading.Event()
    monkeypatch.setattr(host.land, "threading", SimpleNamespace(Event=lambda: failure, Thread=threading.Thread))
    released = host.land._lease_released

    def late_failure(probe):
        # This check runs only after the root exited and both writers finished.
        failure.set()
        return released(probe)

    monkeypatch.setattr(host.land, "_lease_released", late_failure)
    assert host.land._guard_command([sys.executable, "-c", "pass"], 3, True) == 125
    assert failure.is_set()


def test_launcher_cannot_execute_when_the_hold_fsync_fails(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch)
    ready = tmp_path / "executed"
    command = [sys.executable, "-c", 'import sys; open(sys.argv[1], "w").close()', str(ready)]
    with (tmp_path / "run.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        def fail_sync(_fd):
            raise OSError("fixture fsync failure")

        monkeypatch.setattr(os, "fsync", fail_sync)
        with pytest.raises(OSError, match="fixture fsync failure"):
            host.land._timed_command(command, 5, lock.fileno(), cwd=host.main)
    assert not ready.exists()


def test_detached_job_retains_lease_after_original_parent_disappears(tmp_path, monkeypatch):
    """The fork changes checkout, scrubs its environment and redirects both output pipes."""
    host = Host(tmp_path, monkeypatch)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    ready, release = tmp_path / "ready", tmp_path / "release"
    child = """import os, sys
if os.fork(): os._exit(0)
os.setsid()
os.chdir(sys.argv[1])
fd = os.open(os.devnull, os.O_WRONLY)
os.dup2(fd, 1)
os.dup2(fd, 2)
os.close(fd)
os.execve(sys.executable, [sys.executable, '-c', sys.argv[2], *sys.argv[3:]], {})
"""
    descendant = """import os, sys, time
from pathlib import Path
if os.fork(): os._exit(0)
os.setsid()
Path(sys.argv[1]).touch()
for _ in range(300):
    if Path(sys.argv[2]).exists(): break
    time.sleep(0.02)
"""
    command = [sys.executable, "-c", child, str(host.origin), descendant, str(ready), str(release)]
    guard = [sys.executable, str(host.scripts / "fleet-land.py"), "_guard", "5", "capture"]
    with (repo.dir / "run.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        host.land._arm_process_hold(lock.fileno(), repo.common)
        with subprocess.Popen([*guard, f"--lock-fd={lock.fileno()}", *command], cwd=host.main,
                              pass_fds=(lock.fileno(),), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as worker:
            try:
                deadline = time.monotonic() + 3
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert ready.exists()
                other = host.land.Repo(host.origin)
                other.dir.mkdir(parents=True)
                with (other.dir / "run.lock").open("a+") as independent:
                    fcntl.flock(independent, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    result = host.land.git(host.origin, "ls-remote", str(host.origin), lock_fd=independent.fileno())
                    assert result.returncode == 0
                with pytest.raises(subprocess.TimeoutExpired):
                    worker.wait(0.15)
                assert host.land._process_hold_armed(lock.fileno())
            finally:
                release.touch()
            assert worker.wait(5) == 0
        assert not host.land._process_hold_armed(lock.fileno())


def test_recovery_does_not_reuse_full_evidence_for_changed_candidate(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch)
    base = git(host.main, "rev-parse", "HEAD")
    candidate = host.branch("candidate", line=1)
    tested_tip = git(candidate, "rev-parse", "HEAD")
    receipt = host.test_receipt(candidate)
    checker = host.land._lib("test-receipt-check")
    assert checker.scan(host.state, host.main.name, candidate, base, tested_tip, True)[0] == receipt
    changed_tip = host.commit(candidate, "shared.py", "different production behavior\n")
    assert not checker.scan(host.state, host.main.name, candidate, base, changed_tip, True)[0]
