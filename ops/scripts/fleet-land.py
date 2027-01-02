#!/usr/bin/env python3
"""A repository worker publishes, tests and lands finished work from any session.

  fleet-land.py record --repo R --cycle N --task T [--hold REASON]   end_change: "this branch is finished"
  fleet-land.py run --repo R [--if-idle]                             land what is recorded (started by `record`)
  fleet-land.py sweep                                                hourly: start `run` for records nobody landed
  fleet-land.py status --repo R                                      what is recorded, what happened last

ON only where the repo's git config says `fleet.autoland=true`: a push to main may release a product, so each repo
opts in. Everywhere else `record` prints nothing.

RECORD. One file per branch, <state>/land-ready/<slug>-<id>/<branch id>.json, holding the commit the close reviewed.
Later commits and uncommitted files are never landed. A later close replaces it; --hold removes it.

WHO LANDS. Closing a branch starts a worker. The repository lock makes one worker the release owner at a time.
An active coding session on another checkout does not hold the queue. A waiting worker or sweep retries if the
owner exits. The immutable ci/fleet-landing/<sha> branch is published before promotion and never deploys.

RUN. In a detached worktree of origin/main it merges every recorded commit (git's own merge, never edited), checks
that the review receipts cover the result (lib/review-receipt-check.py), runs the tests the result needs once, and
pushes with every hook. Never a force push, never a hook skipped, never another session's worktree touched.
  conflict           that branch is left out and named with its files; its owner merges main and closes again
  tests fail         several branches: each is tried alone, so one bad branch does not hold the others. A branch that
                     fails alone is not tried again until it has a new commit
  commit gone        rebased, amended or deleted after the close: named, and its owner closes again
  pass alone, fail   the first lands, the next is tested on the new main and named when it fails there. Only a
    together         result that was itself tested is pushed
  main moved         start again from the new main, MAX_ROUNDS times
  push refused       recorded with the hook's own text
Then the main checkout: steadfaste-fleet is deployed with fleet-dogfood.sh, another repo is fast-forwarded. A checkout
that is not on main, has changes, or is locked by a session is left alone, and the result says so.

Limits: two changes that merge cleanly and contradict each other are found only by the tests. A crash leaves the
records, so the next run does the work again.
"""
from __future__ import annotations

import argparse
import ctypes
import fcntl
import hashlib
import importlib.util
import json
import os
import queue
import re
import shutil
import selectors
import subprocess
import struct
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAIN = "origin/main"
MAX_ROUNDS = 3
DEFAULT_TTL_S = 3600
# Seconds. A push runs the repo's push hook, which may queue for the deploy slot and then deploy; merge and worktree
# run hooks too. The other git commands touch neither the network nor a hook.
GIT_LIMIT_S = {"fetch": 300, "push": 7200, "merge": 1800, "worktree": 600, "clone": 600, "checkout": 600, "reset": 1800, "ls-remote": 60}
DEPLOY_LIMIT_S = 3600
VERIFY_DEPLOY_LIMIT_S = 120
LANDING_TEST_LIMIT_S = 7200
RECOVERY_PAUSE = "legacy-recovery-pending"
RECOVERY_REFS = "refs/fleet/landing-recovery/"
COMBINED_REVIEW_REF = "refs/fleet/landing-combined-review"
CANDIDATE_BRANCH = "ci/fleet-landing/"
DEPLOY_SNAPSHOT_NAME = re.compile(r"manifest-before-([0-9a-f]{40}|[0-9a-f]{64})-([0-9a-f]{64})\.tsv")
LANDING_JOB_ID = "FLEET_LANDING_JOB_ID"
DEPLOYMENT_MERGE = "FLEET_DEPLOYMENT_MERGE"
GONE = "the commit that was closed is no longer on this branch (rebased, amended or deleted); close it again"
TESTS_FAILED = (1, 11)          # ci-offload: failed, or stopped at the suite's own limit. Anything else says nothing.


class Stop(Exception):
    """This landing ends here; the text is the reason."""


class WorktreeCleanupFailed(Stop):
    """An interrupted landing still owns temporary worktrees."""


def _load_lib(name, path):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _lib(name: str):
    path = HERE / "lib" / f"{name}.py"
    if not path.is_file():          # the receipt checker is read from the checkout, as write-gate.py does
        path = Path.home() / "steadfaste-fleet" / "ops" / "scripts" / "lib" / path.name
    return _load_lib(name, path)


def _pinned_receipt_lib(name, verifier):
    path = verifier / "ops" / "scripts" / "lib" / f"{name}.py"
    dependencies = [path]
    if name == "test-receipt-check":
        dependencies.extend(path.parent / sibling for sibling in ("test-select.py", "always-review-paths.txt"))
    for dependency in dependencies:
        if not dependency.is_file() or dependency.is_symlink():
            raise Stop(f"pinned deployment receipt input is unavailable: {dependency.name}")
    return _load_lib(name, path)


def _forward_output(fd, pending, failed, capture):
    for chunk in iter(pending.get, None):
        if fd is None:
            continue
        try:
            remaining = memoryview(chunk)
            while remaining:
                remaining = remaining[os.write(fd, remaining):]
        except OSError as exc:
            if capture or not isinstance(exc, BrokenPipeError):
                failed.set()
            fd = None  # Continue draining if the consumer disconnected.


def _darwin_proc_info():
    proc_info = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    proc_info.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    proc_info.restype = ctypes.c_int
    return proc_info


def _darwin_process_identity():
    proc_info = _darwin_proc_info()

    def identity(pid):
        # PROC_PIDUNIQIDENTIFIERINFO stores the original parent ID across reparenting.
        data = ctypes.create_string_buffer(56)
        if proc_info(pid, 17, 0, data, len(data)) == len(data):
            return struct.unpack_from("=QQ", data, 16)
        return None

    def same_user(pid):
        # PROC_PIDT_SHORTBSDINFO supplies process ownership without reading its environment.
        data = ctypes.create_string_buffer(64)
        if proc_info(pid, 13, 0, data, len(data)) == len(data):
            return struct.unpack_from("=I", data, 36)[0] == os.geteuid()
        return None

    return identity, same_user


def _darwin_generation_excluded(root_generation, processes):
    """Can every process be excluded from the old job by its original parent?"""
    if (not processes or max(row[0] for row in processes) <= root_generation
            or len({row[0] for row in processes}) != len(processes)):
        return False
    outside = {}
    for generation, parent, version, original_parent_version in sorted(processes):
        if generation == root_generation:
            return False
        if generation > root_generation and (
            parent <= 1 or original_parent_version == 0 or outside.get(parent) != original_parent_version
        ):
            return False
        outside[generation] = version
    return True


def _darwin_pid_snapshot():
    list_pids = ctypes.CDLL("/usr/lib/libproc.dylib").proc_listpids
    list_pids.argtypes = (ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_int)
    list_pids.restype = ctypes.c_int
    hinted = list_pids(1, 0, None, 0)  # PROC_ALL_PIDS, length in bytes
    if hinted <= 0:
        return None
    size = ctypes.sizeof(ctypes.c_int)
    buf = (ctypes.c_int * (hinted // size + 64))()
    received = list_pids(1, 0, buf, ctypes.sizeof(buf))
    if received <= 0 or received >= ctypes.sizeof(buf) or received % size:
        return None
    return [pid for pid in buf[:received // size] if pid > 0]


@contextmanager
def _darwin_birth_witness(proc_info):
    # cat remains alive until its input is closed, including during the identity lookup.
    with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as witness:
        try:
            data = ctypes.create_string_buffer(56)
            if proc_info(witness.pid, 17, 0, data, len(data)) != len(data):
                yield None
            else:
                yield witness.pid, struct.unpack_from("=Q", data, 16)[0]
        finally:
            witness.stdin.close()


def _darwin_fenced_census(proc_info):
    # XNU assigns consecutive generations at fork and retains them at exec.
    # If anything else forked during enumeration, refuse this snapshot.
    with _darwin_birth_witness(proc_info) as first:
        pids = _darwin_pid_snapshot()
        if first is None or not pids or first[0] not in pids or os.getpid() not in pids:
            return None
        data = ctypes.create_string_buffer(56)
        processes = []
        for pid in pids:
            if proc_info(pid, 17, 1, data, len(data)) != len(data):
                return None
            processes.append(struct.unpack_from("=QQii", data, 16))
        with _darwin_birth_witness(proc_info) as last:
            if last is None or last[1] != first[1] + 1:
                return None
            if max(row[0] for row in processes) != first[1]:
                return None
        return processes


def _darwin_job_gone(root_generation):
    try:
        proc_info = _darwin_proc_info()
        for _ in range(3):
            processes = _darwin_fenced_census(proc_info)
            if processes is not None:
                return _darwin_generation_excluded(root_generation, processes)
    except (OSError, AttributeError, subprocess.SubprocessError):
        pass
    return False


def _darwin_job_marker(job_id):
    sysctl = ctypes.CDLL(None).sysctl
    sysctl.argtypes = (ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                       ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t)
    sysctl.restype = ctypes.c_int
    marker = f"{LANDING_JOB_ID}={job_id}".encode()
    data = ctypes.create_string_buffer(os.sysconf("SC_ARG_MAX"))

    def belongs_to_job(pid):
        # KERN_PROCARGS2 provides the environment, when macOS permits inspecting it.
        mib = (ctypes.c_int * 3)(1, 49, pid)
        length = ctypes.c_size_t(len(data))
        if sysctl(mib, 3, data, ctypes.byref(length), None, 0) or length.value < 4:
            return None
        argc, = struct.unpack_from("=i", data, 0)
        _, separator, tail = data.raw[4:length.value].partition(b"\0")
        if not separator or argc < 1:
            return None
        env = tail.lstrip(b"\0").split(b"\0")[argc:]
        values = []
        for value in env:
            if b"=" not in value:
                break
            values.append(value)
        if marker in values:
            return True
        if any(re.fullmatch(rb"FLEET_LANDING_JOB_ID=[0-9a-f]{32}", value) for value in values):
            return "other-job"
        return False if values else None

    return belongs_to_job


def _darwin_launchd_jobs():
    """Return PIDs of positively identified services in our launchd domain."""
    try:
        rows = subprocess.check_output(["/bin/launchctl", "list"], stderr=subprocess.DEVNULL,
                                       text=True, timeout=3).splitlines()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return set()
    pids = set()
    for row in rows:
        fields = row.split(maxsplit=2)
        if len(fields) == 3 and fields[0].isdigit():
            pids.add(int(fields[0]))
    return pids


def _darwin_process_repo(pid):
    """Return the shared Git directory, an empty string outside Git, or None if unreadable."""
    try:
        result = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                                capture_output=True, text=True, timeout=2)
        paths = [line[1:] for line in result.stdout.splitlines() if line.startswith("n/")]
        if result.returncode == 0 and len(paths) == 1 and Path(paths[0]).is_dir():
            return common_dir(paths[0])
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return None


def _live_process(process_tools, pid):
    """Recheck a suspect PID. A signal-zero probe also succeeds for zombies."""
    if not process_tools._probe(pid):
        return False
    fresh = process_tools._proc_table()
    return fresh is None or any(p == pid and not zombie for p, _, _, zombie in fresh)


def _darwin_ambiguous_orphans(rows, lookup, marker, known, related, baseline, live, foreign, unresolved,
                              *, repo_common=""):
    identity, same_user = lookup
    first = min(related)
    orphans = {}
    ambiguous = set()

    def flag(pid, generation):
        ambiguous.add(pid)
        unresolved.add((pid, generation))

    def belongs_to_release(pid):
        # A live process with neither readable identity nor checkout remains
        # unresolved. Recheck after the lookup to discard a vanished PID.
        if not repo_common or any(seen == pid for seen, _ in unresolved):
            return True
        inherited = marker(pid)
        if inherited == "other-job":
            return False
        if inherited is True:
            return True
        other = _darwin_process_repo(pid)
        return (other == repo_common or (other is None and same_user(pid) is not False)) and live(pid)

    for pid, ppid, _, zombie in rows:
        if zombie or (pid not in known and ppid != 1 and pid in baseline):
            continue
        original = identity(pid)
        if original is None:
            if (ppid == 1 and pid not in known and pid not in baseline and same_user(pid) is not False
                    and live(pid) and belongs_to_release(pid)):
                flag(pid, None)
            continue
        uid, parent_uid = original
        if pid in known:
            related.add(uid)
            unresolved.discard((pid, uid))
        elif uid in foreign or parent_uid in foreign:
            foreign.add(uid)
            unresolved.discard((pid, uid))
        elif ppid != 1 and 1 < parent_uid < first:
            # Remember positively foreign launchers while their pre-existing parent is visible.
            foreign.add(uid)
        elif ppid == 1 and uid >= first and (parent_uid == 1 or parent_uid >= first):
            # Darwin can replace the recorded parent with launchd when an
            # already reparented orphan execs. Its own identity is unchanged.
            owner = same_user(pid)
            if owner is True:
                orphans[pid] = original
            elif owner is None and live(pid) and (parent_uid in related or belongs_to_release(pid)):
                flag(pid, uid)
    launchd_jobs = None
    for pid, (uid, parent_uid) in orphans.items():
        inherited = True if parent_uid in related else marker(pid)
        if inherited == "other-job" and identity(pid) == (uid, parent_uid):
            foreign.add(uid)
            unresolved.discard((pid, uid))
            continue
        if inherited is True:
            known.add(pid)
            related.add(uid)
            unresolved.discard((pid, uid))
            continue
        if repo_common and (pid, uid) not in unresolved:
            other = _darwin_process_repo(pid)
            # A detached child can change directories and lose its environment.
            # Keep unknown environments and previously observed lineage fenced.
            if other != repo_common:
                current = identity(pid)
                if current is None:
                    if live(pid):
                        flag(pid, uid)
                    continue
                if current != (uid, parent_uid):
                    continue
                if other is not None:
                    # Keep earlier evidence even if a child moved elsewhere.
                    # A new orphan in an independently resolved checkout does
                    # not acquire a reservation in this repository.
                    foreign.add(uid)
                    continue
        if parent_uid == 1:
            if launchd_jobs is None:
                launchd_jobs = _darwin_launchd_jobs()
            if pid in launchd_jobs and identity(pid) == (uid, parent_uid):
                foreign.add(uid)
                unresolved.discard((pid, uid))
                continue
        flag(pid, uid)
    return ambiguous


class JobNotStarted(Exception):
    """The guarded command was never dispatched."""


def _spawn_job(command, **options):
    try:
        return subprocess.Popen(command, **options)
    except (OSError, subprocess.SubprocessError) as exc:
        raise JobNotStarted(str(exc)) from exc


def _start_guarded_job(command, lock_fd=None):
    options = {"stdin": subprocess.DEVNULL, "start_new_session": True,
               "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    # Only this checkout move can hand off its refresh to the pending pinned deploy.
    # The token expires when the guard clears its hold, including on normal failure.
    env = dict(os.environ)
    env.pop(DEPLOYMENT_MERGE, None)
    if lock_fd is not None and command[2:3] == ["_move-checkout"] and command[4:5] == ["merge"]:
        token = os.urandom(16).hex()
        hold = json.loads(os.pread(lock_fd, 1024, 0))
        hold["deployment_merge"] = token
        _write_process_hold(lock_fd, hold)
        env[DEPLOYMENT_MERGE] = token
    options["env"] = env
    if sys.platform.startswith("linux"):
        # Adopt escaped descendants after their parent exits, even across sessions.
        if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise JobNotStarted("could not enable Fleet job subreaping")
        return _spawn_job(command, **options), None, set()
    if sys.platform != "darwin":
        raise JobNotStarted("Fleet cannot verify detached job ownership on this platform")

    try:
        lookup = _darwin_process_identity()
        job_id = os.urandom(16).hex()
        marker = _darwin_job_marker(job_id)
        reader, writer = os.pipe()
    except OSError as exc:
        raise JobNotStarted(str(exc)) from exc
    env[LANDING_JOB_ID] = job_id
    try:
        # Hold exec until the guard has obtained the child's stable operating-system ID.
        launcher = ("import os,sys\nfd=int(sys.argv[1])\nready=os.read(fd,1)\nos.close(fd)\n"
                    "if not ready: sys.exit(125)\n"
                    "try:\n    os.execvp(sys.argv[2], sys.argv[2:])\n"
                    "except OSError as exc:\n    print(exc, file=sys.stderr)\n    sys.exit(125)\n")
        proc = _spawn_job([sys.executable, "-c", launcher, str(reader), *command],
                          pass_fds=(reader,), **options)
        root = lookup[0](proc.pid)
        if root is None or root[0] <= 1:
            proc.terminate()
            proc.wait(timeout=5)
            raise JobNotStarted("could not establish the Fleet job's original process identity")
        if lock_fd is not None:
            try:
                previous = json.loads(os.pread(lock_fd, 1024, 0))
                _write_process_hold(lock_fd, {**previous, "darwin_root": root[0]})
            except (OSError, KeyError, TypeError, ValueError) as exc:
                # No bytes have gone to the gate pipe. Reap the inert launcher first.
                proc.terminate()
                proc.wait(timeout=5)
                raise JobNotStarted("could not persist the Fleet job's process identity") from exc
        os.write(writer, b"1")
        return proc, (lookup, marker), {root[0]}
    finally:
        os.close(reader)
        os.close(writer)


def _boot_identity():
    try:
        if sys.platform == "darwin":
            return subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
                                           stderr=subprocess.DEVNULL, text=True, timeout=3).strip() or None
        if sys.platform.startswith("linux"):
            return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return None


def _process_hold_armed(lock_fd):
    return lock_fd is not None and os.fstat(lock_fd).st_size > 0


@contextmanager
def _guarded_workspace(lock_fd, *, prefix, directory=None):
    where = Path(tempfile.mkdtemp(prefix=prefix, dir=directory))
    try:
        yield where
    finally:
        if not _process_hold_armed(lock_fd):
            shutil.rmtree(where)


def _arm_process_hold(lock_fd, repo_common=""):
    # Persist before dispatch. A killed guard or descendant with unproven
    # lineage can leave work running, even after every observed PID disappears.
    evidence = {"boot": _boot_identity()}
    if repo_common:
        evidence["repo_common"] = repo_common
    _write_process_hold(lock_fd, evidence)


def _write_process_hold(lock_fd, evidence):
    # Keep the flock inode. This rewrite is only used before the job can execute.
    os.ftruncate(lock_fd, 0)
    os.lseek(lock_fd, 0, os.SEEK_SET)
    data = memoryview((json.dumps(evidence) + "\n").encode())
    while data:
        data = data[os.write(lock_fd, data):]
    os.fsync(lock_fd)


def _clear_process_hold(lock_fd):
    os.ftruncate(lock_fd, 0)
    os.fsync(lock_fd)


def _process_hold_pending(lock):
    lock.seek(0)
    try:
        data = lock.read()
        if not data:
            return False
        fields = json.loads(data, object_pairs_hook=list)
        if not isinstance(fields, list) or not all(isinstance(field, tuple) for field in fields):
            return True
        evidence = dict(fields)
        if len(evidence) != len(fields):
            return True
        recorded_boot = evidence["boot"]
    except (KeyError, TypeError, ValueError):
        return True
    if not isinstance(recorded_boot, str) or not recorded_boot:
        return True
    current_boot = _boot_identity()
    if not current_boot:
        return True
    if current_boot == recorded_boot:
        generation = evidence.get("darwin_root")
        if (sys.platform != "darwin" or type(generation) is not int or generation <= 1
                or not _darwin_job_gone(generation)):
            return True
    # The exclusive lock is held and neither proof can leave an old job running.
    _clear_process_hold(lock.fileno())
    return False


def _linux_children_reaped():
    while True:
        try:
            child, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if child == 0:
            return False


def _job_repo(command, cwd):
    if command[:2] == ["git", "-C"]:
        cwd = command[2]
    elif command[2:3] == ["_move-checkout"]:
        cwd = command[3]
    return common_dir(cwd)


def _guard_command(command, limit, capture, lock_fd=None):
    """Keep the inherited landing lock until the job exits or its process tree stops."""
    def confirmed(status):
        if lock_fd is not None:
            _clear_process_hold(lock_fd)
        return status

    process_tools = _lib("heavy-slot")
    baseline = set()
    if sys.platform == "darwin":
        rows = process_tools._proc_table()
        if rows is None:
            return confirmed(125)
        baseline = {pid for pid, _, _, zombie in rows if not zombie}
    try:
        proc, darwin, related = _start_guarded_job(command, lock_fd)
    except JobNotStarted as exc:
        print(f"fleet-land: guarded job was not started: {exc}", file=sys.stderr)
        return confirmed(125)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"fleet-land: cannot start guarded job: {exc}", file=sys.stderr)
        return 125
    deadline = time.monotonic() + limit
    known = {proc.pid}
    group = proc.pid
    output_failed = threading.Event()
    unresolved_lineage = set()
    foreign = set()
    root_generation = min(related) if darwin is not None else None
    next_census = 0.0
    repo_common = ""
    if darwin is not None:
        if lock_fd is None:
            repo_common = _job_repo(command, os.getcwd())
        else:
            repo_common = json.loads(os.pread(lock_fd, 4096, 0)).get("repo_common", "")

    def ambiguous_orphans(rows):
        # Direct lineage and the inherited job marker take precedence over cwd.
        args = (rows, *darwin, known, related, baseline, lambda pid: _live_process(process_tools, pid),
                foreign, unresolved_lineage)
        return _darwin_ambiguous_orphans(*args, **({"repo_common": repo_common} if repo_common else {}))
    try:
        with selectors.DefaultSelector() as streams, proc.stdout, proc.stderr:
            writers = []
            for stream, fd in ((proc.stdout, sys.stdout.fileno()), (proc.stderr, sys.stderr.fileno())):
                pending = queue.Queue(maxsize=16)
                writer = threading.Thread(target=_forward_output, args=(fd, pending, output_failed, capture), daemon=True)
                writer.start()
                writers.append(writer)
                streams.register(stream, selectors.EVENT_READ, pending)
            while True:
                if output_failed.is_set():
                    raise OSError("Fleet could not forward its subprocess output")
                # Reap first so this census can see an adopted child of the exited root.
                root_status = proc.poll()
                rows = process_tools._proc_table()
                if rows is None:
                    active = True  # A failed process census cannot certify quiescence.
                else:
                    process_tools._remember_descendants(rows, proc.pid, group, known)
                    if darwin is None:
                        known.update(pid for pid, ppid, _, zombie in rows if not zombie and ppid == os.getpid())
                        ambiguous = set()
                    else:
                        ambiguous = ambiguous_orphans(rows)
                    known.intersection_update(pid for pid, _, _, zombie in rows if not zombie)
                    active = bool(known or ambiguous)
                    if root_status is not None and not any(pgid == group and not zombie for _, _, pgid, zombie in rows):
                        group = None
                if (root_status is not None and not known and unresolved_lineage
                        and not streams.get_map() and not any(writer.is_alive() for writer in writers)):
                    if time.monotonic() >= next_census:
                        if root_generation is not None and _darwin_job_gone(root_generation):
                            break
                        next_census = time.monotonic() + 1
                    if not active:
                        raise OSError("Fleet lost an orphan whose lineage was unresolved")
                if (root_status is not None and not active and not streams.get_map()
                        and not any(writer.is_alive() for writer in writers)
                        and (darwin is not None or _linux_children_reaped())):
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(command, limit)
                backpressured = False
                for key, _ in streams.select(min(0.1, left)):
                    if key.data.full():
                        backpressured = True
                        continue
                    data = os.read(key.fd, 65536)
                    if not data:
                        streams.unregister(key.fileobj)
                    key.data.put_nowait(data or None)
                if backpressured:
                    time.sleep(min(0.05, left))
        if output_failed.is_set():
            return confirmed(125)
    except (OSError, subprocess.TimeoutExpired) as exc:
        # TERM gives the deploy a chance to relock. Use the same process tree
        # cleanup as heavy-slot so separately grouped hooks are stopped too.
        for _ in range(2):
            stopped = process_tools._stop_tree(proc.pid, 15, include_root=proc.poll() is None,
                                               group=group, reap=proc.poll, initial_known=known)
            rows = process_tools._proc_table()
            if rows is None:
                continue
            known.intersection_update(pid for pid, _, _, zombie in rows if not zombie)
            if darwin is None:
                known.update(pid for pid, ppid, _, zombie in rows if not zombie and ppid == os.getpid())
                ambiguous = set()
            else:
                ambiguous = ambiguous_orphans(rows)
            if stopped and not known and (darwin is not None or _linux_children_reaped()):
                if not unresolved_lineage:
                    return confirmed(124 if isinstance(exc, subprocess.TimeoutExpired) else 125)
                break
        if unresolved_lineage:
            print("fleet-land: guarded job has unresolved detached process lineage", file=sys.stderr)
        else:
            print("fleet-land: could not confirm the guarded command stopped", file=sys.stderr)
        return 125  # The durable hold survives even if the still-unaccounted-for processes change.
    return confirmed(proc.returncode if proc.returncode >= 0 else 128 - proc.returncode)


def _timed_command(command, limit, lock_fd, *, capture=False, guard_script=None, held_fds=(), **kwargs):
    # The detached guard keeps the worker's locks if the worker dies.
    # The guarded job does not inherit these descriptors.
    guard = [sys.executable, str(guard_script or __file__), "_guard",
             str(limit), "capture" if capture else "stream"]
    if lock_fd is not None:
        if _process_hold_armed(lock_fd):
            raise Stop("landing recovery held until Fleet can establish the previous job has stopped")
        repo_common = _job_repo(command, kwargs.get("cwd") or os.getcwd()) if sys.platform == "darwin" else ""
        _arm_process_hold(lock_fd, repo_common)
        guard.append(f"--lock-fd={lock_fd}")
    streams = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE} if capture else {}
    pass_fds = held_fds if lock_fd is None else (lock_fd, *held_fds)
    try:
        worker = _spawn_job([*guard, *command], stdin=subprocess.DEVNULL, start_new_session=True,
                            pass_fds=pass_fds, text=True, **streams, **kwargs)
    except JobNotStarted as exc:
        if lock_fd is not None:
            _clear_process_hold(lock_fd)
        raise Stop(f"could not start the landing guard: {exc}") from exc
    with worker:
        stdout, stderr = worker.communicate()
    result = subprocess.CompletedProcess(worker.args, worker.returncode, stdout, stderr)
    if _process_hold_armed(lock_fd):
        diagnostic = (result.stderr or "").strip().splitlines()[-1:] if capture else []
        context = f", {diagnostic[0][-240:]}" if diagnostic else ""
        raise Stop(f"landing recovery held after guard exit {result.returncode}{context}")
    return result


def git(repo, *args, lock_fd=None, reflog_action=None, checkout_move=None, limit_s=None, **guard_options) -> subprocess.CompletedProcess:
    """Run Git with deadlines on operations involving network access or hooks."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
    if reflog_action is not None:
        env["GIT_REFLOG_ACTION"] = reflog_action
    cmd, limit = ["git", "-C", str(repo), *args], limit_s or GIT_LIMIT_S.get(args[0])
    if limit is None:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env)
    guarded = cmd
    if checkout_move is not None:
        guarded = [sys.executable, str(guard_options.get("guard_script") or __file__),
                   "_move-checkout", str(repo), args[0], args[-1], json.dumps(checkout_move)]
    result = _timed_command(guarded, limit, lock_fd, capture=True, env=env, **guard_options)
    if result.returncode == 124:
        return subprocess.CompletedProcess(cmd, 124, "", f"stopped after {limit} s without an end")
    return subprocess.CompletedProcess(cmd, result.returncode, result.stdout, result.stderr)


def out(repo, *args, lock_fd=None, **guard_options) -> str:
    r = git(repo, *args, lock_fd=lock_fd, **guard_options)
    if r.returncode != 0:
        raise Stop(f"git {' '.join(args[:3])}: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout.strip()


def deployment_command(command, cwd, limit, lock_fd=None, **guard_options):
    """Run with live logs and a deadline that survives the landing worker."""
    rc = _timed_command(command, limit, lock_fd, cwd=cwd, **guard_options).returncode
    if rc == 124:
        raise subprocess.TimeoutExpired(command, limit)
    return rc


def is_ancestor(repo, old, new, *, strict=False) -> bool:
    result = git(repo, "merge-base", "--is-ancestor", old, new)
    if strict and result.returncode not in (0, 1):
        raise Stop(f"could not check ancestry of {old} and {new}: {result.stderr.strip()}")
    return result.returncode == 0


def state_dir() -> Path:
    return Path(os.environ.get("STEADFASTE_STATE_DIR") or Path.home() / ".steadfaste-fleet" / "state")


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def common_dir(repo) -> str:
    r = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return os.path.realpath(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else ""


class Repo:
    def __init__(self, path, *, slug=None):
        self.path = Path(path).resolve()
        self.common = common_dir(self.path)
        if not self.common:
            raise Stop(f"{path} is not a git checkout")
        self.main = Path(self.common).parent if Path(self.common).name == ".git" else Path(self.common)
        self.slug = slug or _lib("review-receipt-check").repo_slug(self.path)
        self.dir = state_dir() / "land-ready" / f"{self.slug}-{hashlib.sha256(self.common.encode()).hexdigest()[:8]}"
        self.last = self.dir / "last.json"
        self.in_flight = self.dir / "pushing.json"
        self.unresolved_maps = self.dir / "unresolved-deploy-maps.json"
        self.pending_deployment = self.dir / "pending-deployment.json"
        self.pending_combined_review = self.dir / "combined-review.json"
        self.published_candidate = self.dir / "published-candidate.json"
        self.log = self.dir / "land.log"

    def enabled(self) -> bool:
        return git(self.path, "config", "--type=bool", "--get", "fleet.autoland").stdout.strip() == "true"

    def recovery_paused(self) -> bool:
        return git(self.main, "config", "--local", "--get", "fleet.autoland").stdout.strip() == RECOVERY_PAUSE

    def record_path(self, branch: str) -> Path:
        return self.dir / f"branch-{hashlib.sha256(branch.encode()).hexdigest()[:16]}.json"

    @contextmanager
    def queue_lock(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / "queue.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield lock.fileno()

    def remove_record(self, record):
        path = self.record_path(record["branch"])
        with self.queue_lock():
            if read_json(path) == record:
                path.unlink(missing_ok=True)

    def records(self, *, prune_base=None, prune_records=None, include_landed=False) -> list:
        """Return queued work, pruning only records covered by the remote observation."""
        return self._read(prune_base=prune_base, prune_records=prune_records, include_landed=include_landed)[0]

    def raw_records(self):
        return [record for path in self.dir.glob("branch-*.json") if (record := read_json(path)).get("tip")]

    def gone(self) -> list:
        """Records whose commit left its source branch."""
        return self._read()[1]

    def _read(self, *, prune_base=None, prune_records=None, include_landed=False) -> tuple:
        found, gone = [], []
        for rec in self.raw_records():
            tip = rec["tip"]
            branch = f"refs/heads/{rec['branch']}"
            try:
                if not include_landed and is_ancestor(self.main, tip, prune_base or MAIN, strict=True):
                    if prune_base and (prune_records is None or prune_records.get(rec["branch"]) == rec):
                        self.remove_record(rec)
                    continue
                exists = git(self.main, "show-ref", "--verify", "--quiet", branch)
                if exists.returncode == 1:
                    gone.append(rec)
                elif exists.returncode == 0:
                    target = found if is_ancestor(self.main, tip, branch, strict=True) else gone
                    target.append(rec)
                else:
                    raise Stop(f"git show-ref returned {exists.returncode}: {exists.stderr.strip()}")
            except Stop as exc:
                print(f"fleet-land: retaining {branch} ({tip[:9]}): {exc}", file=sys.stderr)
        return sorted(found, key=lambda r: r.get("at", 0)), gone

    def close_record_ready(self, record: dict, locks: list) -> bool:
        """Admit delegated work only after its exact receipt is written and the owner unlocks."""
        checkout = record.get("pending_close")
        if not checkout:
            return True
        if any(lock.get("repo_path") == checkout for lock in locks):
            return False
        tip = record["tip"]
        receipt_path = state_dir() / f".reviewed-{self.slug}-{tip}.json"
        try:
            with receipt_path.open() as stream:
                receipt = json.load(stream)
                return (receipt["verdict"] == "CLEAN" and receipt["tip_sha"] == tip
                        and str(receipt["cycle_id"]) == record["cycle"]
                        and os.fstat(stream.fileno()).st_mtime >= record["at"])
        except (KeyError, OSError, TypeError, ValueError):
            return False

    def other_locks(self) -> list:
        """Live governance locks on any checkout of this repo."""
        live = []
        for path in state_dir().glob(".governance-*.json"):
            lock = read_json(path)
            where = lock.get("repo_path")
            if not where or common_dir(where) != self.common:
                continue
            try:
                said = str(lock.get("heartbeat_at") or lock["started_at"])
                beat = datetime.fromisoformat(said.replace("Z", "+00:00"))
                beat = (beat if beat.tzinfo else beat.replace(tzinfo=timezone.utc)).timestamp()
            except (KeyError, ValueError):
                beat = path.stat().st_mtime if path.exists() else 0
            if time.time() - beat <= float(lock.get("ttl_seconds") or DEFAULT_TTL_S):
                live.append(lock)
        return live


def kst(ts: float) -> str:
    return datetime.fromtimestamp(ts + 9 * 3600, timezone.utc).strftime("%m-%d %H:%M KST")


def names(records) -> str:
    return ", ".join(f"{r['branch']} ({r['tip'][:9]})" for r in records)


# ── record ────────────────────────────────────────────────────────────

def start_run(repo: Repo, *flags) -> None:
    repo.dir.mkdir(parents=True, exist_ok=True)
    with repo.log.open("a") as log:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "run", "--repo", str(repo.main), *flags],
                         cwd=str(repo.main), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)


def record(repo: Repo, cycle: str, task: str, hold: str, expect_tip: str = "", queue_only: bool = False, expect_ref: str = "") -> str:
    paused = repo.recovery_paused()
    if not hold and not repo.enabled() and not paused:
        return ""
    ref = git(repo.path, "symbolic-ref", "--quiet", "HEAD").stdout.strip()
    if expect_ref and ref != expect_ref:
        raise Stop("reviewed source branch no longer matches the checkout")
    if not ref.startswith("refs/heads/") or ref.startswith("refs/heads/ci/"):
        return "not recorded for landing: select a named source branch outside ci/"
    branch = ref.removeprefix("refs/heads/")
    path = repo.record_path(branch)
    tip = out(repo.path, "rev-parse", "HEAD")
    if expect_tip and (tip != expect_tip or out(repo.path, "rev-parse", ref) != tip):
        raise Stop("reviewed tip no longer matches the source branch")
    with repo.queue_lock():
        reservation = read_json(repo.in_flight)
        reserved = next((entry for entry in reservation.get("candidates", ()) if entry.get("branch") == branch), None)
        has_reservation = reserved is not None or branch in reservation.get("branches", ())
        if has_reservation and (not reserved or reserved.get("tip") == tip):
            return f"{branch} already has a promotion reserved; waiting for its remote result"
        if hold:
            if not path.is_file() and is_ancestor(repo.path, tip, MAIN):
                return f"{branch} is already on tracked main; a hold cannot withdraw it"
            if not has_reservation or (reserved and read_json(path).get("tip") != reserved.get("tip")):
                path.unlink(missing_ok=True)
            if expect_tip:
                return f"held {tip}"
            return f"{branch} is held back ({hold}): it lands after a later close without `Hold landing:`"
        observed_main = git(repo.path, "rev-parse", "--verify", MAIN).stdout.strip()
        queued = read_json(path)
        if (queue_only or queued.get("tip") != tip or queued.get("cycle") != cycle
                or not queued.get("pending_close")):
            queued = {"branch": branch, "tip": tip, "cycle": cycle, "task": task,
                      "repo": str(repo.main), "observed_main": observed_main, "at": time.time()}
            if queue_only:
                queued["pending_close"] = str(repo.path)
            write_json(path, queued)
    if queue_only:
        return f"queued {tip}"
    if not repo.close_record_ready(queued, repo.other_locks()):
        return f"queued {tip}; waiting for completed close"
    if has_reservation:
        return f"queued {tip}; the release worker will pick it up after the reserved push"
    status = f"python3 {Path(__file__).resolve()} status --repo {repo.main}"
    try:
        start_run(repo)
    except OSError as exc:
        if not expect_tip:
            raise
        return f"queued {tip}; worker startup failed: {exc}"
    if expect_tip:
        return f"started {tip}"
    return (f"{branch} at {tip[:9]} is queued. The repository release worker publishes and tests ready commits "
            f"in the background. Status: {status}")



def recorded_failure(record, failed, failed_since, fallback):
    tip = record["tip"]
    if record.get("at", 0) > failed_since.get(tip, fallback):
        return None
    return failed.get(tip)


# ── run ────────────────────────────────────────────────────────────

class Landing:
    def __init__(self, repo: Repo, lock_fd=None):
        self.repo = repo
        self.lock_fd = lock_fd
        self.recovery_guard = {}
        self.supervisor_tip = None
        self.supervisor_dir = None
        self.checkout_worker = None
        self.checkout_guard_script = None
        self.previous = read_json(repo.last)
        saved = read_json(repo.pending_deployment)
        if saved:
            self.previous["deployment"] = saved
        self.main_floor = self.previous.get("main_floor") or self.previous.get("ordinary_floor")
        self.fetched_tip = None
        self.fetched_records = {}
        self.failed = self.previous.get("failed") or {}
        self.failed_since = self.previous.get("failed_since") or {}
        self.failed_fallback = self.previous.get("at", 0)
        self.result = {"landed": [], "left_out": {}, "notes": []}
        self.pushed = ""
        self.ordinary_promotion = False

    def say(self, text: str) -> None:
        print(f"[{kst(time.time())}] {text}", flush=True)

    def deployment_pending(self) -> bool:
        deployment = self.result.get("deployment") or self.previous.get("deployment") or {}
        return not self.ordinary_promotion and deployment.get("status") in {"pending", "superseded"}

    def left_out(self, rec: dict, why: str) -> None:
        self.say(f"left out {rec['branch']}: {why}")
        self.result["left_out"][rec["branch"]] = why

    def failure_for(self, record):
        return recorded_failure(record, self.failed, self.failed_since, self.failed_fallback)

    def fail(self, record, why):
        tip = record["tip"]
        self.failed[tip] = why
        self.failed_since[tip] = time.time()
        self.left_out(record, why)

    def save(self, *, prune=True) -> None:
        if prune:
            if self.fetched_tip:
                self.repo.records(prune_base=self.fetched_tip, prune_records=self.fetched_records)
            self.failed = {r["tip"]: why for r in self.repo.raw_records() if (why := self.failure_for(r))}
            self.failed_since = {t: self.failed_since.get(t, self.failed_fallback) for t in self.failed}
        deployment = self.result.get("deployment")
        if deployment:
            write_json(self.repo.pending_deployment, deployment)
            self.save_deployment(deployment)
        recorded = dict(self.result)
        if self.main_floor:
            recorded["main_floor"] = self.main_floor
        if not deployment and self.previous.get("deployment"):
            recorded["deployment"] = self.previous["deployment"]
        write_json(self.repo.last, {**recorded, "failed": self.failed, "failed_since": self.failed_since,
                                    "main": self.pushed or self.previous.get("main", ""), "repo": str(self.repo.main), "at": time.time()})
        if deployment and deployment["status"] == "verified":
            self.repo.pending_deployment.unlink(missing_ok=True)

    def save_deployment(self, deployment):
        write_json(self.repo.dir / f"deployment-{deployment['tip']}.json",
                   {**deployment, "log": str(self.repo.log), "at": time.time()})

    @staticmethod
    def deployment_manifests(deployment):
        snapshots = deployment.get("previous_manifests")
        return snapshots if snapshots is not None else (
            [deployment["previous_manifest"]] if deployment.get("previous_manifest") else [])

    def push_snapshot(self, push):
        snapshot = push.get("previous_manifest")
        if isinstance(snapshot, str) and snapshot:
            if self.repo.main == Path.home().resolve() / "steadfaste-fleet":
                parsed = DEPLOY_SNAPSHOT_NAME.fullmatch(Path(snapshot).name)
                if not parsed or parsed[1] != push.get("tip"):
                    raise Stop("the Fleet push snapshot has no recorded checksum for its exact tip")
            self.snapshot_checksum(snapshot)
            return snapshot
        if self.repo.main == Path.home().resolve() / "steadfaste-fleet":
            raise Stop("cannot reconcile a Fleet push without its deployment map snapshot")
        return None

    def keep_unresolved_deploy_map(self, push):
        snapshot = self.push_snapshot(push)
        if not snapshot:
            return
        unresolved = read_json(self.repo.unresolved_maps)
        snapshots = self.deployment_manifests(unresolved)
        restore_base = push.get("base")
        same_base = restore_base == (unresolved.get("restore_base") or unresolved.get("base"))
        rollback_map = self.recovery_snapshot(unresolved) if same_base else snapshot
        if not rollback_map:
            raise Stop("cannot identify the original rollback deployment map")
        rollback_digest = self.snapshot_checksum(rollback_map, unresolved.get("rollback_digest") if same_base else None)
        updated = {"repo": str(self.repo.main), "base": unresolved.get("base") or restore_base,
                   "restore_base": restore_base, "rollback_manifest": rollback_map,
                   "rollback_digest": rollback_digest,
                   "attempt_id": push.get("attempt_id") or os.urandom(16).hex(),
                   "rejected_tip": push.get("tip") or unresolved.get("rejected_tip"),
                   "previous_manifests": list(dict.fromkeys([*snapshots, snapshot]))}
        for key in ("checkout_update", "previous_checkout_update"):
            if move := push.get(key) or unresolved.get(key):
                updated[key] = move
        write_json(self.repo.unresolved_maps, updated)

    def recovery_snapshot(self, unresolved):
        # Older journals named just one pre-push snapshot. More than one
        # historical map cannot identify the rollback map by position.
        if "rollback_manifest" in unresolved:
            return unresolved["rollback_manifest"]
        snapshots = self.deployment_manifests(unresolved)
        return snapshots[0] if len(snapshots) == 1 else None

    def matches_recovery(self, prior, unresolved):
        return (prior.get("attempt_id") and prior.get("attempt_id") == unresolved.get("attempt_id") and
                prior.get("restore_base") and
                prior.get("restore_base") == (unresolved.get("restore_base") or unresolved.get("base")) and
                prior.get("rejected_tip") == unresolved.get("rejected_tip") and
                prior.get("rollback_manifest") == self.recovery_snapshot(unresolved) and
                prior.get("rollback_digest") == unresolved.get("rollback_digest"))

    def resumes_recovery(self, prior, unresolved):
        return prior.get("status") in {"pending", "superseded"} and self.matches_recovery(prior, unresolved)

    def finish_verified_recovery(self, deployment, unresolved):
        if deployment.get("status") != "verified" or not self.matches_recovery(deployment, unresolved):
            raise Stop("the verified recovery does not match the unresolved deployment journal")
        if self.fetch() != deployment["tip"]:
            return False
        self.snapshot_checksum(deployment["rollback_manifest"], deployment["rollback_digest"], require_recorded=True)
        if self.repo.recovery_paused():
            out(self.repo.main, "config", "--local", "fleet.autoland", "true")
        self.repo.unresolved_maps.unlink(missing_ok=True)
        deployment.pop("legacy_restore_incomplete", None)
        return True

    def verified_deployment_gap(self, previous, base, tip=None):
        verified = previous.get("tip") if previous.get("status") == "verified" else None
        if not verified or verified in (base, tip):
            return None
        if not is_ancestor(self.repo.main, verified, base, strict=True):
            raise Stop(f"previously verified deployment {verified[:9]} is outside current history; reconcile before deploying")
        return verified

    def verify_previous_deployment_before_push(self, base, tip, merged):
        earlier = self.result.get("deployment") or self.previous.get("deployment") or {}
        if earlier.get("status") != "verified":
            return
        verified_at = earlier.get("verified_at")
        if (earlier.get("tip") == tip and verified_at
                and all(r.get("observed_main") == base and r.get("at", 0) > verified_at for r in merged)):
            # The exact previously verified tip was reclosed after verification
            # against this same remote base. A retained pre-rewind close is insufficient.
            return
        self.verified_deployment_gap(earlier, base)

    def rewound_receipt_base(self, earlier, boundary):
        """Recover an older unverified range independently of a discarded tip."""
        if earlier.get("status") != "rewound":
            return None
        verify_base = earlier.get("verify_base")
        if earlier.get("earlier_receipt_pending"):
            return verify_base or earlier.get("base")
        if verify_base and (earlier.get("restore_base") or (
            verify_base != boundary and is_ancestor(self.repo.main, verify_base, boundary, strict=True)
        )):
            return verify_base
        return None

    def plan_deployment(self, base, tip, remote_tip, previous_manifest=None, *, restoring=False):
        earlier = self.result.get("deployment") or self.previous.get("deployment") or {}
        # A newly accepted push may have run deployment hooks again, even at the same commit.
        deployment = {"status": "pending" if remote_tip == tip else "superseded", "base": base, "tip": tip}
        if remote_tip != tip:
            deployment.update(superseded_by=remote_tip, external_successor=True)
        unresolved = read_json(self.repo.unresolved_maps)
        snapshots = self.deployment_manifests(earlier).copy() if earlier.get("status") == "rewound" else []
        previously_pending = earlier.get("status") in {"pending", "superseded"}
        if not restoring and (verified_gap := self.verified_deployment_gap(earlier, base, tip)):
            deployment.update(base=verified_gap, external_successor=True, earlier_receipt_pending=True)
        if previously_pending and earlier.get("base"):
            deployment["verify_base"] = earlier.get("verify_base") or earlier["base"]
            snapshots.extend(self.deployment_manifests(earlier))
            if earlier.get("earlier_receipt_pending"):
                deployment["earlier_receipt_pending"] = True
            if earlier.get("external_successor"):
                # Keep the unresolved range through both receipt checks and deployment verification.
                deployment.update(base=earlier["base"], external_successor=True)
            elif earlier.get("tip") and earlier["tip"] not in (base, tip):
                deployment.update(base=earlier["tip"], external_successor=True)
        if not restoring and (rewound_base := self.rewound_receipt_base(earlier, base)):
            deployment.update(base=out(self.repo.main, "merge-base", base, rewound_base),
                              earlier_receipt_pending=True)
            if earlier.get("external_successor"):
                deployment["external_successor"] = True
        if unresolved or (previously_pending and earlier.get("carried_rejection")):
            deployment["carried_rejection"] = True
        unresolved_base = unresolved.get("base")
        if unresolved_base and not (
            is_ancestor(self.repo.main, deployment["base"], unresolved_base, strict=True)
            and is_ancestor(self.repo.main, unresolved_base, tip, strict=True)
        ):
            # The newer push receipt cannot cover an advance after the rejected push.
            deployment.update(base=unresolved_base, external_successor=True)
            verify_base = deployment.get("verify_base")
            if verify_base and is_ancestor(self.repo.main, unresolved_base, verify_base, strict=True):
                del deployment["verify_base"]
        snapshots.extend(self.deployment_manifests(unresolved))
        if previous_manifest:
            snapshots.append(previous_manifest)
        if snapshots:
            deployment["previous_manifests"] = list(dict.fromkeys(snapshots))
        return deployment

    def begin_deployment(self, base, tip, remote_tip, previous_manifest=None, *, restoring=False):
        deployment = self.plan_deployment(base, tip, remote_tip, previous_manifest, restoring=restoring)
        earlier = self.result.get("deployment") or self.previous.get("deployment") or {}
        if earlier.get("status") == "pending" and earlier.get("tip") not in (None, tip):
            self.save_deployment({**earlier, "status": "superseded", "superseded_by": tip})
        self.result["deployment"] = deployment

    def deployment_review_base(self, deployment):
        base = deployment["base"]
        if (earlier := deployment.get("verify_base")) and earlier != base:
            return out(self.repo.main, "merge-base", earlier, base)
        return base

    def review_gap(self, base, tip):
        """Tell close which additional range this worker would require for promotion."""
        if not self.is_fleet() or not self.repo.enabled() or base == tip:
            return ""
        if (out(self.repo.path, "rev-parse", "HEAD") != tip or
                out(self.repo.main, "rev-parse", MAIN) != base):
            return ""  # A branch behind main needs a separate combined candidate.
        if self.repo.in_flight.exists() or self.repo.unresolved_maps.exists() or self.deployment_pending():
            raise Stop("deployment recovery is pending; cannot determine the next deployment range")
        review_base = self.deployment_review_base(self.plan_deployment(base, tip, tip))
        if review_base == base:
            return ""
        if not is_ancestor(self.repo.main, review_base, base, strict=True):
            raise Stop("deployment review base is outside the published history")
        policy = _pinned_receipt_lib("test-receipt-check", self.repo.path)
        return review_base if policy.touches_always_review(self.repo.path, review_base, tip) else ""

    def snapshot_deploy_manifest(self, tip):
        default = Path.home() / ".steadfaste-fleet"
        deploy_home = Path(os.environ.get("FLEET_DEPLOY_HOME") or default)
        current = deploy_home / "deploy-manifest.tsv"
        try:
            try:
                content = current.read_bytes()
            except FileNotFoundError:
                content = b"# No deployed map before this push.\n"
            checksum = hashlib.sha256(content).hexdigest()
            snapshot = self.repo.dir / f"manifest-before-{tip}-{checksum}.tsv"
            if not snapshot.is_file():
                temp = snapshot.with_suffix(".tmp")
                temp.write_bytes(content)
                temp.replace(snapshot)
            self.snapshot_checksum(snapshot, checksum)
        except OSError as exc:
            raise Stop(f"could not record the deployed map before pushing: {exc}") from exc
        return str(snapshot)

    @staticmethod
    def snapshot_checksum(snapshot, expected=None, *, require_recorded=False):
        path = Path(snapshot)
        if path.is_symlink() or not path.is_file():
            raise Stop("the deployment map snapshot is not a regular file")
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise Stop(f"cannot read the deployment map snapshot ({exc})") from exc
        parsed = DEPLOY_SNAPSHOT_NAME.fullmatch(path.name)
        if not parsed and (path.name.startswith("manifest-before-") or (require_recorded and not expected)):
            raise Stop("the rollback deployment map has no valid recorded checksum")
        recorded = parsed[2] if parsed else None
        if (recorded and digest != recorded) or (expected and digest != expected):
            raise Stop("the deployment map snapshot does not match its recorded checksum")
        return digest

    def fetch(self, **guard_options) -> str:
        tracking = "refs/remotes/origin/main"
        observed = f"refs/fleet/observed-main/{os.urandom(12).hex()}"
        self.fetched_tip = None
        queued = {record["branch"]: record for record in self.repo.raw_records()}
        try:
            out(self.repo.main, "fetch", "-q", "origin", f"+refs/heads/main:{tracking}",
                f"+refs/heads/main:{observed}", lock_fd=self.lock_fd, **(guard_options or self.recovery_guard))
            tip = out(self.repo.main, "rev-parse", observed)
        finally:
            git(self.repo.main, "update-ref", "-d", observed, lock_fd=self.lock_fd)
        self.observe_main(tip)
        self.fetched_tip = tip
        self.fetched_records = queued
        return tip

    def reviewed_candidates(self, records, base):
        """Check each receipt against the candidate's branch point at this remote tip."""
        rrc = _lib("review-receipt-check")
        ready = []
        locks = self.repo.other_locks() if any(rec.get("pending_close") for rec in records) else []
        for rec in records:
            if not self.repo.close_record_ready(rec, locks):
                self.left_out(rec, "waiting for completed close")
                continue
            branch_base = out(self.repo.main, "merge-base", base, rec["tip"])
            if branch_base == rec["tip"]:
                continue
            if rrc.scan_covering(state_dir(), self.repo.slug, rec["tip"], branch_base, repo=self.repo.main)[0]:
                ready.append(rec)
            else:
                self.left_out(rec, "no clean review receipt covers it; close the cycle again")
        return ready

    def candidates(self) -> list:
        """Recorded work that is reviewed and has not failed alone already."""
        records = []
        for rec in self.repo.records(include_landed=True):
            if why := self.failure_for(rec):
                self.left_out(rec, why)
            else:
                records.append(rec)
        return self.reviewed_candidates(records, self.fetched_tip or MAIN)

    def merge(self, tree: Path, records: list) -> list:
        merged = []
        for rec in records:
            before = out(tree, "rev-parse", "HEAD")
            r = git(tree, "merge", "-m", f"Merge {rec['branch']} (cycle {rec['cycle']})", rec["tip"],
                    lock_fd=self.lock_fd, **self.recovery_guard)
            if r.returncode == 0:
                merged.append(rec)
                self.result["left_out"].pop(rec["branch"], None)
                continue
            files = git(tree, "diff", "--name-only", "--diff-filter=U").stdout.split()
            aborted = git(tree, "merge", "--abort", lock_fd=self.lock_fd, **self.recovery_guard)
            if aborted.returncode or out(tree, "rev-parse", "HEAD") != before or out(tree, "status", "--porcelain"):
                raise Stop(f"could not restore the landing checkout after merging {rec['branch']}")
            why = f"conflicts in {', '.join(files)}" if files else (r.stderr or r.stdout).strip()[-400:]
            self.left_out(rec, f"{why}. Merge {MAIN} into it, then close again")
        return merged

    def is_fleet(self):
        return self.repo.main == Path.home().resolve() / "steadfaste-fleet"

    def hosted_ci(self, tree):
        # Fleet's local deployment checker needs a locally verifiable test receipt.
        return not self.is_fleet() and (tree / ".github/workflows/ci-self-hosted.yml").is_file()

    def publish_candidate(self, tree, base, tip, merged):
        head = out(tree, "rev-parse", "HEAD")
        if head != tip or out(tree, "status", "--porcelain"):
            raise Stop(f"could not publish the exact landing candidate {tip[:9]}")
        suffix = ""
        if self.hosted_ci(tree):
            policy = _lib("test-receipt-check")
            if self.needs_full_tests(tree, base, policy.touches_always_review(tree, base, tip)):
                suffix = ".full"
        branch = CANDIDATE_BRANCH + tip + suffix
        ref = "refs/heads/" + branch
        observed = out(tree, "ls-remote", "--refs", "origin", ref, lock_fd=self.lock_fd, **self.recovery_guard)
        with self.repo.queue_lock() as queue_fd:
            self.check_candidate_queue(base, tip, merged, "before publishing")
            if not observed:
                # Serialize staging with holds. Bound the time a slow remote can occupy the queue.
                result = git(tree, "push", "origin", f"{tip}:{ref}", f"--force-with-lease={ref}:",
                             lock_fd=self.lock_fd, limit_s=60, held_fds=(queue_fd,), **self.recovery_guard)
        if not observed:
            # A race may have created the same ref. The actual remote commit is the authority.
            observed = out(tree, "ls-remote", "--refs", "origin", ref, lock_fd=self.lock_fd, **self.recovery_guard)
            if not observed and result.returncode:
                raise Stop(f"could not publish {branch}: {(result.stderr or result.stdout).strip()[-800:]}")
        if observed.split() != [tip, ref]:
            raise Stop(f"could not verify published candidate {branch} at {tip}")
        self.result["candidate"] = {"branch": branch, "tip": tip}
        write_json(self.repo.published_candidate, self.result["candidate"])
        self.say(f"published {branch} at {tip[:9]}")

    def needs_full_tests(self, tree, base, require_full=False, *, policy=None):
        if require_full:
            return True
        selector = Path(policy.__file__).with_name("test-select.py") if policy else HERE / "lib/test-select.py"
        sel = _timed_command([sys.executable, str(selector), "--repo", str(tree), "--base", base],
                             30, self.lock_fd, cwd=tree, capture=True, **self.recovery_guard)
        if sel.returncode not in (0, 3):
            raise Stop(f"could not select landing tests (exit {sel.returncode}): {sel.stderr.strip()[-400:]}")
        return sel.returncode == 3

    def tests(self, tree: Path, base: str, require_full=False) -> str:
        """Reuse coverage or run only the tests selected for the exact candidate."""
        fleet = self.is_fleet()
        trc = _pinned_receipt_lib("test-receipt-check", tree) if fleet else _lib("test-receipt-check")
        tip = out(tree, "rev-parse", "HEAD")
        full = self.needs_full_tests(tree, base, require_full or trc.touches_always_review(tree, base, tip),
                                     policy=trc if fleet else None)
        self.tested_full_required = full
        if trc.scan(state_dir(), self.repo.slug, tree, base, tip, full)[0]:
            self.say("tests: a receipt covers this result already")
            return ""
        on_ci = full and self.hosted_ci(tree)
        cmd = ["bash", str(HERE / "ci-offload.sh"), "--full", "--landing"] if on_ci else \
              ["bash", str(HERE / "fleet-test.sh"), *(["--full", "--alone"] if full else [])]
        if not on_ci:
            cmd.extend(("--base", base))
        self.say(f"tests: {'full' if full else 'targeted'} run {'on the CI box' if on_ci else 'on this host'}")
        rc = _timed_command(cmd, LANDING_TEST_LIMIT_S, self.lock_fd, cwd=tree, **self.recovery_guard).returncode
        if rc == 0:
            # Hosted success already binds a completed test run with positive counts to the exact
            # staged SHA. Local success runs in the pinned tree and is followed by the clean-HEAD
            # check in attempt. A receipt is needed when tracking moved, and for Fleet deployment.
            tracking_moved = not on_ci and base != out(tree, "rev-parse", MAIN)
            if (fleet or tracking_moved) and not trc.scan(state_dir(), self.repo.slug, tree, base, tip, full)[0]:
                raise Stop(f"tests finished without a receipt for the required landing range {base}..{tip}")
            return ""
        if rc in (TESTS_FAILED if on_ci else (1,)):
            return f"the tests fail on it together with main (log: {self.repo.log})"
        raise Stop(f"the tests gave no answer (exit {rc}); tried again at the next close or hourly check")

    def finish_worktree_cleanup(self, **guard_options):
        journal = self.repo.dir / "worktree-cleanup.json"
        if not journal.exists():
            return
        record = read_json(journal)
        root = record.get("root")
        if not isinstance(root, str) or not root:
            raise WorktreeCleanupFailed("temporary worktree cleanup record is unreadable")
        where = Path(root)
        if (not where.is_absolute() or where.parent != Path(tempfile.gettempdir()).resolve()
                or not where.name.startswith(("fleet-land.", "fleet-land-deploy."))
                or where.is_symlink() or record.get("repo") != str(self.repo.main)):
            raise WorktreeCleanupFailed(f"cannot identify the temporary landing workspace at {root}")
        listing = git(self.repo.main, "worktree", "list", "--porcelain", "-z",
                      lock_fd=self.lock_fd, **guard_options)
        if listing.returncode != 0:
            raise WorktreeCleanupFailed(f"could not read landing worktree registrations: {listing.stderr.strip()[-400:]}")
        worktrees = [Path(entry.removeprefix("worktree ")) for entry in listing.stdout.split("\x00")
                     if entry.startswith("worktree ")]
        for tree in worktrees:
            if tree.parent != where:
                continue
            if tree.name not in (self.repo.slug, "verifier") or tree.is_symlink():
                raise WorktreeCleanupFailed(f"unexpected worktree in the landing workspace: {tree}")
            removal = git(self.repo.main, "worktree", "remove", "--force", str(tree),
                          lock_fd=self.lock_fd, **guard_options)
            if removal.returncode != 0:
                detail = (removal.stderr or removal.stdout).strip()[-400:]
                raise WorktreeCleanupFailed(f"could not remove landing worktree {tree}: {detail}")
        try:
            if where.exists():
                shutil.rmtree(where)
            journal.unlink()
        except OSError as exc:
            raise WorktreeCleanupFailed(f"could not clean the landing workspace {where}: {exc}") from exc

    @contextmanager
    def linked_worktree_workspace(self, prefix, **guard_options):
        journal = self.repo.dir / "worktree-cleanup.json"
        if journal.exists():
            raise WorktreeCleanupFailed("an earlier landing workspace still requires cleanup")
        where = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
        write_json(journal, {"root": str(where), "repo": str(self.repo.main)})
        try:
            yield where
        finally:
            if not _process_hold_armed(self.lock_fd):
                self.finish_worktree_cleanup(**(self.recovery_guard or guard_options))

    def hold_rewound_candidates(self, records, why=None, *, attempted_tip=None):
        if why is None:
            why = "origin/main rewound or diverged during landing; reconcile with current main and close again"
        ready = self.repo.raw_records()
        if attempted_tip:
            roots = {attempted_tip, *(r["tip"] for r in records)}
            ready = [r for r in ready if any(is_ancestor(self.repo.main, root, r["tip"], strict=True)
                                           for root in sorted(roots))]
        for rec in {r["tip"]: r for r in [*records, *ready]}.values():
            self.fail(rec, why)
        self.save()
        return why

    def observe_main(self, tip, affected=()):
        floor = (self.main_floor or {}).get("tip")
        if floor == tip:
            return
        if floor and not is_ancestor(self.repo.main, floor, tip, strict=True):
            self.fetched_tip = None
            in_flight = read_json(self.repo.in_flight)
            if not in_flight:
                pending = self.result.get("deployment") or self.previous.get("deployment") or {}
                accepted = pending.get("accepted_push")
                if ((accepted or pending.get("restore_base")) and pending.get("status") in {"pending", "superseded"}
                        and not is_ancestor(self.repo.main, pending["tip"], tip, strict=True)):
                    if accepted:
                        # Reconcile the original accepted candidate after its live journal was retired.
                        write_json(self.repo.in_flight, accepted)
                        in_flight = accepted
                    self.result["deployment"] = {**pending, "status": "rewound"}
                    self.pushed = ""
            self.main_floor = {"tip": tip}
            why = self.hold_rewound_candidates([*affected, *(in_flight.get("candidates") or ())])
            # Fleet still needs the journal and its pre-push map for restoration.
            if self.repo.main != Path.home().resolve() / "steadfaste-fleet":
                self.repo.in_flight.unlink(missing_ok=True)
            raise Stop(why)
        self.main_floor = {"tip": tip}
        # A push can update the tracking ref itself. Acknowledging that observation
        # should not consume the ready records before the follow-up fetch reconciles it.
        self.save(prune=False)

    @staticmethod
    def combined_sources(cohort, tip):
        return len(cohort) > 1 or any(source_tip != tip for _, source_tip in cohort)

    def retained_cohort(self, path, tip):
        saved = read_json(path)
        cohort = saved.get("cohort")
        valid_sha = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
        if (type(saved.get("version")) is not int or saved["version"] != 2
                or not isinstance(tip, str) or not re.fullmatch(valid_sha, tip) or saved.get("tip") != tip
                or not isinstance(cohort, list) or not cohort or any(
                    not isinstance(source, list) or len(source) != 2 or not isinstance(source[0], str)
                    or not isinstance(source[1], str) or not re.fullmatch(valid_sha, source[1])
                    for source in cohort
                )):
            raise Stop(f"retained cohort evidence in {path.name} is unreadable or malformed")
        if any(not is_ancestor(self.repo.main, source_tip, tip, strict=True) for _, source_tip in cohort):
            raise Stop(f"retained cohort evidence for {tip[:9]} names a source outside the candidate")
        return cohort

    def pending_review(self):
        path = self.repo.pending_combined_review
        if not path.exists():
            return {}
        pending = read_json(path)
        pending["cohort"] = self.retained_cohort(path, pending.get("tip"))
        return pending

    def check_candidate_queue(self, base, tip, merged, phase):
        queued = {record["branch"]: record for record in self.repo.records(include_landed=True)}
        if any(queued.get(record["branch"]) != record for record in merged):
            raise Stop(f"the landing queue changed {phase} {tip[:9]}")
        pending = self.pending_review()
        sources, visited = set(), set()
        candidates = {record["tip"] for record in merged}
        candidates.update(out(self.repo.main, "rev-list", f"{base}..{tip}").splitlines())
        while candidates:
            candidate = candidates.pop()
            if candidate in visited:
                continue
            visited.add(candidate)
            path = self.repo.dir / f"combined-cohort-{candidate}.json"
            cohort = self.retained_cohort(path, candidate) if path.exists() else []
            if candidate == pending.get("tip") and pending.get("version") == 2:
                current = pending["cohort"]
                if cohort or self.combined_sources(current, candidate):
                    cohort = [*cohort, *current]
            sources.update(tuple(entry) for entry in cohort)
            candidates.update(sha for _, sha in cohort if sha not in visited)
        if not sources:
            return merged
        source_branches = {branch for branch, _ in sources}
        eligible = self.reviewed_candidates(
            [record for branch in source_branches if (record := queued.get(branch)) is not None
             and not self.failure_for(record)], base)
        eligible_tips = {record["branch"]: record["tip"] for record in eligible}
        missing = {(branch, sha) for branch, sha in sources if branch not in eligible_tips
                   or not is_ancestor(self.repo.main, sha, eligible_tips[branch], strict=True)}
        if any(not is_ancestor(self.repo.main, sha, base, strict=True) for _, sha in missing):
            raise Stop("the retained combined candidate includes withdrawn source work; "
                       "hold its named review branch so the remaining work can be assembled")

        reserved = {record["branch"]: record for record in merged}
        for branch in {branch for branch, _ in sources - missing} - reserved.keys():
            included_tip = out(self.repo.main, "merge-base", eligible_tips[branch], tip)
            reserved[branch] = {"branch": branch, "tip": included_tip}
        return list(reserved.values())

    def pending_combined_candidate(self, base, reviewed):
        pending = self.pending_review()
        tip = pending.get("tip")
        current = {(r["branch"], r["tip"]) for r in reviewed}
        if not tip or pending.get("version") != 2:
            return base, None
        original = {tuple(entry) for entry in pending["cohort"]}
        if pending.get("base") != base or not original or not original <= current or any(
            sha != tip for _, sha in current - original
        ):
            return base, None
        actual = git(self.repo.main, "rev-parse", "--verify", "--quiet", COMBINED_REVIEW_REF)
        if actual.returncode or actual.stdout.strip() != tip or not is_ancestor(self.repo.main, base, tip, strict=True):
            return base, None
        merged = [r for r in reviewed if is_ancestor(self.repo.main, r["tip"], tip, strict=True)]
        return (tip, merged) if merged else (base, None)

    def retain_combined_review(self, base, tip, merged):
        retained = {
            "version": 2,
            "base": base,
            "tip": tip,
            "cohort": sorted((r["branch"], r["tip"]) for r in merged),
        }
        previous = self.pending_review()
        for candidate in (previous, retained):
            candidate_tip = candidate.get("tip")
            cohort = candidate.get("cohort", ())
            if candidate_tip:
                path = self.repo.dir / f"combined-cohort-{candidate_tip}.json"
                if path.exists() or self.combined_sources(cohort, candidate_tip):
                    saved = self.retained_cohort(path, candidate_tip) if path.exists() else ()
                    combined = sorted({tuple(source) for source in (*saved, *cohort)})
                    if combined != [tuple(source) for source in saved]:
                        write_json(path, {**candidate, "cohort": combined})
        out(self.repo.main, "update-ref", COMBINED_REVIEW_REF, tip)
        write_json(self.repo.pending_combined_review, retained)

    def attempt(self, records: list, *, cohort=None, cohort_base=None, publish_only=False) -> bool:
        """Land the selected records, keeping the queue snapshot through a fallback."""
        affected = records if cohort is None else cohort
        for _ in range(MAX_ROUNDS):
            base = self.fetch()
            if any(floor and not is_ancestor(self.repo.main, floor, base, strict=True)
                   for floor in (self.pushed, cohort_base)):
                self.main_floor = None
                raise Stop(self.hold_rewound_candidates(affected))
            reviewed = self.reviewed_candidates(records, base)
            if not reviewed:
                return False
            with self.linked_worktree_workspace("fleet-land.") as where:
                tree = where / self.repo.slug
                start, merged = self.pending_combined_candidate(base, reviewed)
                out(self.repo.main, "worktree", "add", "-q", "--detach", str(tree), start,
                    lock_fd=self.lock_fd, **self.recovery_guard)
                if merged is None:
                    merged = self.merge(tree, reviewed)
                tip = out(tree, "rev-parse", "HEAD")
                if tip == base:
                    return bool(merged)
                fleet = self.is_fleet()
                if start != tip:
                    self.retain_combined_review(base, tip, merged)
                if fleet:
                    policy = _pinned_receipt_lib("test-receipt-check", tree)
                    if policy.touches_always_review(tree, base, tip):
                        checker = _pinned_receipt_lib("review-receipt-check", tree)
                        if not checker.scan_covering(state_dir(), self.repo.slug, tip, base, repo=tree)[0]:
                            raise Stop(f"no review receipt for staged landing range {base}..{tip}; "
                                       f"review the retained commit at {COMBINED_REVIEW_REF}")
                self.publish_candidate(tree, base, tip, merged)
                if publish_only:
                    return True
                review_base, needs_exact_review, require_full = base, False, False
                if fleet:
                    self.verify_previous_deployment_before_push(base, tip, merged)
                    plan = self.plan_deployment(base, tip, tip)
                    review_base = self.deployment_review_base(plan)
                    needs_exact_review = policy.touches_always_review(tree, review_base, tip)
                    require_full = self.needs_full_tests(
                        tree, review_base, self.deployment_needs_full_tests(plan, needs_exact_review), policy=policy)
                    if needs_exact_review and not self.exact_deployment_review(tree, tree, review_base, tip):
                        self.retain_combined_review(base, tip, merged)
                        raise Stop(f"no review receipt for exact landing range {review_base}..{tip}; "
                                   f"create a named landing branch at {COMBINED_REVIEW_REF} and close it "
                                   "to review the retained commit")
                self.say(f"trying {names(merged)} on main {base[:9]}")
                self.tested_full_required = require_full
                why = self.tests(tree, review_base, True) if require_full else self.tests(tree, review_base)
                if why:
                    if len(merged) == 1:
                        self.fail(merged[0], why)
                        self.save(prune=False)
                    return False
                if out(tree, "rev-parse", "HEAD") != tip or out(tree, "status", "--porcelain"):
                    raise Stop(f"the landing checkout changed while testing {tip[:9]}")
                if needs_exact_review:
                    live = out(tree, "ls-remote", "--refs", "origin", "refs/heads/main",
                               lock_fd=self.lock_fd, **self.recovery_guard)
                    if live.split() != [base, "refs/heads/main"]:
                        self.say("origin/main changed while testing; assembling a fresh candidate")
                        continue
                if not is_ancestor(tree, base, tip):
                    raise Stop(f"the landing candidate {tip[:9]} is not a fast-forward from {base[:9]}")
                journal = {"base": base, "tip": tip, "branches": [r["branch"] for r in merged],
                           "repo": str(self.repo.main)}
                if fleet:
                    journal["attempt_id"] = os.urandom(16).hex()
                    journal["previous_manifest"] = self.snapshot_deploy_manifest(tip)
                elif self.ordinary_promotion:
                    journal["ordinary_base"] = self.result["deployment"]["base"]
                with self.repo.queue_lock():
                    reserved = self.check_candidate_queue(base, tip, merged, "while testing")
                    if needs_exact_review and not self.exact_deployment_review(tree, tree, review_base, tip):
                        self.retain_combined_review(base, tip, merged)
                        raise Stop(f"review coverage changed while testing exact landing range {review_base}..{tip}")
                    if fleet:
                        required = self.needs_full_tests(tree, review_base, require_full or self.tested_full_required,
                                                         policy=policy)
                        if not policy.scan(state_dir(), self.repo.slug, tree, review_base, tip, required)[0]:
                            raise Stop(f"test receipt coverage changed before promoting {review_base}..{tip}")
                        journal["require_full_tests"] = required
                    journal["candidates"] = [{"branch": r["branch"], "tip": r["tip"]} for r in reserved]
                    # A detached combined merge may have no branch of its own.
                    out(self.repo.main, "update-ref", RECOVERY_REFS + tip, tip)
                    write_json(self.repo.in_flight, journal)
                try:
                    # Compare the exact remote ref, even when it rewinds to an ancestor.
                    # The ancestry gate above still requires a fast-forward.
                    push = git(tree, "push", "origin", f"{tip}:refs/heads/main",
                               f"--force-with-lease=refs/heads/main:{base}", "--porcelain", lock_fd=self.lock_fd,
                               **self.recovery_guard)
                finally:
                    if read_json(self.repo.in_flight) != journal:
                        write_json(self.repo.in_flight, journal)
                        raise Stop("the deployment map snapshot journal changed during the push; original range retained")
                now = self.fetch() if push.returncode != 0 else tip
                arrived = push.returncode == 0
                if not arrived:
                    reachability = git(self.repo.main, "merge-base", "--is-ancestor", tip, now,
                                       lock_fd=self.lock_fd)
                    if reachability.returncode not in (0, 1):
                        raise Stop(f"could not reconcile push of {tip[:9]} ({reachability.stderr.strip()})")
                    arrived = reachability.returncode == 0
                if arrived:
                    journal["accepted"] = True
                    write_json(self.repo.in_flight, journal)
                    self.observe_main(now)
                    observed = self.fetch()
                    if not is_ancestor(self.repo.main, tip, observed, strict=True):
                        why = self.hold_rewound_candidates(affected)
                        if not fleet:
                            self.repo.in_flight.unlink(missing_ok=True)
                        raise Stop(why)
                    if fleet:
                        previous_manifest = self.push_snapshot(journal)
                        self.begin_deployment(base, tip, observed, previous_manifest)
                        self.result["deployment"]["accepted_push"] = journal
                    else:
                        self.result["deployment"] = {"status": "pending", "base": journal.get("ordinary_base", base), "tip": tip}
                        self.ordinary_promotion = True
                    self.pushed = tip
                    self.result["landed"] += [r["branch"] for r in merged]
                    self.save()
                    self.repo.unresolved_maps.unlink(missing_ok=True)
                    self.repo.in_flight.unlink(missing_ok=True)
                    self.say(f"pushed {names(merged)}: main is {tip[:9]}")
                    return True
                stale = any(line.split("\t") == ["!", f"{tip}:refs/heads/main", "[rejected] (stale info)"]
                            for line in push.stdout.splitlines())
                if fleet:
                    self.keep_unresolved_deploy_map(journal)
                    if not stale:
                        reason = "the remote did not confirm whether the push landed; reconcile with current main and close again"
                        self.hold_rewound_candidates(merged, reason, attempted_tip=tip)
                elif not is_ancestor(self.repo.main, base, now, strict=True):
                    why = self.hold_rewound_candidates(affected)
                    self.repo.in_flight.unlink(missing_ok=True)
                    raise Stop(why)
                elif not stale:
                    why = self.hold_rewound_candidates(
                        merged, "the remote did not confirm whether the push landed; reconcile with current main and close again",
                        attempted_tip=tip)
                    self.repo.in_flight.unlink(missing_ok=True)
                    raise Stop(f"{why}: {(push.stdout + push.stderr).strip()[-1000:]}")
                self.repo.in_flight.unlink(missing_ok=True)
                if now == base:
                    raise Stop(f"the push was refused: {(push.stdout + push.stderr).strip()[-1500:]}")
                if fleet:
                    raise Stop("the push was refused after origin/main changed; deployment recovery must verify before retry")
                self.say("main advanced while this was tested: starting again")
        raise Stop(f"main moved {MAX_ROUNDS} times while this was tested")

    def reconcile_push(self, remote_tip: str) -> None:
        push = read_json(self.repo.in_flight)
        tip, base = push.get("tip"), push.get("base")
        if not all(isinstance(sha, str) and len(sha) in (40, 64) and
                   all(char in "0123456789abcdef" for char in sha) for sha in (tip, base)):
            raise Stop("incomplete push journal: cannot reconcile without the exact tip and base")
        fleet = self.repo.main == Path.home().resolve() / "steadfaste-fleet"
        if fleet and not push.get("attempt_id"):
            # A pre-upgrade in-flight journal still needs one identity across reconciliation retries.
            self.push_snapshot(push)
            push["attempt_id"] = os.urandom(16).hex()
            write_json(self.repo.in_flight, push)
        self.observe_main(remote_tip, push.get("candidates") or ())
        ancestor = git(self.repo.main, "merge-base", "--is-ancestor", tip, remote_tip)
        if ancestor.returncode == 1:
            # The tip is absent now; an interrupted push may have landed and then been rewound.
            if fleet:
                self.keep_unresolved_deploy_map(push)
                reason = "an interrupted push has an unconfirmed outcome; reconcile with current main and close again"
                self.result["notes"].append(self.hold_rewound_candidates(
                    push.get("candidates") or (), reason, attempted_tip=tip))
            else:
                candidates = push.get("candidates") or self.repo.records()
                floor = tip if push.get("accepted") else base
                if not is_ancestor(self.repo.main, floor, remote_tip, strict=True):
                    self.result["notes"].append(self.hold_rewound_candidates(candidates))
                elif not push.get("accepted"):
                    reason = "an interrupted push has an unconfirmed outcome; reconcile with current main and close again"
                    self.result["notes"].append(self.hold_rewound_candidates(candidates, reason, attempted_tip=tip))
            self.repo.in_flight.unlink(missing_ok=True)
            self.result["notes"].append(f"interrupted push of {tip[:9]} did not reach main; checking the queue")
            return
        if ancestor.returncode != 0:
            raise Stop(f"could not reconcile interrupted push of {tip[:9]} ({ancestor.stderr.strip()})")
        if fleet:
            snapshot = self.push_snapshot(push)
            existing = self.result.get("deployment") or self.previous.get("deployment") or {}
            accepted = existing.get("accepted_push") or {}
            if (existing.get("status") in {"pending", "superseded"}
                    and accepted.get("attempt_id") == push["attempt_id"]
                    and accepted.get("base") == base and accepted.get("tip") == tip):
                self.result["deployment"] = dict(existing)
            else:
                self.begin_deployment(base, tip, remote_tip, snapshot)
                self.result["deployment"]["accepted_push"] = {**push, "accepted": True}
        else:
            self.result["deployment"] = {"status": "pending", "base": push.get("ordinary_base", base), "tip": tip}
        self.pushed = tip
        self.result["landed"] = list(push.get("branches") or [])
        self.save()
        self.repo.unresolved_maps.unlink(missing_ok=True)
        self.repo.in_flight.unlink(missing_ok=True)

    def recover_rejected_deployment(self, unresolved):
        base = unresolved.get("base")
        if not base:
            self.result["notes"].append("deployment recovery pending: the original rollback base is missing")
            return
        restore_base = unresolved.get("restore_base") or base
        try:
            if not unresolved.get("rejected_tip"):
                snapshot = self.recovery_snapshot(unresolved)
                name = Path(snapshot).name if snapshot else ""
                parsed = DEPLOY_SNAPSHOT_NAME.fullmatch(name)
                if (not parsed or parsed[1] == restore_base
                        or not is_ancestor(self.repo.main, restore_base, parsed[1])):
                    raise Stop("historical recovery needs the original push journal or its single checksummed snapshot")
                digest = self.snapshot_checksum(snapshot, parsed[2])
                unresolved = {**unresolved, "restore_base": restore_base, "rejected_tip": parsed[1],
                              "rollback_manifest": snapshot, "rollback_digest": digest}
            if not unresolved.get("attempt_id"):
                # A legacy journal cannot prove it belongs to an earlier verification. Recover it once.
                unresolved = {**unresolved, "attempt_id": os.urandom(16).hex()}
                write_json(self.repo.unresolved_maps, unresolved)
            legacy = self.requires_legacy_recovery(unresolved)
            tip = self.fetch()
        except Stop as exc:
            self.result["notes"].append(f"deployment recovery pending: {exc}")
            return
        if not is_ancestor(self.repo.main, restore_base, tip):
            self.result["notes"].append(f"deployment recovery pending: {base[:9]} is not in current main")
            return
        earlier = self.result.get("deployment") or self.previous.get("deployment") or {}
        remote_advanced = tip != restore_base
        earlier_base = None
        verified_gap = False
        try:
            rewound_base = self.rewound_receipt_base(earlier, restore_base)
            earlier_pending = earlier.get("status") in {"pending", "superseded"} or bool(rewound_base)
            if earlier_pending:
                earlier_base = rewound_base or earlier.get("verify_base") or earlier.get("base")
            elif earlier.get("status") == "verified":
                earlier_base = self.verified_deployment_gap(earlier, restore_base, tip)
                verified_gap = bool(earlier_base)
            if earlier_base and earlier_base != base:
                base = out(self.repo.main, "merge-base", base, earlier_base)
        except Stop as exc:
            self.result["notes"].append(f"deployment recovery pending: could not establish its earliest receipt base ({exc})")
            return
        self.begin_deployment(base, tip, tip, restoring=True)
        if earlier_pending or remote_advanced or verified_gap:
            self.result["deployment"]["base"] = base
        if earlier_pending or verified_gap:
            self.result["deployment"]["earlier_receipt_pending"] = True
        if unresolved.get("rejected_tip"):
            self.result["deployment"]["restore_base"] = restore_base
            self.result["deployment"]["rejected_tip"] = unresolved["rejected_tip"]
            self.result["deployment"]["rollback_manifest"] = self.recovery_snapshot(unresolved)
            self.result["deployment"]["rollback_digest"] = unresolved.get("rollback_digest")
            self.result["deployment"]["attempt_id"] = unresolved["attempt_id"]
            for key in ("checkout_update", "previous_checkout_update"):
                if move := unresolved.get(key):
                    self.result["deployment"][key] = move
            if earlier.get("rejected_tip") == unresolved["rejected_tip"]:
                if owned_move := self.deployment_checkout_move(earlier):
                    self.result["deployment"]["checkout_update"] = owned_move
            if legacy:
                self.result["deployment"]["legacy_restore_incomplete"] = True
        if remote_advanced or verified_gap or (earlier_pending and earlier.get("external_successor") and base != tip):
            self.result["deployment"]["external_successor"] = True
        self.pushed = tip
        self.result["notes"].append(f"restoring governed deployment at {tip[:9]} after a rejected push")

    def requires_legacy_recovery(self, unresolved):
        restore_base = unresolved.get("restore_base") or unresolved.get("base")
        if not restore_base or not unresolved.get("rejected_tip"):
            return False
        updater = git(self.repo.main, "show", f"{restore_base}:ops/scripts/fleet-update.sh")
        if updater.returncode != 0:
            raise Stop(f"cannot classify the recovery updater at {restore_base[:9]}")
        return "# fleet-pinned-deploy-v1" not in updater.stdout

    def legacy_recovery_checkout(self, tip):
        """Keep an exact standalone clone for legacy installations that emit source paths."""
        main = self.repo.main
        deployed = Path(os.environ.get("FLEET_DEPLOY_HOME") or Path.home() / ".steadfaste-fleet")
        record = deployed / "state/source-dir"
        if not record.is_file() or Path(record.read_text().strip()).resolve() != main:
            raise Stop("legacy recovery needs Fleet's existing canonical source-dir record")
        root = Path(self.repo.common) / "fleet-legacy-recovery"
        root.mkdir(mode=0o700, exist_ok=True)
        if root.is_symlink():
            raise Stop("legacy recovery storage must be a real directory")
        source = root / tip
        if source.is_symlink():
            raise Stop("legacy recovery checkout must be a real directory")
        if not source.exists():
            with _guarded_workspace(self.lock_fd, prefix="clone.", directory=root) as staging:
                clone = staging / "source"
                out(main, "clone", "--quiet", "--no-checkout", "--", str(main), str(clone),
                    lock_fd=self.lock_fd, **self.recovery_guard)
                out(clone, "checkout", "-B", "main", tip, lock_fd=self.lock_fd, **self.recovery_guard)
                remote = out(main, "remote", "get-url", "origin")
                out(clone, "remote", "set-url", "origin", remote)
                clone.rename(source)
        if (not (source / ".git").is_dir() or out(source, "rev-parse", "HEAD") != tip
                or out(source, "status", "--porcelain")):
            raise Stop("legacy recovery checkout is dirty or no longer at the admitted tip")
        if (main / ".env").is_file():
            config = source / ".env"
            if not config.exists() and git(source, "check-ignore", "--quiet", ".env").returncode == 0:
                config.symlink_to(main / ".env")
            if not config.is_symlink() or config.resolve() != (main / ".env").resolve():
                raise Stop("legacy recovery cannot safely use the canonical .env")
        return source

    def pin_supervisor(self, rejected_tip=None):
        """Keep a guard and its helper stable even when deployment replaces the live copies."""
        if rejected_tip is not None and (not isinstance(rejected_tip, str) or len(rejected_tip) not in (40, 64)
                or any(char not in "0123456789abcdef" for char in rejected_tip)):
            raise Stop("cannot pin a supervisor without an exact rejected commit ID")
        if self.supervisor_dir is not None and self.supervisor_tip == rejected_tip:
            return
        if self.checkout_worker is None:
            self.checkout_worker = (HERE / "fleet-land.py").read_bytes()
        supervisor_dir = tempfile.TemporaryDirectory(prefix="fleet-deploy-guard.")
        root = Path(supervisor_dir.name)
        try:
            (root / "lib").mkdir()
            for relative in ("fleet-land.py", "lib/heavy-slot.py"):
                if rejected_tip is None:
                    body = self.checkout_worker if relative == "fleet-land.py" else (HERE / relative).read_bytes()
                else:
                    process = subprocess.run(["git", "-C", str(self.repo.main), "--no-replace-objects", "show",
                                              f"{rejected_tip}:ops/scripts/{relative}"], capture_output=True, timeout=10)
                    if process.returncode or not process.stdout:
                        raise Stop("cannot pin the supervisor from the rejected candidate")
                    body = process.stdout
                (root / relative).write_bytes(body)
            checkout_script = root / "fleet-land.py"
            if rejected_tip is not None:
                # Old supervisors still enforce timeouts, but may not implement the guarded move.
                checkout_script = root / "fleet-land-checkout.py"
                checkout_script.write_bytes(self.checkout_worker)
        except BaseException:
            supervisor_dir.cleanup()
            raise
        if self.supervisor_dir is not None:
            self.supervisor_dir.cleanup()
        self.supervisor_dir = supervisor_dir
        self.supervisor_tip = rejected_tip
        self.recovery_guard = {"guard_script": root / "fleet-land.py"}
        self.checkout_guard_script = checkout_script

    def snapshot_expected_manifest(self, updater, path, tip):
        """Derive the expected map from the pinned registry before updating files."""
        env = {**os.environ, "FLEET_REPO": str(self.repo.main)}
        result = _timed_command(["bash", str(updater), f"--pinned-tip={tip}", "--print-deploy-map"],
                                VERIFY_DEPLOY_LIMIT_S, self.lock_fd, cwd=self.repo.main, capture=True, env=env,
                                **self.recovery_guard)
        if result.returncode != 0 or not result.stdout.strip():
            raise Stop(f"the pinned updater could not establish its deployment map (exit {result.returncode})")
        path.write_text(result.stdout, encoding="utf-8")
        return path

    def exact_deployment_review(self, verifier, source, base, tip):
        receipt = read_json(state_dir() / f".reviewed-{self.repo.slug}-{tip}.json")
        extra = receipt.get("deployment_review")
        if receipt.get("tip_sha") != tip or (receipt.get("base_sha") != base
                and (not isinstance(extra, dict) or extra.get("base_sha") != base)):
            return False
        checker = _pinned_receipt_lib("review-receipt-check", verifier)
        return checker.authorises(receipt, tip, base, checker.range_blobs(source, base, tip))

    def deployment_needs_full_tests(self, deployment, needs_review, *, restoring=False):
        prior_receipt = bool(deployment.get("earlier_receipt_pending") or deployment.get("verify_base"))
        accepted = deployment.get("accepted_push") or {}
        return (needs_review or bool(deployment.get("external_successor")) or prior_receipt
                or accepted.get("require_full_tests") is True
                or (restoring and deployment["tip"] != deployment["restore_base"]))

    def admit_deployment(self, deployment, source, verifier, restoring, *, registry_changed=False):
        base, tip = deployment["base"], deployment["tip"]
        trc = _pinned_receipt_lib("test-receipt-check", verifier)
        review_base = self.deployment_review_base(deployment)
        needs_review = registry_changed or trc.touches_always_review(verifier, review_base, tip)
        same_tip_restore = restoring and base == tip == deployment["restore_base"]
        prior_receipt = bool(deployment.get("earlier_receipt_pending") or deployment.get("verify_base"))
        if same_tip_restore and not prior_receipt:
            # A rejected first push never introduced a remote change. The
            # pre-push map and full pinned byte check below govern restoration.
            receipt, reason = trc.NONE_NEEDED, ""
        else:
            need_full = self.needs_full_tests(
                source, review_base, self.deployment_needs_full_tests(deployment, needs_review, restoring=restoring),
                policy=trc)
            receipt, reason = trc.scan(state_dir(), self.repo.slug, source, review_base, tip, need_full)
        if not receipt:
            self.result["notes"].append(f"deployment verification pending: no test receipt for {tip[:9]} ({reason})")
            return False
        if needs_review and review_base != tip and not self.exact_deployment_review(verifier, source, review_base, tip):
            self.result["notes"].append(f"deployment verification pending: no review receipt for exact range "
                                        f"{review_base[:9]}..{tip[:9]}")
            return False
        deployment["test_receipt"] = str(receipt)
        return True

    def owns_checkout_update(self, move, head):
        if not move or move.get("tip") != head or not move.get("reflog"):
            return False
        last = git(self.repo.main, "reflog", "-1", "--format=%gs", "refs/heads/main")
        return last.returncode == 0 and last.stdout.startswith(move["reflog"] + ": ")

    def stage_checkout_move(self, journal, before, tip, previous):
        action = f"fleet deployment {os.urandom(12).hex()}"
        if previous:
            journal["previous_checkout_update"] = previous
        journal["checkout_update"] = {"before": before, "tip": tip, "reflog": action}
        self.save()
        return action

    def confirm_checkout_move(self, journal, tip):
        if self.owns_checkout_update(journal["checkout_update"], tip):
            journal.pop("previous_checkout_update", None)
            self.save()

    def deployment_checkout_problem(self):
        main = self.repo.main
        if git(main, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip() != "main":
            return "it is not on main"
        if out(main, "status", "--porcelain"):
            return "it has uncommitted changes"
        if any(os.path.realpath(str(lock.get("repo_path"))) == str(main) for lock in self.repo.other_locks()):
            return "a session is working in it"
        return ""

    def fast_forward_deployment_checkout(self, deployment, tip, guard_options):
        main = self.repo.main
        if why := self.deployment_checkout_problem():
            raise Stop(f"cannot advance the deployment checkout: {why}")
        current = out(main, "rev-parse", "HEAD")
        if current == tip:
            return
        accepted = deployment.get("accepted_push")
        previous = self.deployment_checkout_move(deployment)
        original = previous["before"] if previous else current
        action = self.stage_checkout_move(accepted, original, tip, previous) if accepted is not None else None
        if self.deployment_checkout_problem() or out(main, "rev-parse", "HEAD") != current:
            raise Stop("the deployment checkout changed before fast-forwarding")
        if self.checkout_guard_script is not None:
            guard_options = {**guard_options, "guard_script": self.checkout_guard_script}
        update = git(main, "merge", "--ff-only", tip, reflog_action=action, checkout_move={"head": current},
                     lock_fd=self.lock_fd, **guard_options)
        if (update.returncode != 0 or out(main, "rev-parse", "HEAD") != tip
                or git(main, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip() != "main"):
            raise Stop(f"could not fast-forward to {tip[:9]} ({update.stderr.strip()[-600:]})")
        if accepted is not None:
            self.confirm_checkout_move(accepted, tip)

    def deployment_checkout_move(self, deployment):
        source = deployment.get("accepted_push") or deployment
        current = out(self.repo.main, "rev-parse", "HEAD")
        for key in ("checkout_update", "previous_checkout_update"):
            move = source.get(key)
            if self.owns_checkout_update(move, current):
                return move
        return None

    def restore_deployment_checkout(self, deployment, tip, guard_options):
        move = self.deployment_checkout_move(deployment)
        if not move:
            return
        main = self.repo.main
        before = move["before"]
        if not is_ancestor(main, before, move["tip"], strict=True):
            raise Stop("cannot verify the pre-deployment checkout history")
        restored = tip if is_ancestor(main, before, tip, strict=True) else before
        if move["tip"] == restored:
            return
        if (self.deployment_checkout_problem()
                or not self.owns_checkout_update(move, out(main, "rev-parse", "HEAD"))):
            raise Stop("the owned checkout movement cannot be safely reconciled")
        journal = deployment.get("accepted_push") or deployment
        action = self.stage_checkout_move(journal, before, restored, move)
        if self.deployment_checkout_problem() or not self.owns_checkout_update(move, out(main, "rev-parse", "HEAD")):
            raise Stop("the deployment checkout changed before restoration could reset it")
        if self.checkout_guard_script is not None:
            guard_options = {**guard_options, "guard_script": self.checkout_guard_script}
        out(main, "reset", "--keep", restored, reflog_action=action, checkout_move={"head": move["tip"], "owned": move},
            lock_fd=self.lock_fd, **guard_options)
        if self.deployment_checkout_problem() or out(main, "rev-parse", "HEAD") != restored:
            raise Stop("the deployment checkout did not return to its preserved history")
        self.confirm_checkout_move(journal, restored)

    def deploy(self) -> None:
        main = self.repo.main
        pending = self.result.get("deployment") or {}
        restoring = bool(pending.get("restore_base") and pending.get("rejected_tip"))
        why = self.deployment_checkout_problem()
        if why:
            self.result["notes"].append(f"{main} was not updated: {why}")
        elif main == Path.home().resolve() / "steadfaste-fleet":
            deployment = self.result["deployment"]
            base, tip = deployment["base"], deployment["tip"]
            if deployment["status"] == "verified":
                return
            for field in ("test_receipt", "verification_exit"):
                deployment.pop(field, None)
            self.save()
            try:
                remote_tip = self.fetch()
            except Stop as exc:
                self.result["notes"].append(f"deployment verification pending: could not refresh origin/main ({exc})")
                return
            if not restoring and not is_ancestor(main, "main", remote_tip):
                move = self.deployment_checkout_move(deployment)
                if not move or not is_ancestor(main, move["before"], remote_tip, strict=True):
                    self.result["notes"].append(f"{main} was not updated: it has commits that are not on origin")
                    return
            if remote_tip != tip:
                if not is_ancestor(main, tip, remote_tip):
                    self.result["notes"].append(f"deployment verification pending: {tip[:9]} is not in current main")
                    return
                try:
                    verify_base = deployment.get("verify_base")
                    if verify_base and verify_base != base:
                        base = out(main, "merge-base", base, verify_base)
                    self.begin_deployment(tip, remote_tip, remote_tip, self.snapshot_deploy_manifest(remote_tip))
                except Stop as exc:
                    self.result["notes"].append(f"deployment verification pending: could not retain its prior receipt range ({exc})")
                    return
                deployment = self.result["deployment"]
                deployment["base"] = base
                deployment["external_successor"] = True
                if pending.get("accepted_push"):
                    deployment["accepted_push"] = pending["accepted_push"]
                if restoring:
                    for key in ("restore_base", "rejected_tip", "rollback_manifest", "rollback_digest", "attempt_id",
                                "legacy_restore_incomplete", "earlier_receipt_pending",
                                "checkout_update", "previous_checkout_update"):
                        if key in pending:
                            deployment[key] = pending[key]
                self.pushed = tip = remote_tip
                base = deployment["base"]
                self.save()
                self.result["notes"].append(f"carrying deployment verification forward to {tip[:9]}")
            if not is_ancestor(main, base, tip):
                self.result["notes"].append(f"deployment verification pending: {base[:9]} is not an ancestor of {tip[:9]}")
                return
            phase = "deployment"
            try:
                if restoring:
                    self.pin_supervisor(deployment["rejected_tip"])
                for path in self.deployment_manifests(deployment):
                    self.snapshot_checksum(path)
                with self.linked_worktree_workspace("fleet-land-deploy.", **self.recovery_guard) as tmp:
                    source = tmp / self.repo.slug
                    verifier = tmp / "verifier"
                    guard_options = self.recovery_guard
                    out(main, "worktree", "add", "-q", "--detach", str(source), tip,
                        lock_fd=self.lock_fd, **guard_options)
                    if out(source, "rev-parse", "HEAD") != tip or out(source, "status", "--porcelain"):
                        raise Stop(f"could not isolate a clean deployment source at {tip[:9]}")
                    dogfood = source / "ops/scripts/fleet-dogfood.sh"
                    updater = source / "ops/scripts/fleet-update.sh"
                    if restoring:
                        deployment["legacy_restore_incomplete"] = True
                        self.save()
                        if not dogfood.is_file() or not updater.is_file():
                            raise Stop("recovery requires the pinned dogfood and updater scripts")
                    legacy = restoring and "# fleet-pinned-deploy-v1" not in updater.read_text()
                    recovery_args = []
                    map_check = []
                    verify_source = source
                    registry_changed = False
                    deploy_cwd = main
                    command = ["bash", str(dogfood), "--quiet", f"--deploy-tip={tip}"]
                    if restoring:
                        rejected = deployment["rejected_tip"]
                        journal_base = deployment["restore_base"]
                        if rejected == journal_base or not is_ancestor(main, journal_base, rejected):
                            raise Stop("legacy recovery has no verified candidate source in the push journal")
                        out(main, "worktree", "add", "-q", "--detach", str(verifier), rejected,
                            lock_fd=self.lock_fd, **guard_options)
                        # Authorize the retry with the exact rejected release's contract.
                        # The older rollback target supplies only its pinned installed bytes.
                        authority = verifier / "ops/scripts/fleet-dogfood.sh"
                        supervisor = verifier / "ops/scripts/fleet-land.py"
                        if (out(verifier, "rev-parse", "HEAD") != rejected
                                or out(verifier, "status", "--porcelain") or not authority.is_file()
                                or not supervisor.is_file()
                                or not (verifier / "ops/scripts/manage/verify-landed.py").is_file()):
                            raise Stop("legacy recovery cannot pin its verification entrypoint")
                        verify_source = verifier
                        registry_diff = git(main, "diff", "--quiet", journal_base, tip, "--",
                                            "ops/scripts/fleet-update.sh")
                        if registry_diff.returncode not in (0, 1):
                            raise Stop("could not verify the recovery deployment registry")
                        registry_changed = registry_diff.returncode == 1
                    if not self.admit_deployment(deployment, source, verify_source, restoring,
                                                 registry_changed=registry_changed):
                        return
                    if not restoring:
                        if not is_ancestor(main, "main", tip, strict=True):
                            self.restore_deployment_checkout(deployment, tip, guard_options)
                        self.fast_forward_deployment_checkout(deployment, tip, guard_options)
                        expected = self.snapshot_expected_manifest(updater, Path(tmp) / "expected-map.tsv", tip)
                        map_check = ["--require-deploy-map", "--expected-manifest", str(expected)]
                    if restoring:
                        rollback_map = deployment.get("rollback_manifest")
                        if not rollback_map or not Path(rollback_map).is_file():
                            raise Stop("recovery needs the exact rollback deployment map")
                        digest = deployment.get("rollback_digest")
                        self.snapshot_checksum(rollback_map, digest, require_recorded=True)
                        if deployment_command(["bash", str(authority), "--authorize-only"],
                                              main, VERIFY_DEPLOY_LIMIT_S, self.lock_fd, **guard_options) != 0:
                            raise Stop("legacy recovery is not authorized by Fleet dogfood")
                        expected = rollback_map
                        if registry_changed:
                            if legacy:
                                raise Stop("the changed recovery registry cannot print its pinned deployment map")
                            expected = str(self.snapshot_expected_manifest(updater, Path(tmp) / "expected-map.tsv", tip))
                        recovery_args = ["--verify-all-deployed", "--require-deploy-map", "--expected-manifest", expected]
                        deploy_source = self.legacy_recovery_checkout(tip) if legacy else source
                        deploy_cwd = deploy_source
                        command = ["env", f"FLEET_REPO={deploy_source if legacy else main}", "bash",
                                   str(deploy_source / "ops/scripts/fleet-update.sh")]
                        if not legacy:
                            command.append(f"--pinned-tip={tip}")
                    observed = self.snapshot_deploy_manifest(tip)
                    deployment["previous_manifests"] = list(dict.fromkeys(
                        [*self.deployment_manifests(deployment), observed]))
                    self.save()
                    if self.fetch() != tip:
                        raise Stop("origin/main changed before deployment could start")
                    if legacy and not self.repo.recovery_paused():
                        if not self.repo.enabled():
                            raise Stop("autoland was disabled before legacy recovery")
                        # The old worker may itself be restored before verification.
                        # Its boolean gate refuses this value; the new worker retries recovery only.
                        out(main, "config", "--local", "fleet.autoland", RECOVERY_PAUSE)
                    rc = deployment_command(command, deploy_cwd, DEPLOY_LIMIT_S, self.lock_fd, **guard_options)
                    if rc != 0:
                        self.result["notes"].append(f"the deploy failed (exit {rc}; log: {self.repo.log})")
                        return
                    phase = "deployment verification"
                    verify_range = (["--deploy-base", deployment["verify_base"]]
                                    if deployment.get("verify_base") else [])
                    previous_map = []
                    for path in self.deployment_manifests(deployment):
                        self.snapshot_checksum(path)
                        previous_map.extend(("--previous-manifest", path))
                    verification_args = recovery_args
                    if deployment.get("carried_rejection") and not verification_args:
                        verification_args = ["--verify-all-deployed"]
                    rc = deployment_command([sys.executable, str(verify_source / "ops/scripts/manage/verify-landed.py"),
                                             "--repo", str(main), "--base", base, "--tip", tip,
                                             "--receipt-dir", str(state_dir()), *verify_range, *previous_map,
                                             *verification_args, *map_check],
                                            main, VERIFY_DEPLOY_LIMIT_S, self.lock_fd, **guard_options)
                if rc == 0 and self.fetch() != tip:
                    raise Stop("origin/main changed before the deployment could be certified")
                if rc == 0 and restoring:
                    self.restore_deployment_checkout(deployment, tip, self.recovery_guard)
                    if self.fetch() != tip:
                        raise Stop("origin/main changed during restoration checkout reconciliation")
            except (OSError, subprocess.TimeoutExpired, Stop) as exc:
                self.result["notes"].append(f"{phase} could not complete ({exc}; log: {self.repo.log})")
                return
            deployment["verification_exit"] = rc
            if rc == 0:
                deployment.pop("accepted_push", None)
                deployment.pop("checkout_update", None)
                deployment.pop("previous_checkout_update", None)
                deployment.update(status="verified", verified_at=time.time())
                self.result["notes"].append(f"deployed and verified {tip[:9]}")
            else:
                self.result["notes"].append(f"deployment verification failed for {tip[:9]} (exit {rc}; log: {self.repo.log})")
        else:
            try:
                remote_tip = self.fetch()
                if pending.get("tip") and not is_ancestor(main, pending["tip"], remote_tip, strict=True):
                    raise Stop(f"pending tip {pending['tip'][:9]} is not in current main")
                if not is_ancestor(main, "main", remote_tip, strict=True):
                    raise Stop("it has commits that are not on origin")
                self.fast_forward_deployment_checkout({}, remote_tip, self.recovery_guard)
            except Stop as exc:
                self.result["notes"].append(f"{main} was not updated: {exc}")
            else:
                self.result["notes"].append(f"{main} updated")
                if deployment := self.result.get("deployment"):
                    deployment.update(status="verified", verified_at=time.time())

    def release_recovery_refs(self):
        if self.repo.in_flight.exists() or self.repo.unresolved_maps.exists() or self.repo.pending_deployment.exists():
            return
        try:
            reviewed = self.pending_review()
            if (tip := reviewed.get("tip")) and is_ancestor(self.repo.main, tip, MAIN, strict=True):
                out(self.repo.main, "update-ref", "-d", COMBINED_REVIEW_REF, tip)
                self.repo.pending_combined_review.unlink(missing_ok=True)
            refs = out(self.repo.main, "for-each-ref", "--format=%(refname)", RECOVERY_REFS)
            for name in refs.splitlines():
                if name.startswith(RECOVERY_REFS):
                    out(self.repo.main, "update-ref", "-d", name)
        except Stop as exc:
            self.say(f"could not release local landing recovery references: {exc}")

    def main(self) -> None:
        prior = self.previous.get("deployment") or {}
        if prior.get("legacy_restore_incomplete") and prior.get("rejected_tip"):
            in_flight = read_json(self.repo.in_flight)
            unresolved = read_json(self.repo.unresolved_maps)
            recovery_tip = in_flight.get("tip") or unresolved.get("rejected_tip") or prior["rejected_tip"]
            try:
                self.pin_supervisor(recovery_tip)
            except (OSError, subprocess.TimeoutExpired, Stop) as exc:
                self.result["deployment"] = dict(prior)
                self.result["notes"].append(f"deployment recovery pending: {exc}")
                self.save()
                return
        elif self.repo.main == Path.home().resolve() / "steadfaste-fleet":
            try:
                self.pin_supervisor()
            except (OSError, Stop) as exc:
                self.result["notes"].append(f"could not isolate the deployment supervisor: {exc}")
                self.save()
                return
        try:
            self.finish_worktree_cleanup(**self.recovery_guard)
        except Stop as exc:
            self.result["notes"].append(f"landing workspace cleanup pending: {exc}")
            self.save()
            return
        tried = None
        recovery_started = False
        for rec in self.repo.gone():
            self.left_out(rec, GONE)
            self.repo.remove_record(rec)
        try:
            if self.repo.in_flight.is_file():
                self.reconcile_push(self.fetch())
            unresolved = read_json(self.repo.unresolved_maps)
            recovery_first = bool(unresolved)
            if recovery_first and prior.get("status") == "verified" and self.matches_recovery(prior, unresolved):
                recovery_started = True
                self.result["deployment"] = dict(prior)
                if self.finish_verified_recovery(self.result["deployment"], unresolved):
                    self.result["notes"].append("finished cleanup of the verified deployment recovery")
                else:
                    self.result["deployment"]["status"] = "superseded"
                    self.recover_rejected_deployment(unresolved)
            elif recovery_first:
                reusing = self.resumes_recovery(prior, unresolved)
                if reusing and not is_ancestor(self.repo.main, prior["tip"], self.fetch(), strict=True):
                    self.result["deployment"] = {**prior, "status": "rewound"}
                    reusing = False
                if not reusing:
                    recovery_started = True
                    self.recover_rejected_deployment(unresolved)
            if recovery_first or self.deployment_pending() or self.repo.recovery_paused():
                self.fetch()
                ready = self.candidates()
                if ready:
                    self.attempt(ready, publish_only=True)
            # The permanent checkout still needs recovery before it can promote another candidate.
            while not recovery_first and not self.deployment_pending() and not self.repo.recovery_paused():
                cohort_base = self.fetch()
                ready = self.candidates()
                tips = {r["tip"] for r in ready}
                if not ready or tips == tried:      # what is left was left out for a reason
                    break
                tried = tips
                if not self.attempt(ready, cohort_base=cohort_base) and len(ready) > 1:
                    for rec in ready:
                        if self.deployment_pending():
                            break
                        if not self.failure_for(rec):
                            self.attempt([rec], cohort=ready, cohort_base=cohort_base)
        except Stop as stop:
            self.say(str(stop))
            self.result["notes"].append(str(stop))
            if isinstance(stop, WorktreeCleanupFailed):
                self.save()
                return
        unresolved = read_json(self.repo.unresolved_maps)
        current = self.result.get("deployment") or prior
        if (unresolved and not recovery_started and not self.repo.in_flight.is_file()
                and not self.resumes_recovery(current, unresolved)):
            self.recover_rejected_deployment(unresolved)
        elif (not recovery_started and not self.pushed and not self.result.get("deployment")
              and prior.get("status") in {"pending", "superseded"} and prior.get("base") and prior.get("tip")):
            self.result["deployment"] = dict(prior)
            self.result["landed"] = list(self.previous.get("landed") or [])
            self.pushed = prior["tip"]
            unresolved_snapshots = self.deployment_manifests(unresolved)
            if unresolved_snapshots:
                snapshots = self.deployment_manifests(prior)
                self.result["deployment"]["previous_manifests"] = list(dict.fromkeys([*snapshots, *unresolved_snapshots]))
        if self.pushed:
            self.save()                             # a deploy takes minutes; the landing itself is known now
            if self.repo.in_flight.is_file():
                self.result["notes"].append("deployment verification pending: the push journal has not been reconciled")
            elif unresolved and not self.resumes_recovery(self.result.get("deployment") or {}, unresolved):
                self.result["notes"].append("deployment verification pending: the rejected push has not been reconciled")
            else:
                self.deploy()
        for note in self.result["notes"]:
            self.say(note)
        if self.result["landed"] or self.result["left_out"] or self.result["notes"] or self.result.get("candidate"):
            self.save()
            deployment = self.result.get("deployment") or {}
            if deployment.get("status") == "verified" and self.repo.unresolved_maps.is_file():
                try:
                    if self.finish_verified_recovery(deployment, read_json(self.repo.unresolved_maps)):
                        self.save()
                except (OSError, Stop) as exc:
                    self.say(f"verified recovery cleanup pending: {exc}")
            self.release_recovery_refs()
        elif self.fetched_tip:
            self.save()


def run(repo: Repo, if_idle: bool) -> int:
    if not repo.enabled() and not repo.recovery_paused():
        return 0
    repo.dir.mkdir(parents=True, exist_ok=True)
    with (repo.dir / "run.lock").open("a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if if_idle else 0))
        except OSError:
            return 0
        if _process_hold_pending(lock):
            print("fleet-land: recovery held until Fleet can establish the previous job has stopped")
            return 0
        landing = Landing(repo, lock.fileno())
        try:
            landing.main()
        finally:
            if landing.supervisor_dir is not None:
                landing.supervisor_dir.cleanup()
    return 0


def deployment_merge(repo: Repo) -> bool:
    """The post-merge hook can defer only to this live, pinned deployment."""
    token = os.environ.get(DEPLOYMENT_MERGE)
    if not token or repo.main != Path.home().resolve() / "steadfaste-fleet" or repo.path != repo.main:
        return False
    pending = read_json(repo.pending_deployment)
    if pending.get("status") != "pending" or pending.get("tip") != out(repo.main, "rev-parse", "HEAD"):
        return False
    with (repo.dir / "run.lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            hold = json.load(lock)
            return hold.get("deployment_merge") == token and hold.get("boot") == _boot_identity()
    return False


def landing_running(repo: Repo) -> bool:
    path = repo.dir / "run.lock"
    try:
        with path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except (BlockingIOError, PermissionError):
        return True
    return False


def sweep() -> int:
    for directory in sorted((state_dir() / "land-ready").glob("*/")):
        last = read_json(directory / "last.json")
        in_flight = read_json(directory / "pushing.json")
        unresolved = read_json(directory / "unresolved-deploy-maps.json")
        cleanup = read_json(directory / "worktree-cleanup.json")
        record = next(iter(sorted(directory.glob("branch-*.json"))), None)
        where = (last.get("repo") or in_flight.get("repo") or unresolved.get("repo") or cleanup.get("repo")
                 or (read_json(record).get("repo") if record else ""))
        try:
            repo = Repo(where) if where else None
        except Stop:
            continue
        if repo and (repo.enabled() or repo.recovery_paused()) and repo.dir == directory and not landing_running(repo):
            failed, failed_since = last.get("failed") or {}, last.get("failed_since") or {}
            locks = repo.other_locks()
            waiting = [r for r in repo.records(include_landed=True) if repo.close_record_ready(r, locks)
                       and not recorded_failure(r, failed, failed_since, last.get("at", 0))]
            deployment = read_json(repo.pending_deployment) or last.get("deployment") or {}
            pending_deploy = bool(in_flight or unresolved.get("base") or cleanup) or deployment.get("status") in {
                "pending", "superseded"}
            deployment_only = pending_deploy and (not waiting or repo.recovery_paused()) and not any(
                os.path.realpath(str(lock.get("repo_path"))) == str(repo.main) for lock in locks)
            if waiting or (pending_deploy and (not locks or deployment_only)):
                print(f"fleet-land: processing {names(waiting) or 'deployment verification'} in {repo.main}")
                start_run(repo, "--if-idle")
    return 0


def status(repo: Repo) -> str:
    paused = repo.recovery_paused()
    if not repo.enabled() and not paused:
        return f"automatic landing is off here (on: git -C {repo.main} config fleet.autoland true)"
    lines = []
    if paused:
        lines.append("automatic landing is paused until legacy recovery verifies")
    if landing_running(repo):
        lines.append(f"repository release worker is active (log: {repo.log})")
    published = read_json(repo.published_candidate)
    if published.get("branch") and published.get("tip"):
        lines.append(f"published candidate {published['branch']} at {published['tip'][:9]}")
    lock_path = repo.dir / "run.lock"
    try:
        if lock_path.stat().st_size:
            lines.append("recovery held while a previous job's process ownership is unresolved")
    except FileNotFoundError:
        pass
    waiting = repo.records()
    if waiting:
        lines.append(f"recorded, not on main yet: {names(waiting)}")
    lines += [f"recorded but cannot land: {names([rec])}: {GONE}" for rec in repo.gone()]
    if read_json(repo.unresolved_maps):
        lines.append("deployment verification unresolved after a rejected or interrupted push; "
                     "the next governed landing will verify the retained destinations")
    last = read_json(repo.last)
    if last:
        done = f"{', '.join(last['landed'])} on main {last.get('main', '')[:9]}" if last.get("landed") else "nothing"
        lines.append(f"last landing {kst(last.get('at', 0))}: {done}")
        lines += [f"  left out {b}: {why}" for b, why in (last.get("left_out") or {}).items()]
        lines += [f"  {note}" for note in last.get("notes") or []]
    return "\n".join(lines) or "nothing is recorded"


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_move-checkout"]:
        if len(argv) != 5 or argv[2] not in ("merge", "reset"):
            return 2
        _, repo, operation, tip, encoded_move = argv
        try:
            # The standalone pinned guard carries no receipt libraries.
            landing = Landing(Repo(Path(repo), slug="steadfaste-fleet"))
            move = json.loads(encoded_move)
            head = out(repo, "rev-parse", "HEAD")
            action = "fast-forwarding" if operation == "merge" else "restoration could reset it"
            if (landing.repo.main != Path(repo) or head != move["head"] or landing.deployment_checkout_problem()
                    or (operation == "reset" and not landing.owns_checkout_update(move.get("owned"), head))):
                raise Stop(f"the guarded checkout changed before {action}")
            # Check branch, index, files and commit in the same final Git status read.
            checkout_status = out(repo, "status", "--porcelain=v2", "--branch", "--untracked-files=all").splitlines()
            if (f"# branch.oid {move['head']}" not in checkout_status or "# branch.head main" not in checkout_status
                    or any(not line.startswith("# ") for line in checkout_status)):
                raise Stop(f"the guarded checkout changed before {action}")
        except (Stop, KeyError, ValueError, OSError) as exc:
            print(f"fleet-land: {exc}", file=sys.stderr)
            return 1
        flag = "--ff-only" if operation == "merge" else "--keep"
        os.execvp("git", ["git", "-C", repo, operation, flag, tip])
    if argv[:1] == ["_guard"]:
        if len(argv) < 4 or argv[2] not in ("capture", "stream"):
            return 2
        try:
            limit = float(argv[1])
        except ValueError:
            return 2
        if not 0 < limit < float("inf"):
            return 2
        command = argv[3:]
        lock_fd = None
        if command[0].startswith("--lock-fd="):
            try:
                lock_fd = int(command[0].split("=", 1)[1])
            except ValueError:
                return 2
            command = command[1:]
        if not command:
            return 2
        return _guard_command(command, limit, argv[2] == "capture", lock_fd)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=["record", "run", "sweep", "status", "deployment-merge", "review-gap"])
    p.add_argument("--base", default="")
    p.add_argument("--repo", default=".")
    p.add_argument("--cycle", default="?")
    p.add_argument("--task", default="")
    p.add_argument("--hold", default="")
    p.add_argument("--expect-tip", default="")
    p.add_argument("--expect-ref", default="")
    p.add_argument("--queue-only", action="store_true")
    p.add_argument("--if-idle", action="store_true")
    a = p.parse_args(argv)
    if a.what == "sweep":
        return sweep()
    try:
        repo = Repo(a.repo)
        if a.what == "review-gap":
            gap = Landing(repo).review_gap(a.base, a.expect_tip)
            if gap:
                print(gap)
            return 0
        if a.what == "deployment-merge":
            return 0 if deployment_merge(repo) else 1
        if a.what == "run":
            return run(repo, a.if_idle)
        text = status(repo) if a.what == "status" else record(repo, a.cycle, a.task, a.hold, a.expect_tip, a.queue_only, a.expect_ref)
    except Stop as stop:
        print(f"fleet-land: {stop}", file=sys.stderr)
        return 1
    if text:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
