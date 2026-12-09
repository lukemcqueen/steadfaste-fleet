#!/usr/bin/env python3
"""bot_locks.py — per-bot advisory locks for the messaging gateway.

SRE finding (party 2026-08-24): one daemon does NOT solve the 409 class —
ANY second poller (old adapter during cutover, second gateway on another
server, a stray bridge) gets 409 and the bot goes silently dark. The fix
is exclusive per-bot ownership at the DATABASE: `pg_try_advisory_lock`
held for the poller's lifetime. A gateway that cannot acquire the lock
stands down (bot stays unowned/standby) instead of polling.

This one mechanism covers:
  - 409 avoidance: only the lock holder polls the bot
  - migration cutover: old adapter can't poll while the gateway holds it
  - multi-server: active-passive via the same lock (standby waits)

Usage (inside msg-gateway):
    from bot_locks import BotLock
    with BotLock(pg_conn_factory, bot_id_hash) as acquired:
        if not acquired:
            stand down (bot unowned) — do NOT poll
        else:
            poll the bot for the whole session
"""
from __future__ import annotations

import os
import random
import socket
import sys
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

# libpq options for the lock connection. connect_timeout bounds the CONNECT
# (a refused/black-holed DB); keepalives let the kernel notice a dead DIRECT
# peer. Neither bounds a stall behind a local tunnel (the forwarder ACKs), so
# HeldBotLock also runs every DB operation under a CLIENT-side deadline.
LOCK_CONN_OPTS = {"connect_timeout": 10, "keepalives": 1, "keepalives_idle": 30,
                  "keepalives_interval": 10, "keepalives_count": 3}


def _connect():
    """Reuse the bus core's psycopg connection (same seam as queue.py)."""
    import importlib.util
    from pathlib import Path
    # The bus core lives at core/fleet_bus/queue.py (repo) or
    # ~/.steadfaste-fleet/queue.py (deployed). Try the deployed first, then
    # the repo relative path.
    candidates = [
        Path.home() / ".steadfaste-fleet" / "queue.py",
        Path(__file__).resolve().parent.parent.parent
        / "core" / "fleet_bus" / "queue.py",
    ]
    for path in candidates:
        if path.exists():
            spec = importlib.util.spec_from_file_location("fleet_bus_queue", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod._connect(**LOCK_CONN_OPTS)
    raise RuntimeError("fleet_bus queue.py not found (bus core missing)")


def _try_lock(conn, key: int) -> bool:
    """pg_try_advisory_lock — non-blocking, session-scoped (auto-released
    when the connection closes, so a crashed gateway never leaks a lock)."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (key,))
        return bool(cur.fetchone()[0])


def _unlock(conn, key: int) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_unlock(%s)", (key,))


@contextmanager
def BotLock(conn_factory: Callable[[], object], key: int) -> Iterator[bool]:
    """Acquire the per-bot advisory lock for this session.

    Yields True if acquired (caller owns the bot), False if another
    holder owns it (caller stands down — must NOT poll).
    """
    conn = conn_factory()
    acquired = False          # bound before the try: a failing _try_lock must not
    try:                      # turn into UnboundLocalError in the finally
        acquired = _try_lock(conn, key)
        yield acquired
    finally:
        if acquired:
            try:
                _unlock(conn, key)
            except Exception:
                pass  # connection close releases session locks anyway
        try:
            conn.close()
        except Exception:
            pass


def bot_key(bot_token_ref: str, channel: str) -> int:
    """Deterministic advisory-lock key for a bot (token_ref + channel)."""
    import hashlib
    digest = hashlib.sha256(f"{channel}:{bot_token_ref}".encode()).digest()
    # pg advisory locks take a 64-bit bigint — take the first 8 bytes
    return int.from_bytes(digest[:8], "big", signed=True)


# ── HeldBotLock: the gateway's lifetime lock ─────────────────────────────────
OWNER, STANDBY, UNAVAILABLE = "owner", "standby", "unavailable"


def _abort_socket(conn) -> None:
    """Shut down the connection's socket from OUTSIDE the thread blocked on it.

    shutdown() on a dup of the fd acts on the shared socket, so a recv() stuck
    behind a stalled tunnel returns at once. conn.cancel() is not used: it sends
    its request down the same stalled path. Best-effort; never raises.
    """
    fd = None
    for get in (lambda: conn.pgconn.socket, lambda: conn.fileno()):
        try:
            fd = int(get())
            break
        except Exception:
            continue
    if fd is None or fd < 0:
        return
    try:
        s = socket.socket(fileno=os.dup(fd))
        try:
            s.shutdown(socket.SHUT_RDWR)
        finally:
            s.close()
    except OSError:
        pass


APP_PREFIX = "fgw-lock"


def _app_name(host: str, pid: int, nonce: str = "") -> str:
    """The lock session's application_name: which host, process and lock instance.

    The bot is not in it: _reap_ghost selects holders BY the lock key already.
    Worst case 8 + 12 + 9 + 26 = 55 bytes, under Postgres' 63-byte limit.
    """
    return f"{APP_PREFIX} pid={pid} n={nonce} host={host[:20]}"


def _parse_app_name(name: str) -> dict:
    if not name or not name.startswith(APP_PREFIX + " "):
        return {}
    out = {}
    for part in name[len(APP_PREFIX) + 1:].split():
        k, _, v = part.partition("=")
        out[k] = v
    return out


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                  # exists, owned by someone else
    except OSError:
        return True                  # unknown: treat as alive (never reap on doubt)
    return True


def _is_own_ghost(app: dict, host: str, my_pid: int, my_nonce: str) -> bool:
    """For a session holding THIS bot's lock (the caller selected it by key):
    True only when this host's gateway left it behind: this very lock instance (an abandoned connection whose server
    session outlived a stalled tunnel) or a process that no longer exists. A
    session of another host, another bot, another live lock instance or a live
    process is never a ghost. (A recycled OS pid reads as alive: no reaping.)"""
    try:
        pid = int(app.get("pid", ""))
    except ValueError:
        return False
    if app.get("host") != host[:20]:
        return False
    if pid == my_pid:
        return bool(my_nonce) and app.get("n") == my_nonce
    return not _pid_alive(pid)


def _close_quietly(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _close_in_background(conn) -> None:
    """close() can wait on a lock a stuck worker holds: never on the caller."""
    threading.Thread(target=_close_quietly, args=(conn,), daemon=True).start()


class HeldBotLock:
    """One advisory lock held for the gateway process's lifetime.

    ``state()`` answers, once per loop iteration, whether THIS process may poll:
      owner       — the lock is held on a connection that just answered a probe;
      standby     — another session holds it (do not poll);
      unavailable — the lock DB could not be reached in time (do not poll; retry
                    after a capped backoff). Never raises.
    Fail closed by design: polling without the lock risks a second getUpdates
    consumer (Telegram 409, stolen updates).

    Every DB operation runs in a worker thread joined with ``op_timeout``: a
    stall that TCP never reports (half-open tunnel) is bounded by the client.
    On a missed deadline the socket is shut down, the connection abandoned and
    the state is unavailable. The advisory lock is session-scoped, so a dropped
    or abandoned connection frees it server-side; another gateway may then take
    over, which is why a dead connection is never reported as owner.

    Not thread-safe: one caller (the gateway's run loop) drives it.
    """

    def __init__(self, conn_factory: Callable[[], object], key: int, *,
                 op_timeout: float = 10.0, backoff_min: float = 5.0,
                 backoff_max: float = 60.0,
                 clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[], float] = random.random,
                 log: Optional[Callable[[str], None]] = None):
        self._factory = conn_factory
        self._key = key
        self.op_timeout = op_timeout
        self.backoff_min = backoff_min
        self.backoff_max = backoff_max
        self._clock = clock
        self._rand = rand
        self._log = log or (lambda m: print(m, file=sys.stderr))
        self._conn = None
        self._held = False
        self._failures = 0
        self._next_attempt = 0.0
        self._stuck: Optional[threading.Thread] = None
        self._host = socket.gethostname().split(".")[0]
        self._pid = os.getpid()
        self._nonce = os.urandom(3).hex()
        self.app_name = _app_name(self._host, self._pid, self._nonce)
        self.reaped = 0
        self.last_state: Optional[str] = None
        self.last_error = ""

    # -- the one public question ------------------------------------------------
    def state(self) -> str:
        now = self._clock()
        if self._stuck is not None and self._stuck.is_alive():
            return self._report(UNAVAILABLE)      # an abandoned op is still unwinding
        self._stuck = None
        if self._conn is None and now < self._next_attempt:
            return self._report(UNAVAILABLE)
        conn, held = self._conn, self._held
        ok, result = self._bounded(lambda gone: self._step(conn, held, gone), conn)
        if not ok:
            self._fail(result)
            return self._report(UNAVAILABLE)
        # Only the caller's thread adopts the worker's result, and only on time.
        self._conn, self._held, state = result
        self._failures = 0
        return self._report(state)

    def retry_in(self) -> float:
        """Seconds until the next DB attempt (0 when one is allowed now)."""
        return max(0.0, self._next_attempt - self._clock())

    def close(self) -> None:
        """Release the lock and the connection (bounded; never raises)."""
        conn, held = self._conn, self._held
        self._conn, self._held = None, False
        if conn is None:
            return

        def release(_gone):
            if held:
                _unlock(conn, self._key)
            conn.close()
        ok, _ = self._bounded(release, conn)
        if not ok:
            _close_in_background(conn)

    # -- internals ----------------------------------------------------------------
    def _step(self, conn, held, gone: threading.Event):
        """Runs in the worker. Returns (conn, held, state); mutates nothing shared.

        ``gone`` is set when the caller stopped waiting: anything opened after
        that is closed here, so a late connect can never take the lock on a
        connection nobody owns (that would leave every gateway in standby).
        """
        if conn is None:
            conn = self._factory()
            held = False
            if gone.is_set():
                _close_quietly(conn)
                raise TimeoutError("connected after the deadline; discarded")
            # Autocommit: the lock is session-scoped, and without it every probe
            # leaves the session "idle in transaction" for the gateway's lifetime.
            try:
                conn.autocommit = True
            except Exception:
                pass
            with conn.cursor() as cur:            # name the session (see _reap_ghost)
                cur.execute("SELECT set_config('application_name', %s, false)",
                            (self.app_name,))
                cur.fetchone()
        if held:
            with conn.cursor() as cur:            # liveness: a dead conn lost the lock
                cur.execute("SELECT 1")
                cur.fetchone()
            return conn, True, OWNER
        acquired = _try_lock(conn, self._key)
        if not acquired and self._reap_ghost(conn):
            acquired = _try_lock(conn, self._key)
        if acquired:
            if gone.is_set():                      # abandoned mid-acquire: free it
                _close_quietly(conn)               # (session lock dies with the conn)
                raise TimeoutError("lock taken after the deadline; released")
            return conn, True, OWNER
        return conn, False, STANDBY

    def _reap_ghost(self, conn) -> bool:
        """Free the lock from a session this gateway left behind; True if done.

        A stalled tunnel can leave the SERVER side of an abandoned connection
        alive, still holding the session lock: without this, the recovered
        gateway would stand by behind its own ghost until Postgres noticed
        (hours, behind a tunnel). Only _is_own_ghost sessions are terminated.
        """
        k = self._key & 0xFFFFFFFFFFFFFFFF            # bigint key -> (classid, objid)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT a.pid, a.application_name FROM pg_locks l "
                "JOIN pg_stat_activity a ON a.pid = l.pid "
                "WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1 "
                "AND l.classid = %s AND l.objid = %s AND a.pid <> pg_backend_pid()",
                (k >> 32, k & 0xFFFFFFFF))
            holders = cur.fetchall()
        for backend_pid, app in holders:
            if not _is_own_ghost(_parse_app_name(app or ""),
                                 self._host, self._pid, self._nonce):
                return False                          # a real owner: stand by
            with conn.cursor() as cur:            # PG14+: wait up to 5s for it to exit
                cur.execute("SELECT pg_terminate_backend(%s, 5000)", (backend_pid,))
                cur.fetchone()
            self.reaped += 1
            self._log(f"🧹 freed the bot lock from this gateway's dead session "
                      f"(backend {backend_pid}: {app})")
        return bool(holders)

    def _bounded(self, fn, conn):
        """Run fn(gone) in a worker thread joined with op_timeout.

        (True, result) on time; (False, reason) on error or a missed deadline.
        On a miss the socket of ``conn`` is shut down so the worker unblocks,
        and the current connection is dropped.
        """
        box: dict = {}
        gone = threading.Event()

        def work():
            try:
                box["result"] = fn(gone)
            except BaseException as e:            # noqa: BLE001 — reported, never raised
                box["error"] = f"{type(e).__name__}: {e}"

        t = threading.Thread(target=work, name="bot-lock-op", daemon=True)
        t.start()
        t.join(self.op_timeout)
        if t.is_alive():
            gone.set()
            if conn is not None:
                _abort_socket(conn)
            self._stuck = t
            self._drop()
            return False, f"lock DB did not answer within {self.op_timeout:g}s"
        if "error" in box:
            self._drop()
            return False, box["error"]
        return True, box.get("result")

    def _drop(self) -> None:
        conn, self._conn, self._held = self._conn, None, False
        if conn is not None:
            _close_in_background(conn)

    def _fail(self, error: str) -> None:
        self._failures += 1
        self.last_error = error
        delay = min(self.backoff_max, self.backoff_min * (2 ** (self._failures - 1)))
        delay *= 1.0 + 0.1 * self._rand()          # jitter: <=10%, de-syncs gateways
        self._next_attempt = self._clock() + delay

    def _report(self, state: str) -> str:
        if state != self.last_state:
            if state == UNAVAILABLE:
                self._log(f"🔒 bot lock UNAVAILABLE ({self.last_error}) — not polling; "
                          f"retry in {self.retry_in():.0f}s")
            elif state == STANDBY:
                self._log("⏸️  bot lock held by another gateway — standby")
            else:
                self._log("🔓 bot lock acquired — polling")
            self.last_state = state
        return state
