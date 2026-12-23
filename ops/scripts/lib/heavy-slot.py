#!/usr/bin/env python3
"""Host-wide heavy-job slots: many agents share one dev host, so only a few may run heavy work at once.

Operator directive 2026-12-18: "you need to make sure you do not saturate the dev system as it's shared
among many agents/repos ... fix mechanically/permanently". The pytest heartbeat only PRINTED "HOST
SATURATED"; this module limits and queues.

Contract
  * N slots (STEADFASTE_HEAVY_SLOTS, default max(1, cpus // 4)) are files slot-<i>.lock under
    STEADFASTE_HEAVY_SLOT_DIR (default ~/.steadfaste-fleet/state/heavy-slots), each taken with
    flock(LOCK_EX|LOCK_NB). The kernel drops a flock when its holder dies, kill -9 included, so there are no
    stale locks and no cleanup job. The pid/label/start written inside a slot file is for `status` only and is
    never what decides whether a slot is held.
  * acquire() waits up to STEADFASTE_HEAVY_WAIT seconds (default 900), polling with jitter. There is no FIFO
    queue: a waiter can be overtaken (known limit). On timeout the caller gets exit 75 (EX_TEMPFAIL, "host
    busy, NOT a test failure, retry later"). It never proceeds unguarded.
  * Load back-off is advisory: once a slot is held and load1/cpus is above STEADFASTE_MAX_LOAD_FRACTION
    (1.6, so load 16 on 10 CPUs), wait up to STEADFASTE_HEAVY_LOAD_WAIT seconds (60), then run anyway. Foreign load (a VM, the window
    server) keeps the host busy permanently, so total load cannot be the hard gate; the slot count is.
  * A holder exports STEADFASTE_HEAVY_SLOT_HELD="<slot path>|<pid>". A child honours it only when that pid is its ancestor, that slot is
    still locked AND the slot file still names that pid AND the pid is alive; a stale or forged value is
    ignored and the child takes its own slot. So dogfood -> pytest is charged once, a leftover env var
    bypasses nothing.
  * `run` spawns the child and waits (never exec: the lock fd would close and free the slot while the child
    works). The lock fd is non-inheritable, so a daemon the child leaves behind does not keep a slot. SIGTERM
    and SIGINT are forwarded to the child. The child runs under nice -n 15.

Usage
  heavy-slot.py run [--label L] -- cmd ...    take a slot, run cmd, release; rc 75 when the host stays busy
  heavy-slot.py status                        slots, holders, load
  Library: HeavySlot(label).acquire() / .release(); held_by_parent().

Residual limits: pytest-xdist workers are not charged individually (xdist is not used here); heavy commands that bypass pytest and fleet-dogfood (a bare `make -j`, docker builds) are
not slotted; slots count our jobs per host, not total load; waiters are not served in order.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

EX_TEMPFAIL = 75
MARK = "STEADFASTE_HEAVY_SLOT_HELD"
NICE = 15


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def slot_dir() -> Path:
    return Path(os.environ.get("STEADFASTE_HEAVY_SLOT_DIR")
                or Path.home() / ".steadfaste-fleet" / "state" / "heavy-slots")


def n_slots() -> int:
    return max(1, int(_env_num("STEADFASTE_HEAVY_SLOTS", max(1, (os.cpu_count() or 2) // 4))))


def _info(path: Path):
    try:
        parts = path.read_text().split()
        return int(parts[0]), parts[1] if len(parts) > 1 else "?", float(parts[2]) if len(parts) > 2 else 0.0
    except (OSError, ValueError, IndexError):
        return None


def _locked(path: Path) -> bool:
    """True when another open file description holds the slot's flock (probe, released at once)."""
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def held_by_parent() -> bool:
    """True when STEADFASTE_HEAVY_SLOT_HELD names a slot that is still locked by that live pid."""
    raw = os.environ.get(MARK, "")
    path_s, _, pid_s = raw.rpartition("|")
    if not path_s or not pid_s.isdigit():
        return False
    path = Path(path_s)
    try:
        inside = path.resolve().parent == slot_dir().resolve()
    except OSError:
        return False
    info = _info(path) if inside else None
    if not info or info[0] != int(pid_s):
        return False
    if int(pid_s) not in _ancestors():  # a copied path+pid from `status` must not work for an unrelated process
        return False
    return _locked(path)


def _ancestors(limit: int = 64) -> set:
    """This process and its parents, via `ps -o ppid=` (the same on macOS and Linux)."""
    pids, pid = {os.getpid()}, os.getppid()
    while pid > 1 and pid not in pids and len(pids) < limit:
        pids.add(pid)
        try:
            out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
            pid = int(out.stdout.strip() or 0)
        except (OSError, ValueError, subprocess.SubprocessError):
            break
    return pids


class HeavySlot:
    def __init__(self, label: str = "job"):
        self.label = label.replace(" ", "_")[:40] or "job"
        self.fd = None
        self.path = None

    def try_acquire(self) -> bool:
        d = slot_dir()
        d.mkdir(parents=True, exist_ok=True)
        for i in range(n_slots()):
            p = d / f"slot-{i}.lock"
            fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o644)  # non-inheritable by default (PEP 446)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                continue
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()} {self.label} {time.time():.0f}\n".encode())
            self.fd, self.path = fd, p
            return True
        return False

    def holders(self):
        out = []
        for i in range(n_slots()):
            p = slot_dir() / f"slot-{i}.lock"
            if p.exists() and _locked(p):
                pid, label, start = _info(p) or (0, "?", 0.0)
                out.append((p.name, pid, label, max(0, int(time.time() - start))))
        return out

    def acquire(self, wait: float | None = None, say=print) -> bool:
        wait = _env_num("STEADFASTE_HEAVY_WAIT", 900) if wait is None else wait
        deadline = time.monotonic() + wait
        last = 0.0
        while True:
            if self.try_acquire():
                self._load_backoff(say)
                return True
            if time.monotonic() >= deadline:
                return False
            if time.monotonic() - last >= 30:
                held = ", ".join(f"{l}(pid {p}, {a}s)" for _, p, l, a in self.holders()) or "?"
                say(f"[heavy-slot] waiting for a free slot ({n_slots()} total); held by: {held}")
                last = time.monotonic()
            time.sleep(min(3.0, max(0.05, deadline - time.monotonic())) * (0.7 + 0.6 * random.random()))

    def _load_backoff(self, say) -> None:
        frac = _env_num("STEADFASTE_MAX_LOAD_FRACTION", 1.6)
        end = time.monotonic() + _env_num("STEADFASTE_HEAVY_LOAD_WAIT", 60)
        cpus = os.cpu_count() or 1
        told = False
        while time.monotonic() < end:
            try:
                if os.getloadavg()[0] / cpus <= frac:
                    return
            except OSError:
                return
            if not told:
                say(f"[heavy-slot] host load above {frac:.0%} of {cpus} CPUs; backing off up to "
                    f"{_env_num('STEADFASTE_HEAVY_LOAD_WAIT', 60):.0f}s, then running at low priority")
                told = True
            time.sleep(2)

    def marker(self) -> str:
        return f"{self.path}|{os.getpid()}"

    def release(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None

    def __enter__(self):
        if not self.acquire():
            raise TimeoutError("host busy: no heavy-job slot free")
        return self

    def __exit__(self, *exc):
        self.release()


BUSY_MSG = ("host busy: every heavy-job slot stayed taken for the whole wait. This is NOT a test failure. "
            "Retry later; `heavy-slot.py status` shows who holds them.")


def cmd_run(label: str, argv: list) -> int:
    env = dict(os.environ)
    slot = None
    if not held_by_parent():
        slot = HeavySlot(label)
        if not slot.acquire():
            print(f"[heavy-slot] {BUSY_MSG}", file=sys.stderr)
            return EX_TEMPFAIL
        env[MARK] = slot.marker()
    try:
        child = subprocess.Popen(argv, env=env, preexec_fn=lambda: os.nice(NICE))
    except OSError as exc:
        print(f"[heavy-slot] cannot run {argv[0]}: {exc}", file=sys.stderr)
        if slot:
            slot.release()
        return 127
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda s, _f: child.send_signal(s))
    rc = child.wait()
    if slot:
        slot.release()
    return rc if rc >= 0 else 128 - rc


def cmd_status() -> int:
    held = HeavySlot().holders()
    cpus = os.cpu_count() or 1
    print(f"slots {len(held)}/{n_slots()} in use · load {os.getloadavg()[0]:.1f}/{cpus}cpu · dir {slot_dir()}")
    for name, pid, label, age in held:
        print(f"  {name}: {label} (pid {pid}, {age}s)")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="take a slot, run a command, release")
    r.add_argument("--label", default="job")
    r.add_argument("argv", nargs=argparse.REMAINDER)
    sub.add_parser("status", help="show slots and holders")
    sub.add_parser("held", help="exit 0 only when an ancestor really holds a slot (validated marker)")
    a = ap.parse_args(argv)
    if a.cmd == "held":
        return 0 if held_by_parent() else 1
    if a.cmd == "status":
        return cmd_status()
    cmd = a.argv[1:] if a.argv and a.argv[0] == "--" else a.argv
    if not cmd:
        ap.error("run needs a command after --")
    return cmd_run(a.label, cmd)


if __name__ == "__main__":
    sys.exit(main())
