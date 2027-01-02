#!/usr/bin/env python3
"""Host-wide heavy-job lanes: many agents share one dev host, so heavy work is admitted a few jobs at a time.

Operator directives: 2026-12-18 "do not saturate the dev system ... fix mechanically/permanently"; 2026-12-24
"the worst is waiting for 30m then stopping and never running ... there needs to be parallelism and one job should
not be holding up all the other test jobs"; 2026-12-24 "allow a user to have an agent 'move to top of queue'
including bumping a running job. or move to next".

Contract
  * Three lanes, each with its own slots, shared by every repo on the host:
      quick   runs expected to take at most 120 s   max(1, units - long) slots   held at most 300 s
      long    full suites and anything else          max(1, units * 2 // 5) slots  held at most 3600 s
      deploy  fleet-dogfood.sh                       1 slot                        held at most 3600 s
    with units = max(2, cpus // 2): 3 quick + 2 long + 1 deploy on 10 CPUs. A long job never takes a quick slot and
    a quick job never takes a long one, so a full suite cannot delay a targeted run.
  * A slot is the file <lane>-<i>.lock under STEADFASTE_HEAVY_SLOT_DIR (default ~/.steadfaste-fleet/state/heavy-slots)
    taken with flock(LOCK_EX|LOCK_NB). The kernel drops a flock when its holder dies, kill -9 included, so there are
    no stale locks and no cleanup job. The JSON written inside a slot file is for `status`, the marker check and the
    start-time estimate; it never decides whether a slot is held.
  * No give-up. acquire() has no wait timeout: a waiter keeps its place until it runs. Waiting never returns exit 75.
    Only `run --no-wait` (an explicit probe) answers 75 when no slot is free right now.
  * Queue rule: a waiter holds a flocked ticket (queue/<lane>.<arrival ns>.<pid>.ticket). A free slot goes to the
    first waiter in queue order that is eligible for it; a waiter that is not eligible does not block later ones.
    Queue order is promoted waiters (latest promotion first), then bumped jobs going back in, then arrival order. A normal job may take any slot of
    its lane. A raised-cap job (`--cap` above the lane cap, long lane only, at most 7200 s) may take only long-0, so
    every other long slot is never held longer than the lane cap. A job with `--exclusive NAME` is eligible only
    while no other job holds NAME. A ticket whose owner died has no flock and is removed; one whose owner stopped
    refreshing it for 20 s is skipped until it does again.
  * Priority, for use ONLY when the operator asks for it in the session (every use is written to the ledger):
      next  the job goes to the front of its lane's queue and starts when a slot frees.
      top   as next, and when no slot is free it bumps one running job: the most recently started holder that can
            be bumped (it has lost the least work). The bumped job is stopped, goes to the front of the queue and
            runs again from the start by itself; nobody has to rerun it.
    `run --priority next|top`, env STEADFASTE_HEAVY_PRIORITY=next|top for pytest, or `promote <pid> [--top]` for a
    job that is already queued. Never bumped: the deploy lane (a deploy stopped half way leaves the host half
    updated), a job that is itself top or was already bumped once (so a job is bumped at most once and always
    runs), and a library holder that gave no on_bump.
  * Every hold is bounded, enforced by the holder: `run` stops its child's process group at the cap (SIGTERM, then
    SIGKILL after the grace: 10 s, 30 s in the deploy lane) and returns 124; a library holder is stopped by a
    watcher thread in its own process (exit 124). So the wait is bounded too: a waiter prints, on queueing and every
    30 s, its position and the latest time it can start, found by replaying the queue rule over each holder's
    remaining cap.
  * Host load never blocks admission. The limit is the number of admitted jobs; children run at nice 15.
  * A holder exports STEADFASTE_HEAVY_SLOT_HELD="<slot path>|<pid>". A child honours it only when that pid is its
    ancestor, that slot is still locked AND the slot file still names that pid; a stale or forged value is ignored
    and the child takes its own slot. So dogfood -> pytest is charged once, a leftover env var bypasses nothing.
  * `run` spawns the child and waits (never exec: the lock fd would close and free the slot while the child works).
    The lock fd is non-inheritable, so a daemon the child leaves behind does not keep a slot. The child's exit status
    is passed through unchanged.
  * Ledger: one JSON line per acquisition in <dir>/ledger.jsonl (lane, label, waited_s, held_s, prio, outcome ran /
    capped / bumped / abandoned), kept under 1 MB. `status` shows holders, queues and the p50/p95 waits of the last
    24 h; `status --check` exits 1 when quick p95 is over 60 s, long p95 over 900 s, or a holder is past its cap.

Usage
  heavy-slot.py run [--lane quick|long|deploy] [--label L] [--cap S] [--exclusive NAME] [--priority next|top]
                    [--no-wait] -- cmd ...
  heavy-slot.py promote <pid> [--top]         move a queued job to the front; --top also bumps a running job
  heavy-slot.py status [--json] [--check]
  heavy-slot.py held                          exit 0 only when an ancestor really holds a slot
  Library: HeavySlot(label, lane="long").acquire() / .release(); held_by_parent().

Residual limits: a holder that ignores its own cap (SIGSTOP, a library user with enforce=False) is reported by
`status --check` and not stopped by others; pytest-xdist workers are not charged individually (the
run holds one slot); heavy commands that bypass pytest and fleet-dogfood are not metered unless wrapped; the printed latest start
is exact only while nobody is promoted ahead afterwards and no --exclusive job arrives; order between lanes for one
exclusive NAME is not kept; priority is not authenticated (any local process can ask), it is logged.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import random
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

EX_TEMPFAIL = 75
EX_CAPPED = 124
MARK = "STEADFASTE_HEAVY_SLOT_HELD"
PRIORITY_ENV = "STEADFASTE_HEAVY_PRIORITY"
BUMPED_ENV = "STEADFASTE_HEAVY_BUMPED"       # set by this module on a job it bumped: never bumped a second time
PRIORITIES = ("next", "top", "requeue")   # requeue: a bumped job going back to the front (set by this module)
NICE = 15
LANES = ("quick", "long", "deploy")
# long: not raised (Luke 2026-12-24). One full suite alone took 3,346 s that day with the host at load 12 to 17
# (pytest.ini records 19m43s on 2026-12-17, load not recorded): the answer is a faster suite and smaller
# runs, not a longer hold.
DEFAULT_CAP = {"quick": 300, "long": 3600, "deploy": 3600}
DEFAULT_GRACE = {"quick": 10, "long": 10, "deploy": 30}
MAX_CAP = 7200
RAISED_SLOT = 0          # the one long slot a raised-cap job may use
STALE_TICKET = 20.0      # seconds without a refresh before a ticket stops counting
LEDGER_MAX = 1_000_000
P95_LIMIT = {"quick": 60, "long": 900}
BUSY_MSG = ("host busy: no slot is free right now (--no-wait). This is NOT a test failure. "
            "Run it without --no-wait and it queues and starts in turn.")


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def _tick() -> float:
    """Seconds between two looks at a queue or a held slot. Only this module's own tests set it (shorter)."""
    return min(1.0, max(0.02, _env_num("STEADFASTE_HEAVY_TICK", 1.0)))


def env_priority() -> str | None:
    value = os.environ.get(PRIORITY_ENV, "")
    return value if value in PRIORITIES else None


def slot_dir() -> Path:
    return Path(os.environ.get("STEADFASTE_HEAVY_SLOT_DIR")
                or Path.home() / ".steadfaste-fleet" / "state" / "heavy-slots")


def capacity(lane: str) -> int:
    units = max(2, (os.cpu_count() or 2) // 2)
    long_n = max(1, units * 2 // 5)
    default = {"quick": max(1, units - long_n), "long": long_n, "deploy": 1}[lane]
    return max(1, int(_env_num(f"STEADFASTE_{lane.upper()}_SLOTS", default)))   # the override is for tests


def parallel_test_workers() -> int:
    """Budget a new full suite around the other long jobs already holding slots."""
    cpus = os.cpu_count() or 1
    workers = min(8, max(1, cpus - 2))
    available = cpus - workers * len(holders("long"))
    return max(1, min(workers, available))


def lane_cap(lane: str) -> float:
    return _env_num(f"STEADFASTE_{lane.upper()}_CAP", DEFAULT_CAP[lane])       # the override is for tests


def grace(lane: str) -> float:
    return _env_num("STEADFASTE_HEAVY_KILL_GRACE", DEFAULT_GRACE[lane])


def _slot_path(lane: str, i: int) -> Path:
    return slot_dir() / f"{lane}-{i}.lock"


def _read(path: Path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) and isinstance(data.get("pid"), int) else None
    except (OSError, ValueError):
        return None


def _write_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def _locked(path: Path) -> bool:
    """True when another open file description holds the file's flock (probe, released at once)."""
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


def held_by_parent() -> bool:
    """True when STEADFASTE_HEAVY_SLOT_HELD names a slot that is still locked by that live ancestor pid."""
    raw = os.environ.get(MARK, "")
    path_s, _, pid_s = raw.rpartition("|")
    if not path_s or not pid_s.isdigit():
        return False
    path = Path(path_s)
    try:
        inside = path.resolve().parent == slot_dir().resolve()
    except OSError:
        return False
    info = _read(path) if inside else None
    if not info or info["pid"] != int(pid_s):
        return False
    if int(pid_s) not in _ancestors():  # a copied path+pid from `status` must not work for an unrelated process
        return False
    return _locked(path)


# ── queue ────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _queue_dir() -> Path:
    return slot_dir() / "queue"


def _excl_path(name: str) -> Path:
    return slot_dir() / f"excl-{name}.lock"


def _prio_path(ticket: str) -> Path:
    return _queue_dir() / (ticket + ".prio")


def _tickets(lane: str) -> list:
    """Live tickets of a lane in queue order: promoted ones (latest promotion first), then by arrival.
    A ticket nobody holds a flock on belongs to a dead waiter: remove it."""
    out = []
    try:
        names = sorted(n for n in os.listdir(_queue_dir()) if n.startswith(lane + ".") and n.endswith(".ticket"))
    except OSError:
        return out
    now = time.time()
    for name in names:
        path = _queue_dir() / name
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                pass                                   # held: its waiter is alive
            else:
                for dead in (path, _prio_path(name)):  # dead waiter; unlinked while we hold its lock
                    try:
                        os.unlink(dead)
                    except OSError:
                        pass
                continue
            if now - os.fstat(fd).st_mtime > STALE_TICKET:
                continue                               # a stopped waiter keeps its place but blocks nobody
        except OSError:
            continue
        finally:
            os.close(fd)
        info = _read(path) or {}
        try:
            prio = json.loads(_prio_path(name).read_text())
            prio = prio if isinstance(prio, dict) and prio.get("mode") in PRIORITIES else {}
        except (OSError, ValueError):
            prio = {}
        out.append({"name": name, "pid": info.get("pid", 0), "label": info.get("label", "?"),
                    "cap": float(info.get("cap") or lane_cap(lane)), "raised": bool(info.get("raised")),
                    "excl": info.get("excl") or None, "prio": prio.get("mode"), "prio_ns": int(prio.get("ns") or 0)})
    # promoted first (latest promotion first), then bumped jobs going back in, then arrival order (stable sort)
    out.sort(key=lambda t: (0, -t["prio_ns"]) if t["prio"] in ("next", "top")
             else (1, t["prio_ns"]) if t["prio"] else (2, 0))
    return out


def _eligible(lane: str, ticket: dict, slot_i: int, excl_busy: set) -> bool:
    if ticket["raised"] and not (lane == "long" and slot_i == RAISED_SLOT):
        return False
    return not (ticket["excl"] and ticket["excl"] in excl_busy)


def assign(lane: str, free_slots: list, tickets: list, excl_busy: set) -> dict:
    """The queue rule: each free slot, in index order, goes to the first waiter in queue order eligible for it."""
    out, busy, taken = {}, set(excl_busy), set()
    for i in free_slots:
        for t in tickets:
            if t["name"] in taken or not _eligible(lane, t, i, busy):
                continue
            out[t["name"]] = i
            taken.add(t["name"])
            if t["excl"]:
                busy.add(t["excl"])
            break
    return out


def _slot_infos(lane: str) -> list:
    """[(index, path, info dict)] for every slot of the lane that is held right now."""
    out = []
    for i in range(capacity(lane)):
        p = _slot_path(lane, i)
        if p.exists() and _locked(p):
            out.append((i, p, _read(p) or {}))
    return out


def _excl_holders() -> dict:
    """{exclusive name: seconds until its holder must be gone}, read from every lane's slot files."""
    out, now = {}, time.time()
    for lane in LANES:
        for _i, _p, info in _slot_infos(lane):
            if info.get("excl"):
                out[info["excl"]] = max(grace(lane), info.get("start", now) + info.get("cap", lane_cap(lane))
                                        + grace(lane) - now)
    return out


def latest_start(lane: str, me: str, tickets: list | None = None) -> float | None:
    """Seconds from now by which ticket `me` has started, replaying the queue rule with every holder and every
    waiter ahead keeping its slot for its whole cap plus the kill grace. None when it cannot be told."""
    now, g = time.time(), grace(lane)
    free_at = [0.0] * capacity(lane)
    for i, _p, info in _slot_infos(lane):
        free_at[i] = max(g, info.get("start", now) + info.get("cap", lane_cap(lane)) + g - now)
    excl_at = _excl_holders()
    queue = list(_tickets(lane) if tickets is None else tickets)
    t = 0.0
    for _ in range(4 * (len(queue) + len(free_at)) + 8):
        free = [i for i, at in enumerate(free_at) if at <= t]
        plan = assign(lane, free, queue, {n for n, at in excl_at.items() if at > t})
        if me in plan:
            return t
        for tk in [q for q in queue if q["name"] in plan]:
            free_at[plan[tk["name"]]] = t + tk["cap"] + g
            if tk["excl"]:
                excl_at[tk["excl"]] = t + tk["cap"] + g
            queue.remove(tk)
        later = [at for at in list(free_at) + list(excl_at.values()) if at > t]
        if not later:
            return None
        t = min(later)
    return None


def _kst(epoch: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(epoch + 9 * 3600)) + " KST"


def promote(pid: int, top: bool = False) -> str | None:
    """Move the queued job of `pid` to the front of its lane's queue. Returns its label, None when not queued."""
    for lane in LANES:
        for t in _tickets(lane):
            if t["pid"] == pid:
                _write_atomic(_prio_path(t["name"]), {"mode": "top" if top else "next", "ns": time.time_ns()})
                _ledger({"ts": round(time.time()), "lane": lane, "label": t["label"], "pid": pid,
                         "outcome": "promoted", "prio": "top" if top else "next"})
                return t["label"]
    return None


# ── ledger ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def repo_identity(cwd: str | None = None) -> str:
    """The repo a job runs for: the last path part of its origin URL (so a clone or a linked worktree under any
    directory name is the same repo), else the directory that holds the git dir. "" outside git or when git fails:
    never a guess. The doctor's _repo_identity must stay identical (a test pins it)."""
    where = cwd or os.getcwd()

    def git(*args: str) -> str:
        try:
            out = subprocess.run(["git", *args], cwd=where, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return ""
        return out.stdout.strip() if out.returncode == 0 else ""
    url = git("config", "--get", "remote.origin.url").rstrip("/")
    name = url.replace(":", "/").rsplit("/", 1)[-1].removesuffix(".git") if url else ""
    if name:
        return name
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return ""
    path = Path(common)
    return (path.parent.name if path.name == ".git" else path.name.removesuffix(".git")) or ""


def _ledger(entry: dict, base: Path | None = None) -> None:
    """Append one line; never let bookkeeping break a run. Each row names its repo (see repo_identity)."""
    entry = dict(entry)
    entry.setdefault("repo", repo_identity())
    try:
        path = (base or slot_dir()) / "ledger.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, (json.dumps(entry, sort_keys=True) + "\n").encode())
            if os.fstat(fd).st_size > LEDGER_MAX:
                fcntl.flock(fd, fcntl.LOCK_EX)
                lines = path.read_text().splitlines()
                tmp = path.with_suffix(".tmp")
                tmp.write_text("\n".join(lines[len(lines) // 2:]) + "\n")
                os.replace(tmp, path)
        finally:
            os.close(fd)
    except OSError:
        pass


def wait_stats(hours: float = 24) -> dict:
    """{lane: {"n", "p50", "p95", "capped", "bumped", "abandoned", "priority"}} from the ledger."""
    since, rows = time.time() - hours * 3600, {lane: [] for lane in LANES}
    counts = {lane: {"capped": 0, "bumped": 0, "abandoned": 0, "priority": 0} for lane in LANES}
    try:
        for line in (slot_dir() / "ledger.jsonl").read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("lane") not in rows or e.get("ts", 0) < since:
                continue
            if e.get("outcome") == "promoted":
                counts[e["lane"]]["priority"] += 1
                continue
            rows[e["lane"]].append(float(e.get("waited_s", 0)))
            if e.get("outcome") in counts[e["lane"]]:
                counts[e["lane"]][e["outcome"]] += 1
            if e.get("prio") in ("next", "top"):
                counts[e["lane"]]["priority"] += 1
    except OSError:
        pass
    out = {}
    for lane, waits in rows.items():
        waits.sort()
        pick = (lambda q: waits[min(len(waits) - 1, int(q * len(waits)))]) if waits else (lambda q: 0.0)
        out[lane] = {"n": len(waits), "p50": round(pick(0.5), 1), "p95": round(pick(0.95), 1), **counts[lane]}
    return out


# ── the slot ─────────────────────────────────────────────────────────────────────────────────────────────────────────

class HeavySlot:
    """One job's place in a lane.

    enforce=True (the default for library holders) starts a watcher thread that ends THIS process with exit 124 at
    the cap, after calling on_cap(). on_bump, when given, makes the holder bumpable by a top-priority job: the
    watcher stops this process's children, releases the slot, sets STEADFASTE_HEAVY_PRIORITY=requeue and calls
    on_bump(), which must start the job again (for example os.execv) and not return. `run` passes enforce=False and
    bumpable=True and does both on its child instead."""

    def __init__(self, label: str = "job", lane: str = "long", cap: float | None = None,
                 exclusive: str | None = None, enforce: bool = True, on_cap=None, priority: str | None = None,
                 on_bump=None, bumpable: bool = False, bumped: bool | None = None):
        if lane not in LANES:
            raise ValueError(f"unknown lane {lane!r} (one of {', '.join(LANES)})")
        base = lane_cap(lane)
        cap = base if cap is None else float(cap)
        if cap <= 0 or cap > max(MAX_CAP, base):
            raise ValueError(f"cap must be between 1 and {MAX_CAP} s")
        if cap > base and lane != "long":
            raise ValueError(f"only the long lane takes a cap above its default ({base:g} s in the {lane} lane)")
        if exclusive is not None and not exclusive.replace("-", "").replace("_", "").isalnum():
            raise ValueError("exclusive name: letters, digits, - and _ only")
        if priority is not None and priority not in PRIORITIES:
            raise ValueError(f"priority: one of {', '.join(PRIORITIES[:2])}")
        self.label = "".join(c if c.isprintable() and c != " " else "_" for c in label)[:60] or "job"
        self.lane, self.cap, self.raised, self.excl = lane, cap, cap > base, exclusive
        self.enforce, self.on_cap, self.on_bump, self.priority = enforce, on_cap, on_bump, priority
        self.bumpable = (bumpable or on_bump is not None) and lane != "deploy"
        # Fixed now: a pytest holder's tests may patch the environment before the slot is released.
        self.home, self.grace = slot_dir(), grace(lane)
        # Kept apart from the queue priority: `promote` rewrites the priority, and must not make the job bumpable again.
        self.bumped = bool(os.environ.get(BUMPED_ENV)) if bumped is None else bool(bumped)
        self.fd = self.path = self.excl_fd = None
        self.ticket_fd = self.ticket = None
        self.queued_at = self.acquired_at = None
        self._asked_bump = False
        self._stop = threading.Event()

    # queue ticket
    def _enqueue(self) -> None:
        q = _queue_dir()
        q.mkdir(parents=True, exist_ok=True)
        name = f"{self.lane}.{time.time_ns():020d}.{os.getpid()}.ticket"
        tmp = q / f".{name}.tmp"
        if self.priority:
            _write_atomic(_prio_path(name), {"mode": self.priority, "ns": time.time_ns()})
        fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)      # locked before it is visible, so nobody takes it for a dead ticket
        os.write(fd, json.dumps({"pid": os.getpid(), "label": self.label, "cap": self.cap, "raised": self.raised,
                                 "excl": self.excl}).encode())
        os.rename(tmp, q / name)
        self.ticket_fd, self.ticket = fd, name

    def _dequeue(self) -> None:
        if self.ticket_fd is not None:
            for p in (_queue_dir() / self.ticket, _prio_path(self.ticket)):
                try:
                    os.unlink(p)
                except OSError:
                    pass
            os.close(self.ticket_fd)
            self.ticket_fd = None

    def _try_once(self, say=None) -> bool:
        d = slot_dir()
        os.utime(self.ticket_fd)            # still here
        tickets = _tickets(self.lane)
        mine = next((t for t in tickets if t["name"] == self.ticket), None)
        if mine and mine["prio"]:
            self.priority = mine["prio"]    # `promote` may have changed it while queued
        free = [i for i in range(capacity(self.lane))
                if not (_slot_path(self.lane, i).exists() and _locked(_slot_path(self.lane, i)))]
        excl_busy = {t["excl"] for t in tickets if t["excl"] and _locked(_excl_path(t["excl"]))}
        slot_i = assign(self.lane, free, tickets, excl_busy).get(self.ticket)
        if slot_i is None:
            if self.priority == "top" and tickets and tickets[0]["name"] == self.ticket:
                self._ask_bump(free, excl_busy, say)
            return False
        p = d / f"{self.lane}-{slot_i}.lock"
        fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o644)  # non-inheritable by default (PEP 446)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        if self.excl:
            xfd = os.open(_excl_path(self.excl), os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(xfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(xfd)
                os.close(fd)
                return False
            self.excl_fd = xfd
        self.acquired_at = time.time()
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps({
            "pid": os.getpid(), "label": self.label, "start": round(self.acquired_at, 3), "cap": self.cap,
            "lane": self.lane, "excl": self.excl, "prio": self.priority,
            "bumpable": self.bumpable and not self.bumped and self.priority not in ("top", "requeue")}).encode())
        try:
            os.unlink(p.with_suffix(".bump"))   # a request meant for the previous holder
        except OSError:
            pass
        self.fd, self.path = fd, p
        return True

    def _ask_bump(self, free: list, excl_busy: set, say=None) -> None:
        """A top-priority waiter at the head of the queue asks one holder, once, to give up its slot."""
        if self._asked_bump or self.lane == "deploy":
            return
        if self.excl and self.excl in excl_busy:
            held = [(lane, i, p, info) for lane in LANES for i, p, info in _slot_infos(lane)
                    if info.get("excl") == self.excl]
        else:
            wanted = [RAISED_SLOT] if self.raised else list(range(capacity(self.lane)))
            if any(i in free for i in wanted):
                return                      # a slot it can use is free; the next pass takes it
            held = [(self.lane, i, p, info) for i, p, info in _slot_infos(self.lane) if i in wanted]
        can = [h for h in held if h[3].get("bumpable") and h[0] != "deploy" and isinstance(h[3].get("pid"), int)]
        self._asked_bump = True
        if not can:
            if say:
                say(f"[heavy-slot] top priority: no running job in the {self.lane} lane can be bumped (each is a "
                    f"priority job, was bumped before, or cannot restart itself); it starts when the next slot frees.")
            return
        _lane, _i, path, info = max(can, key=lambda h: h[3].get("start", 0))
        _write_atomic(path.with_suffix(".bump"), {"pid": info["pid"], "start": info.get("start"),
                                                  "by": self.label, "by_pid": os.getpid()})
        if say:
            say(f"[heavy-slot] top priority: asked '{info.get('label', '?')}' (pid {info['pid']}) to give up "
                f"{path.name}; it goes back to the front of the queue and runs again by itself.")

    def bump_requested(self) -> dict | None:
        """The request addressed to this holder, if any (and removes it)."""
        if self.path is None or not self.bumpable or self.bumped or self.priority in ("top", "requeue"):
            return None
        bump = self.path.with_suffix(".bump")
        try:
            req = json.loads(bump.read_text())
        except (OSError, ValueError):
            return None
        mine = (isinstance(req, dict) and req.get("pid") == os.getpid()
                and req.get("start") == round(self.acquired_at, 3))
        try:
            os.unlink(bump)
        except OSError:
            pass
        return req if mine else None

    def holders(self) -> list:
        return holders(self.lane)

    def acquire(self, say=print, no_wait: bool = False) -> bool:
        """Take a slot. Waits as long as it takes (no timeout); False only with no_wait and nothing free now."""
        slot_dir().mkdir(parents=True, exist_ok=True)
        self.queued_at = time.time()
        self._enqueue()
        last, got = 0.0, False
        try:
            while True:
                if self._try_once(say):
                    got = True
                    break
                if no_wait:
                    return False
                if time.monotonic() - last >= 30:
                    say(self._wait_line())
                    last = time.monotonic()
                time.sleep(_tick() * (0.3 + 0.7 * random.random()))
        finally:
            self._dequeue()
            if not got and not no_wait:     # interrupted or killed while queued: the caller gave up, not the queue
                _ledger({"ts": round(time.time()), "lane": self.lane, "label": self.label, "pid": os.getpid(),
                         "waited_s": round(time.time() - self.queued_at, 1), "held_s": 0, "prio": self.priority,
                         "outcome": "abandoned"})
        if last:
            say(f"[heavy-slot] started after waiting {time.time() - self.queued_at:.0f} s ({self.lane} lane)")
        if self.enforce or self.on_bump is not None:
            threading.Thread(target=self._watch, daemon=True, name="heavy-slot-watch").start()
        return True

    def _wait_line(self) -> str:
        tickets = _tickets(self.lane)
        names = [t["name"] for t in tickets]
        pos = names.index(self.ticket) + 1 if self.ticket in names else len(names)
        held = ", ".join(f"{h['label']}(pid {h['pid']}, {h['age']}s of {h['cap']:g}s)" for h in self.holders()) or "?"
        eta = latest_start(self.lane, self.ticket, tickets)
        when = f"starts by {_kst(time.time() + eta)} at the latest" if eta is not None else "start time not known yet"
        prio = f" ({self.priority} priority)" if self.priority else ""
        return (f"[heavy-slot] queued in the {self.lane} lane{prio}, position {pos} of {len(names)}; {when}. "
                f"It will run: do not retry or give up. Held by: {held}")

    def cap_message(self) -> str:
        again = ("Rerun it: an unchanged pytest rerun takes the long lane by itself; for another command use "
                 "--lane long." if self.lane == "quick" else
                 "If it needs longer, rerun with --cap <seconds> (long lane, at most 7200)." if self.lane == "long"
                 else "Find why it hung before rerunning.")
        return (f"[heavy-slot] stopped '{self.label}': it held a {self.lane} slot for the whole {self.cap:g} s cap. "
                f"This is NOT a test failure and no result was produced. {again}")

    def bump_message(self, req: dict) -> str:
        return (f"[heavy-slot] '{self.label}' was bumped by the operator-priority job '{req.get('by', '?')}'. This "
                f"is NOT a test failure. It is back at the front of the queue and runs again from the start by "
                f"itself: do not rerun it.")

    def _tell(self, text: str) -> None:
        """Say it where the caller reads it: `out_fd` when the holder set one (pytest swaps fd 2 while it captures)."""
        try:
            os.write(getattr(self, "out_fd", 2), ("\n" + text + "\n").encode())
        except OSError:
            pass

    def _stop_children(self) -> None:
        _stop_tree(os.getpid(), self.grace, include_root=False)

    def _watch(self) -> None:
        """Library holders: end this process at the cap; hand the slot over when bumped."""
        deadline = self.acquired_at + self.cap
        while not self._stop.wait(_tick()):
            if self.enforce and time.time() >= deadline:
                try:
                    if self.on_cap:
                        self.on_cap()
                except Exception:
                    pass
                self._tell(self.cap_message())
                self._stop_children()
                self.release("capped")
                os._exit(EX_CAPPED)
            req = self.bump_requested() if self.on_bump is not None else None
            if req:
                self._tell(self.bump_message(req))
                self._stop_children()
                self.release("bumped")
                os.environ[PRIORITY_ENV] = "requeue"
                os.environ[BUMPED_ENV] = "1"
                os.environ.pop(MARK, None)
                try:
                    self.on_bump()
                finally:
                    os._exit(EX_TEMPFAIL)   # on_bump must not return; if it does, say "not run" and not "passed"

    def marker(self) -> str:
        return f"{self.path}|{os.getpid()}"

    def release(self, outcome: str = "ran") -> None:
        self._stop.set()
        if self.fd is None:
            return
        fd, self.fd = self.fd, None
        _ledger({"ts": round(time.time()), "lane": self.lane, "label": self.label, "pid": os.getpid(),
                 "waited_s": round(self.acquired_at - self.queued_at, 1),
                 "held_s": round(time.time() - self.acquired_at, 1), "cap": self.cap, "prio": self.priority,
                 "outcome": outcome}, self.home)
        try:
            if self.excl_fd is not None:   # the name first, so its next waiter is eligible when the slot frees
                os.close(self.excl_fd)
                self.excl_fd = None
        finally:
            os.close(fd)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def holders(lane: str) -> list:
    out, now = [], time.time()
    for _i, p, info in _slot_infos(lane):
        cap = float(info.get("cap") or lane_cap(lane))
        age = max(0, int(now - info.get("start", now)))
        out.append({"slot": p.name, "pid": info.get("pid", 0), "label": info.get("label", "?"), "age": age,
                    "cap": cap, "prio": info.get("prio"), "overdue": age > cap + grace(lane) + 30})
    return out


# ── CLI ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _proc_table() -> list | None:
    """(pid, ppid, pgid, is_zombie) of every process, without the `ps` that produced it. None when the scan
    failed (no `ps`, an error, a timeout on a loaded host): the caller must then not conclude that nothing runs."""
    try:
        ps = subprocess.Popen(["ps", "-axo", "pid=,ppid=,pgid=,stat="], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        out = ps.communicate(timeout=10)[0]
    except (OSError, subprocess.SubprocessError):
        ps.kill()
        ps.wait()
        return None
    rows = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0].isdigit() and int(parts[0]) != ps.pid:
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3].startswith("Z")))
    return rows if ps.returncode == 0 and rows else None


def _probe(pid: int, group: bool = False) -> bool:
    try:
        (os.killpg if group else os.kill)(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True                        # it exists and is not ours to signal


def _remember_descendants(rows, root, group, known):
    parents = known | {root}
    grew = True
    while grew:
        grew = False
        for pid, ppid, pgid, _ in rows:
            if pid not in parents and pid != os.getpid() and (ppid in parents or (group and pgid == group)):
                parents.add(pid)
                known.add(pid)
                grew = True


def _stop_tree(root: int, grace_s: float, include_root: bool = True, group: int | None = None, reap=None,
               table=None, initial_known=()) -> bool:
    """Stop everything `root` started, and wait until it is gone, before the slot is handed on: SIGTERM, then
    SIGKILL after the grace. Covers the whole process group `group` and every descendant of `root`, including
    ones that left the group (a nested `run`, a daemonised child) or whose parent already exited: a job that
    kept running after its slot was released would exceed the lane, and after a bump would overlap its own rerun.
    Each signal is sent before anything is checked, and a failed process scan never counts as "nothing left":
    the processes already known are then probed one by one. Returns True when all of it is gone.
    Not covered: a descendant that left the group AND lost its parent before the first successful scan."""
    table = table or _proc_table
    known = set(initial_known)
    if include_root:
        known.add(root)

    def alive() -> set:
        if reap:
            reap()
        rows = table()
        if rows is None:                   # no scan: what was known is alive until a probe says otherwise
            left = {pid for pid in known if _probe(pid)}
            if group and _probe(group, group=True):
                left.add(group)
            return left
        _remember_descendants(rows, root, group, known)
        return {pid for pid, _pp, _pg, zombie in rows if pid in known and not zombie}

    def send(sig) -> None:
        if group:
            try:
                os.killpg(group, sig)
            except OSError:
                pass
        for pid in set(known):
            try:
                os.kill(pid, sig)
            except OSError:
                pass

    alive()                                # learn the tree while its parents still exist
    for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 10)):
        send(sig)
        end = time.time() + wait
        while True:
            left = alive()
            if not left:
                return True
            if sig == signal.SIGKILL:
                send(sig)                  # also what a later scan found
            if time.time() >= end:
                break
            time.sleep(0.2)
    return False


def _stop_group(child, lane: str) -> bool:
    gone = _stop_tree(child.pid, grace(lane), group=child.pid, reap=child.poll)
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        gone = False
    if not gone:
        print(f"[heavy-slot] WARNING: part of this job (process group {child.pid}) survived SIGKILL and is still "
              f"running outside its slot; stop it by hand.", file=sys.stderr, flush=True)
    return gone


def cmd_run(label: str, argv: list, lane: str = "long", cap: float | None = None, exclusive: str | None = None,
            no_wait: bool = False, priority: str | None = None) -> int:
    err = lambda m: print(m, file=sys.stderr, flush=True)   # noqa: E731
    nested = held_by_parent()
    priority = priority or env_priority()
    bumped = bool(os.environ.get(BUMPED_ENV))
    state = {"child": None}

    def _forward(sig, _frame):
        child = state["child"]
        if child is None:
            raise KeyboardInterrupt
        try:
            os.killpg(child.pid, sig)
        except OSError:
            pass

    def _child_setup():
        os.setpgid(0, 0)    # its own group, so the cap or a bump can stop everything it started
        os.nice(NICE)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _forward)
    while True:
        env = dict(os.environ)
        env.pop(PRIORITY_ENV, None)         # priority belongs to this job, not to what it starts
        env.pop(BUMPED_ENV, None)
        slot = None
        if not nested:
            try:
                slot = HeavySlot(label, lane, cap, exclusive, enforce=False, priority=priority, bumpable=True,
                                 bumped=bumped)
            except ValueError as exc:
                err(f"[heavy-slot] {exc}")
                return 2
            try:
                if not slot.acquire(say=err, no_wait=no_wait):
                    err(f"[heavy-slot] {BUSY_MSG}")
                    return EX_TEMPFAIL
            except KeyboardInterrupt:
                return 130
            env[MARK] = slot.marker()
        try:
            child = subprocess.Popen(argv, env=env, preexec_fn=_child_setup)
        except (OSError, subprocess.SubprocessError) as exc:
            err(f"[heavy-slot] cannot run {argv[0]}: {exc}")
            if slot:
                slot.release("not-started")
            return 127
        state["child"] = child
        if slot is None:
            rc = child.wait()
            return rc if rc >= 0 else 128 - rc
        outcome, rc, deadline = "ran", None, slot.acquired_at + slot.cap
        while rc is None:
            try:
                rc = child.wait(timeout=1.0)
                break
            except subprocess.TimeoutExpired:
                pass
            if time.time() >= deadline:
                err(slot.cap_message())
                _stop_group(child, lane)
                rc, outcome = EX_CAPPED, "capped"
                break
            req = slot.bump_requested()
            if req:
                err(slot.bump_message(req))
                if _stop_group(child, lane):
                    outcome = "bumped"
                else:                       # a rerun would overlap the copy that could not be stopped
                    rc, outcome = 1, "bumped-not-stopped"
                break
        state["child"] = None
        slot.release(outcome)
        if outcome != "bumped":
            return rc if rc >= 0 else 128 - rc
        priority, no_wait, bumped = "requeue", False, True   # back to the front; never bumped a second time


def status_data() -> dict:
    stats = wait_stats()
    lanes, problems = {}, []
    for lane in LANES:
        held = holders(lane)
        queue = _tickets(lane)
        lanes[lane] = {"slots": capacity(lane), "cap": lane_cap(lane), "holders": held,
                       "queue": [{"pid": t["pid"], "label": t["label"], "cap": t["cap"], "prio": t["prio"]}
                                 for t in queue],
                       "waits_24h": stats[lane]}
        for h in held:
            if h["overdue"]:
                problems.append(f"{lane}: {h['label']} (pid {h['pid']}) has held {h['slot']} for {h['age']} s, "
                                f"past its {h['cap']:g} s cap")
        limit = P95_LIMIT.get(lane)
        if limit is not None and stats[lane]["n"] >= 5 and stats[lane]["p95"] > limit:
            problems.append(f"{lane}: p95 wait {stats[lane]['p95']:g} s over the last 24 h is above {limit} s "
                            f"({stats[lane]['n']} runs)")
    return {"dir": str(slot_dir()), "lanes": lanes, "problems": problems}


def cmd_status(as_json: bool = False, check: bool = False) -> int:
    data = status_data()
    if as_json:
        print(json.dumps(data, indent=1))
    else:
        try:
            load = f"{os.getloadavg()[0]:.1f}"
        except OSError:
            load = "?"
        print(f"heavy-job lanes · load {load}/{os.cpu_count() or 1}cpu · dir {data['dir']}")
        for lane, d in data["lanes"].items():
            w = d["waits_24h"]
            print(f"{lane}: {len(d['holders'])}/{d['slots']} in use, {len(d['queue'])} queued · cap {d['cap']:g}s · "
                  f"24h: n={w['n']} wait p50={w['p50']:g}s p95={w['p95']:g}s capped={w['capped']} "
                  f"bumped={w['bumped']} abandoned={w['abandoned']} priority={w['priority']}")
            for h in d["holders"]:
                print(f"  {h['slot']}: {h['label']} (pid {h['pid']}, {h['age']}s of {h['cap']:g}s)"
                      + (f" [{h['prio']}]" if h["prio"] else "") + (" OVERDUE" if h["overdue"] else ""))
            for n, t in enumerate(d["queue"], 1):
                print(f"  queued {n}: {t['label']} (pid {t['pid']})" + (f" [{t['prio']}]" if t["prio"] else ""))
        for p in data["problems"]:
            print(f"PROBLEM {p}")
    return 1 if check and data["problems"] else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="take a slot, run a command, release")
    r.add_argument("--label", default="job")
    r.add_argument("--lane", choices=LANES, default="long")
    r.add_argument("--cap", type=float, default=None,
                   help=f"seconds the job may hold its slot (long lane: up to {MAX_CAP})")
    r.add_argument("--exclusive", default=None, metavar="NAME", help="never run beside another job with this NAME")
    r.add_argument("--priority", choices=PRIORITIES[:2], default=None,
                   help="only when the operator asks: next = front of the queue; top = also bump a running job")
    r.add_argument("--no-wait", action="store_true", help="exit 75 when no slot is free now, instead of queueing")
    r.add_argument("argv", nargs=argparse.REMAINDER)
    p = sub.add_parser("promote", help="move a queued job to the front of its queue (only when the operator asks)")
    p.add_argument("pid", type=int)
    p.add_argument("--top", action="store_true", help="also bump a running job when no slot is free")
    s = sub.add_parser("status", help="show lanes, holders, queues and waits")
    s.add_argument("--json", action="store_true")
    s.add_argument("--check", action="store_true", help="exit 1 when waits are too long or a holder is past its cap")
    sub.add_parser("held", help="exit 0 only when an ancestor really holds a slot (validated marker)")
    a = ap.parse_args(argv)
    if a.cmd == "held":
        return 0 if held_by_parent() else 1
    if a.cmd == "status":
        return cmd_status(a.json, a.check)
    if a.cmd == "promote":
        label = promote(a.pid, a.top)
        if label is None:
            print(f"[heavy-slot] pid {a.pid} is not queued (see `status`)", file=sys.stderr)
            return 1
        print(f"[heavy-slot] '{label}' (pid {a.pid}) moved to the front of its queue" + (", top" if a.top else ""))
        return 0
    cmd = a.argv[1:] if a.argv and a.argv[0] == "--" else a.argv
    if not cmd:
        ap.error("run needs a command after --")
    return cmd_run(a.label, cmd, a.lane, a.cap, a.exclusive, a.no_wait, a.priority)


if __name__ == "__main__":
    sys.exit(main())
