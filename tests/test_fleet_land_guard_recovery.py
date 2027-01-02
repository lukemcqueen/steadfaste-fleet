"""Real inherited locks and interrupted landings in isolated repositories."""
import fcntl
import os
import subprocess
import sys
import time

import pytest

from test_fleet_land import Host, git


@pytest.mark.parametrize("payload", [
    '{"boot":"same-boot"}', '{"boot":"same-boot","darwin_root":8141161}',
    '{"boot":"same-boot","boot":"another-boot"}', '{',
    '{"boot":"same-boot","protocol":"inherited-v1","job_id":"invalid"}',
])
def test_legacy_and_ambiguous_holds_survive_same_boot(tmp_path, monkeypatch, payload):
    land = Host(tmp_path, monkeypatch).land
    monkeypatch.setattr(land, "_boot_identity", lambda: "same-boot")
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
                                    "no-boot", "bad-boot", "duplicate", "extra"])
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
        if damage == "no-boot":
            del evidence["boot"]
        if damage == "bad-boot":
            evidence["boot"] = "invalid"
        if damage == "extra":
            evidence["extra"] = True
        host.land._write_process_hold(lock.fileno(), evidence)
        if damage == "duplicate":
            path.write_text(path.read_text().replace("{", '{"boot":null,', 1))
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


@pytest.mark.parametrize("staging, rewrite, damage", [
    (False, False, None), (True, False, None), (True, True, None), (False, True, None),
    (False, False, "missing"), (False, True, "replaced"), (True, True, "bool-boot"),
    (True, True, "bad-boot"), (True, True, "missing-boot"), (True, True, "missing-reservation"),
    (True, True, "moved-reservation"),
    (True, True, "missing-both"), (True, True, "extra-field"), (True, True, "invalid-hold"),
])
def test_legacy_supervisor_cannot_authorize_same_boot_recovery(tmp_path, monkeypatch, staging, rewrite, damage):
    host = Host(tmp_path, monkeypatch)
    repo = host.land.Repo(host.main)
    repo.dir.mkdir(parents=True)
    path = repo.dir / "run.lock"
    legacy = tmp_path / "legacy-guard.py"
    topic = host.branch("staged", 1)
    host.close(topic)
    # The old Linux launch path passed no lease to the guarded command and
    # published no activation record. Simulate supervisor loss after dispatch.
    legacy.write_text("""import json, os, subprocess, sys
if os.environ.get("FIXTURE_REWRITE"):
    fd = int(sys.argv[4].split("=")[1])
    hold = json.loads(os.pread(fd, 4096, 0))
    os.ftruncate(fd, 0)
    os.write(fd, json.dumps({"boot": hold["boot"], "darwin_root": 100}).encode())
subprocess.Popen(sys.argv[5:], stdin=subprocess.DEVNULL, close_fds=True,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
os._exit(1)
""")
    ready, release = tmp_path / "ready", tmp_path / "release"
    command = [sys.executable, "-c", """import sys, time
from pathlib import Path
Path(sys.argv[1]).touch()
for _ in range(150):
    if Path(sys.argv[2]).exists(): break
    time.sleep(0.02)
""", str(ready), str(release)]
    try:
        if rewrite:
            monkeypatch.setenv("FIXTURE_REWRITE", "1")
        if not staging:
            with path.open("a+") as lock, repo.queue_lock() as queue_fd:
                fcntl.flock(lock, fcntl.LOCK_EX)
                result = host.land._timed_command(["git", "-C", str(host.main), "rev-parse", "HEAD"],
                                                  5, lock.fileno(), queue_fd=queue_fd, capture=True)
                assert result.returncode == 0
        with path.open("a+") as lock, repo.queue_lock() as queue_fd:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with pytest.raises(host.land.Stop, match="landing recovery held"):
                host.land._timed_command(command, 5, lock.fileno(), cwd=host.main, guard_script=legacy,
                                         queue_fd=queue_fd if staging else None)
        deadline = time.monotonic() + 2
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        with path.open("a+") as lock:
            assert host.land._process_hold_pending(lock)
        if damage in {"missing", "replaced"}:
            path.rename(path.with_suffix(".original"))
            if damage == "replaced":
                path.touch()
        elif damage in {"missing-reservation", "moved-reservation", "missing-both", "extra-field", "invalid-hold"}:
            reservation = host.land._legacy_reservation_path(repo.common, staging=True)
            destination = (host.land._legacy_reservation_path(repo.common, staging=False)
                           if damage == "moved-reservation" else reservation.with_suffix(".original"))
            reservation.rename(destination)
            if damage in {"missing-both", "extra-field", "invalid-hold"}:
                hold = host.land.read_json(path)
                if damage == "missing-both":
                    del hold["boot"]
                elif damage == "extra-field":
                    hold["other"] = "unexpected"
                else:
                    hold["boot"] = "invalid"
                host.land.write_json(path, hold)
        elif damage:
            reservation = host.land._job_lease_path(repo.common, staging=True).with_suffix(".legacy.json")
            record = host.land.read_json(reservation)
            if damage == "missing-boot":
                del record["boot"]
            else:
                record["boot"] = True if damage == "bool-boot" else "invalid"
            host.land.write_json(reservation, record)
        assert host.land.landing_running(repo)
        assert host.land.run(repo, True) == 0
        assert not repo.last.exists()
        if staging:
            with pytest.raises(host.land.Stop, match="staging"):
                host.close(topic, "withdraw")
            assert repo.record_path("staged").exists()
        else:
            assert "held back" in host.close(topic, "withdraw")
    finally:
        release.touch()


@pytest.mark.parametrize("current_boot", ["22222222-2222-4222-8222-222222222222", None, "invalid"])
def test_legacy_withdrawal_after_verified_boot_change(tmp_path, monkeypatch, current_boot):
    host = Host(tmp_path, monkeypatch)
    topic = host.branch("staged", 1)
    host.close(topic)
    repo = host.land.Repo(host.main)
    previous = "11111111-1111-4111-8111-111111111111"
    host.land.write_json(repo.dir / "run.lock", {"boot": previous, "darwin_root": 100})
    host.land.write_json(host.land._legacy_reservation_path(repo.common, staging=True),
                         {"boot": previous, "repo_common": repo.common, "staging": True, "state": "pending"})
    monkeypatch.setattr(host.land, "_boot_identity", lambda: current_boot)
    if current_boot and current_boot != "invalid":
        assert "held back" in host.close(topic, "withdraw")
    else:
        with pytest.raises(host.land.Stop, match="staging"):
            host.close(topic, "withdraw")
        assert repo.record_path("staged").exists()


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
