"""The fleet gateway survives a lock-DB outage instead of crash-looping (cycle 12331).

Before: run_locked opened a Postgres connection per poll and let any DB error
escape, so the process exited, launchd/systemd restarted it every 5-15s, and
each restart re-published the / menu (~900 restarts per gateway on titus,
Telegram 429s). Now the lock is held for the process lifetime
(bot_locks.HeldBotLock), an outage is a state with a capped backoff, every DB
operation has a client-side deadline, and the menu is published only when it
changed.

Hermetic: fake connections, an injected clock, stub gateways. No DB, no network.
Depends on ops/scripts/bot_locks.py, ops/scripts/fleet_gateway/daemon.py and
core/fleet_bus/queue.py from the same commit.
"""
import importlib.util
import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "ops" / "scripts"))
sys.path.insert(0, str(_REPO / "ops" / "scripts" / "fleet_gateway"))

import bot_locks as LOCKS                    # noqa: E402
import fleet_gateway.daemon as DAEMON        # noqa: E402


# ── fakes ─────────────────────────────────────────────────────────────────────
class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.result = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.conn.calls.append(sql)
        if self.conn.dead:
            raise ConnectionError("server closed the connection")
        if "SELECT 1" == sql:
            if self.conn.block is not None:
                self.conn.block.wait()          # a stalled tunnel: never answers
                raise ConnectionError("socket shut down")
            self.result = 1
        elif "pg_try_advisory_lock" in sql:
            key = params[0]
            owner = self.conn.held.get(key)
            self.result = owner is None or owner is self.conn
            if self.result:
                self.conn.held[key] = self.conn
        elif "pg_advisory_unlock" in sql:
            self.conn.held.pop(params[0], None)
            self.result = True
        elif "set_config('application_name'" in sql:
            self.conn.app = params[0]
            self.result = params[0]
        elif "FROM pg_locks" in sql:
            hi, lo = params
            key = (hi << 32) | lo
            if key >= 1 << 63:
                key -= 1 << 64
            owner = self.conn.held.get(key)
            self.rows = [] if owner is None or owner is self.conn else [(owner.pid, owner.app)]
        elif "pg_terminate_backend" in sql:
            victim = next((c for c in self.conn.held.values() if c.pid == params[0]), None)
            if victim is not None:
                victim.close()
            self.result = victim is not None

    def fetchone(self):
        return (self.result,)

    def fetchall(self):
        return self.rows


class Conn:
    _pids = iter(range(5000, 10**6))

    def __init__(self, held, app=""):
        self.held = held
        self.app = app
        self.pid = next(Conn._pids)
        self.calls = []
        self.dead = False
        self.block = None
        self.closed = False

    def cursor(self):
        return Cursor(self)

    def close(self):
        self.closed = True
        for k in [k for k, v in self.held.items() if v is self]:
            del self.held[k]                    # session lock dies with the connection


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _lock(factory, clock, **kw):
    kw.setdefault("rand", lambda: 0.0)
    return LOCKS.HeldBotLock(factory, 42, clock=clock, log=lambda m: None, **kw)


def _refused():
    raise ConnectionRefusedError("connection refused 127.0.0.1:15432")


# ── HeldBotLock ───────────────────────────────────────────────────────────────
def test_db_down_is_unavailable_not_an_exception():
    lock = _lock(_refused, Clock())
    assert lock.state() == "unavailable"
    assert "refused" in lock.last_error


def test_backoff_grows_and_caps_at_a_minute():
    clock = Clock()
    lock = _lock(_refused, clock)
    seen = []
    for _ in range(7):
        assert lock.state() == "unavailable"
        seen.append(round(lock.retry_in()))
        clock.t += lock.retry_in()
    assert seen == [5, 10, 20, 40, 60, 60, 60]


def test_no_db_attempt_before_the_retry_time():
    calls = []
    clock = Clock()
    lock = _lock(lambda: calls.append(1) or _refused(), clock)
    lock.state()
    lock.state()
    clock.t += 1
    lock.state()
    assert len(calls) == 1


def test_recovery_is_noticed_within_the_cap_plus_jitter():
    held, up = {}, {"ok": False}
    clock = Clock()

    def factory():
        if not up["ok"]:
            _refused()
        return Conn(held)
    lock = _lock(factory, clock, rand=lambda: 1.0)   # worst-case jitter
    for _ in range(10):                               # a long outage: backoff at its cap
        lock.state()
        clock.t += lock.retry_in()
    lock.state()
    up["ok"] = True                                   # DB back right after a failed try
    waited = 0.0
    while lock.state() != "owner":
        step = max(DAEMON.DEFAULT_POLL_SECONDS, lock.retry_in())
        clock.t += step
        waited += step
    assert waited <= 66.0


def test_owner_then_standby_for_a_second_gateway():
    held = {}
    a = _lock(lambda: Conn(held), Clock())
    b = _lock(lambda: Conn(held), Clock())
    assert a.state() == "owner"
    assert b.state() == "standby"
    a.close()
    assert b.state() == "owner"


def test_owner_probes_one_connection_instead_of_reconnecting():
    held, made = {}, []

    def factory():
        c = Conn(held)
        made.append(c)
        return c
    lock = _lock(factory, Clock())
    for _ in range(5):
        assert lock.state() == "owner"
    assert len(made) == 1
    assert made[0].calls.count("SELECT 1") == 4


def test_a_dead_connection_is_never_reported_as_owner():
    held, made = {}, []
    clock = Clock()

    def factory():
        c = Conn(held)
        made.append(c)
        return c
    lock = _lock(factory, clock)
    assert lock.state() == "owner"
    made[0].dead = True
    assert lock.state() == "unavailable"
    clock.t += lock.retry_in()
    assert lock.state() == "owner"
    assert len(made) == 2


def test_a_stalled_probe_is_bounded_by_the_client(monkeypatch):
    """ADV-12331-1: a half-open tunnel never errors; the client deadline must."""
    held, made = {}, []
    aborted = []
    monkeypatch.setattr(LOCKS, "_abort_socket",
                        lambda conn: (aborted.append(conn), conn.block.set()))

    def factory():
        c = Conn(held)
        made.append(c)
        return c
    lock = _lock(factory, Clock(), op_timeout=0.2)
    assert lock.state() == "owner"
    made[0].block = threading.Event()
    t0 = time.monotonic()
    assert lock.state() == "unavailable"
    assert time.monotonic() - t0 < 2.0
    assert aborted == [made[0]]
    assert "did not answer" in lock.last_error


def test_a_connect_that_lands_after_the_deadline_is_discarded():
    """A late connect must not take the lock on a connection nobody owns."""
    held, made = {}, []
    release = threading.Event()

    def slow():
        release.wait(5)
        c = Conn(held)
        made.append(c)
        return c
    lock = _lock(slow, Clock(), op_timeout=0.1)
    assert lock.state() == "unavailable"
    release.set()
    deadline = time.monotonic() + 3
    while not made or not made[0].closed:
        assert time.monotonic() < deadline, "late connection was never closed"
        time.sleep(0.01)
    assert held == {}


def test_close_releases_the_lock():
    held = {}
    lock = _lock(lambda: Conn(held), Clock())
    lock.state()
    assert 42 in held
    lock.close()
    assert held == {}


def test_botlock_surfaces_the_real_error_not_unboundlocal():
    class Broken:
        def cursor(self):
            raise ConnectionError("lost")

        def close(self):
            pass
    with pytest.raises(ConnectionError):
        with LOCKS.BotLock(lambda: Broken(), 1):
            pass


def test_lock_connections_carry_a_connect_timeout_and_keepalives(monkeypatch):
    seen = {}
    fake = types.ModuleType("psycopg")
    fake.connect = lambda **kw: seen.update(kw) or object()
    monkeypatch.setitem(sys.modules, "psycopg", fake)
    monkeypatch.setenv("FLEET_BUS_PG_USER", "u")
    monkeypatch.setenv("FLEET_BUS_PG_PASS", "p")
    spec = importlib.util.spec_from_file_location(
        "q_under_test", _REPO / "core" / "fleet_bus" / "queue.py")
    q = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(q)
    q._connect(**LOCKS.LOCK_CONN_OPTS)
    assert seen["connect_timeout"] == 10 and seen["keepalives"] == 1
    seen.clear()
    q._connect()
    assert "connect_timeout" not in seen          # other callers unchanged


# ── the run loop ──────────────────────────────────────────────────────────────
class FakeLock:
    def __init__(self, state, retry=0.0):
        self._state, self._retry = state, retry

    def state(self):
        return self._state

    def retry_in(self):
        return self._retry


def _gw(drain_raises=False):
    gw = types.SimpleNamespace(polls=0, drains=0, STANDBY_RECHECK_S=15.0,
                               TYPING_REFRESH_S=4.0)
    gw.poll_once = lambda: setattr(gw, "polls", gw.polls + 1)
    gw._refresh_typing = lambda: None
    gw._poll_delay = lambda: 1.0

    def drain():
        gw.drains += 1
        if drain_raises:
            raise OSError("bus down")
    gw.drain_outbound = drain
    return gw


def _step(gw, lock):
    return DAEMON.Gateway._locked_step(gw, lock)


def test_owner_polls_and_delivers():
    gw = _gw()
    assert _step(gw, FakeLock("owner")) == 1.0
    assert (gw.polls, gw.drains) == (1, 1)


def test_unavailable_does_not_poll_but_keeps_delivering_replies():
    gw = _gw()
    assert _step(gw, FakeLock("unavailable", retry=20)) == 20
    assert (gw.polls, gw.drains) == (0, 1)


def test_standby_neither_polls_nor_drains():
    gw = _gw()
    assert _step(gw, FakeLock("standby")) == 15.0
    assert (gw.polls, gw.drains) == (0, 0)


def test_a_bus_fault_does_not_end_the_loop():
    gw = _gw(drain_raises=True)
    _step(gw, FakeLock("owner"))                  # must not raise


def test_run_locked_survives_a_lock_db_outage(monkeypatch):
    """End to end over the real HeldBotLock: DB refused, then up."""
    held, up = {}, {"ok": False}

    def factory():
        if not up["ok"]:
            _refused()
        return Conn(held)
    # run_locked does `import bot_locks`: make that THIS module object (another
    # test file installs its own copy under the same sys.modules name).
    monkeypatch.setitem(sys.modules, "bot_locks", LOCKS)
    monkeypatch.setattr(LOCKS, "_connect", factory)
    gw = _gw()
    gw.transport = types.SimpleNamespace(token_ref="T", channel="telegram")
    gw._locked_step = lambda lock: DAEMON.Gateway._locked_step(gw, lock)
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) == 2:
            up["ok"] = True
        if len(sleeps) == 6:
            raise KeyboardInterrupt
    monkeypatch.setattr(DAEMON.time, "sleep", fake_sleep)
    monkeypatch.setattr(DAEMON, "_TypingKeeper",
                        lambda *a: types.SimpleNamespace(start=lambda: None))
    real = LOCKS.HeldBotLock
    monkeypatch.setattr(LOCKS, "HeldBotLock",     # no real-time backoff in a unit test
                        lambda f, k: real(f, k, backoff_min=0.0, backoff_max=0.0,
                                          log=lambda m: None))
    with pytest.raises(KeyboardInterrupt):
        DAEMON.Gateway.run_locked(gw)
    assert gw.polls >= 1, "never recovered to polling"
    assert held == {}, "lock not released on exit"


# ── the / menu ────────────────────────────────────────────────────────────────
def _menu_gw(tmp_path, ok=True):
    sent = []
    gw = types.SimpleNamespace(menu=[("new", "New session")],
                               menu_state_path=tmp_path / "gateway-menu-T.json")
    gw.transport = types.SimpleNamespace(
        set_commands=lambda m: sent.append(list(m)) or ok)
    return gw, sent


def test_menu_is_not_republished_on_every_restart(tmp_path):
    gw, sent = _menu_gw(tmp_path)
    assert DAEMON.publish_menu(gw, now=1000) is True
    assert DAEMON.publish_menu(gw, now=1060) is False
    assert len(sent) == 1


def test_a_changed_menu_is_published(tmp_path):
    gw, sent = _menu_gw(tmp_path)
    DAEMON.publish_menu(gw, now=1000)
    gw.menu = [("new", "New session"), ("model", "Switch model")]
    assert DAEMON.publish_menu(gw, now=1001) is True
    assert len(sent) == 2


def test_the_menu_is_refreshed_daily(tmp_path):
    gw, sent = _menu_gw(tmp_path)
    DAEMON.publish_menu(gw, now=1000)
    assert DAEMON.publish_menu(gw, now=1000 + DAEMON.MENU_REPUBLISH_S + 1) is True


def test_a_refused_publish_is_not_recorded(tmp_path):
    gw, sent = _menu_gw(tmp_path, ok=False)
    assert DAEMON.publish_menu(gw, now=1000) is False
    assert not gw.menu_state_path.exists()
    gw.transport.set_commands = lambda m: True
    assert DAEMON.publish_menu(gw, now=1001) is True


def test_a_corrupt_record_means_publish(tmp_path):
    gw, sent = _menu_gw(tmp_path)
    gw.menu_state_path.write_text("{not json")
    assert DAEMON.publish_menu(gw, now=1000) is True
    assert json.loads(gw.menu_state_path.read_text())["at"] == 1000


# ── ghosts: a stalled tunnel can leave our own server session holding the lock ─
def _ghost(held, key, app):
    g = Conn(held, app=app)
    held[key] = g
    return g


def test_own_abandoned_session_is_reaped_then_acquired():
    held = {}
    lock = _lock(lambda: Conn(held), Clock())
    ghost = _ghost(held, 42, lock.app_name)           # same host, same pid, same bot
    assert lock.state() == "owner"
    assert ghost.closed and lock.reaped == 1


def test_a_dead_process_of_this_host_is_reaped(monkeypatch):
    held = {}
    lock = _lock(lambda: Conn(held), Clock())
    monkeypatch.setattr(LOCKS, "_pid_alive", lambda pid: pid != 999999)
    app = LOCKS._app_name(lock._host, 999999, "abc123")
    ghost = _ghost(held, 42, app)
    assert lock.state() == "owner"
    assert ghost.closed


@pytest.mark.parametrize("who", ["live process", "other host", "foreign app",
                                 "sibling lock in this process"])
def test_a_real_owner_is_never_terminated(monkeypatch, who):
    held = {}
    lock = _lock(lambda: Conn(held), Clock())
    monkeypatch.setattr(LOCKS, "_pid_alive", lambda pid: True)
    app = {"live process": LOCKS._app_name(lock._host, 1, "abc123"),
           "other host": LOCKS._app_name("otherhost", lock._pid, lock._nonce),
           "foreign app": "psql",
           "sibling lock in this process": LOCKS._app_name(lock._host, lock._pid,
                                                           "000000")}[who]
    owner = _ghost(held, 42, app)
    assert lock.state() == "standby"
    assert not owner.closed and lock.reaped == 0


def test_app_name_round_trips_and_fits_postgres():
    worst = LOCKS._app_name("a" * 60, 4194304, "abcdef")
    assert len(worst.encode()) <= 63
    assert LOCKS._parse_app_name(worst) == {"pid": "4194304", "n": "abcdef",
                                            "host": "a" * 20}
    assert LOCKS._parse_app_name("psql") == {}
