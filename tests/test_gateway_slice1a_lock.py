#!/usr/bin/env python3
"""Slice 1a, P0.1 — the gateway's lock backends.

`lock: file`: a per-user fcntl.flock under <user home>/.local/state/telegram-agents/locks,
created and checked by DESCRIPTOR. `lock: postgres`: the fleet advisory lock, whose
OWN unreachable-database errors (and only those) stand by instead of crashing.

Every test confines the lock dir to a tmpdir (the in-process `user_home` argument) and
stubs bot_locks / psycopg; nothing touches the real home, Postgres or Telegram.

Run: python3 -m pytest tests/test_gateway_slice1a_lock.py -q
"""
import hashlib
import os
import stat
import sys
import time
import types
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "ops" / "scripts"))

from fleet_gateway import daemon as D          # noqa: E402

TOKEN = "123456:slice1a-test-token"
NAME = f"bot-{hashlib.sha256(TOKEN.encode()).hexdigest()[:16]}.lock"


def _mode(p) -> int:
    return stat.S_IMODE(os.lstat(p).st_mode)


def _locks(home) -> Path:
    return Path(home) / ".local" / "state" / "telegram-agents" / "locks"


def _refusal(path) -> str:
    return f"lock dir {path} is not a directory owned by this user"


# ── file lock: name, modes, descriptor discipline ─────────────────────────────

def test_lock_file_name_is_sha256_of_the_token_first_16_hex():
    assert D.file_lock_name(TOKEN) == NAME


def test_umask_000_every_created_dir_is_0700_and_the_file_0600(tmp_path):
    old = os.umask(0)
    try:
        fd = D.acquire_file_lock(TOKEN, str(tmp_path))
    finally:
        os.umask(old)
    try:
        assert fd is not None
        lock = _locks(tmp_path) / NAME
        assert lock.is_file()
        assert _mode(lock) == 0o600
        for p in (tmp_path / ".local", tmp_path / ".local" / "state",
                  tmp_path / ".local" / "state" / "telegram-agents", _locks(tmp_path)):
            assert _mode(p) == 0o700, p
    finally:
        os.close(fd)


def test_preexisting_locks_dir_and_lock_file_modes_are_corrected(tmp_path):
    locks = _locks(tmp_path)
    locks.mkdir(parents=True)
    parent = locks.parent
    os.chmod(parent, 0o755)
    os.chmod(locks, 0o755)
    (locks / NAME).write_text("")
    os.chmod(locks / NAME, 0o644)
    fd = D.acquire_file_lock(TOKEN, str(tmp_path))
    try:
        assert _mode(locks) == 0o700
        assert _mode(locks / NAME) == 0o600
        # A pre-existing PARENT is the user's own: left exactly as it was.
        assert _mode(parent) == 0o755
    finally:
        os.close(fd)


def test_the_lock_file_is_opened_relative_to_the_checked_locks_descriptor(tmp_path, monkeypatch):
    real_open = os.open
    calls = []

    def spy(path, flags, mode=0o777, *, dir_fd=None):
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        calls.append((path, flags, dir_fd, fd))
        return fd

    monkeypatch.setattr(D.os, "open", spy)
    fd = D.acquire_file_lock(TOKEN, str(tmp_path))
    monkeypatch.undo()
    try:
        locks_opens = [c for c in calls if c[0] == "locks"]
        lock_opens = [c for c in calls if c[0] == NAME]
        assert len(locks_opens) == 1 and len(lock_opens) == 1
        checked_fd = locks_opens[0][3]
        assert locks_opens[0][1] & os.O_NOFOLLOW and locks_opens[0][1] & os.O_DIRECTORY
        assert lock_opens[0][2] == checked_fd, "lock file must be opened with dir_fd=<locks fd>"
        assert lock_opens[0][1] & os.O_NOFOLLOW and lock_opens[0][1] & os.O_CREAT
    finally:
        os.close(fd)


def test_symlinked_locks_dir_is_refused_and_its_target_untouched(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.chmod(target, 0o755)
    _locks(tmp_path).parent.mkdir(parents=True)
    os.symlink(target, _locks(tmp_path))
    with pytest.raises(SystemExit) as ei:
        D.acquire_file_lock(TOKEN, str(tmp_path))
    assert str(ei.value) == _refusal(_locks(tmp_path))
    assert _mode(target) == 0o755
    assert list(target.iterdir()) == []


def test_symlinked_lock_file_is_refused(tmp_path):
    locks = _locks(tmp_path)
    locks.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    os.chmod(victim, 0o644)
    os.symlink(victim, locks / NAME)
    with pytest.raises(SystemExit) as ei:
        D.acquire_file_lock(TOKEN, str(tmp_path))
    assert NAME in str(ei.value)
    assert _mode(victim) == 0o644 and victim.read_text() == "keep"


def test_locks_dir_owned_by_another_uid_is_refused_without_any_fchmod(tmp_path, monkeypatch):
    locks = _locks(tmp_path)
    locks.mkdir(parents=True)            # every component pre-exists: only the leaf is checked
    real_fstat = os.fstat

    def other_uid(fd):
        st = real_fstat(fd)
        t = list(st[:10])
        t[4] = st.st_uid + 1             # st_uid
        return os.stat_result(t)

    fchmods = []
    monkeypatch.setattr(D.os, "fstat", other_uid)
    monkeypatch.setattr(D.os, "fchmod", lambda fd, mode: fchmods.append((fd, mode)))
    with pytest.raises(SystemExit) as ei:
        D.acquire_file_lock(TOKEN, str(tmp_path))
    monkeypatch.undo()
    assert str(ei.value) == _refusal(locks)
    assert fchmods == []


def test_file_lock_is_exclusive_and_released_on_close(tmp_path):
    first = D.acquire_file_lock(TOKEN, str(tmp_path))
    assert first is not None
    assert D.acquire_file_lock(TOKEN, str(tmp_path)) is None
    # A different token is a different lock.
    other = D.acquire_file_lock(TOKEN + "x", str(tmp_path))
    assert other is not None
    os.close(other)
    os.close(first)
    again = D.acquire_file_lock(TOKEN, str(tmp_path))
    assert again is not None
    os.close(again)


# ── the user home: passwd, never $HOME / $XDG_STATE_HOME ──────────────────────

def test_default_resolver_uses_passwd_and_ignores_home_and_xdg(tmp_path, monkeypatch):
    import pwd
    pw_home = tmp_path / "pw"
    pw_home.mkdir()
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_dir=str(pw_home)))
    monkeypatch.setenv("HOME", str(tmp_path / "decoy-home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "decoy-xdg"))
    assert D.resolve_user_home() == str(pw_home)
    fd = D.acquire_file_lock(TOKEN, D.resolve_user_home())
    try:
        assert (_locks(pw_home) / NAME).is_file()
        assert not (tmp_path / "decoy-home").exists() and not (tmp_path / "decoy-xdg").exists()
    finally:
        os.close(fd)


def _raise_keyerror(uid):
    raise KeyError(f"getpwuid(): uid not found: {uid}")


def test_unresolvable_home_refuses_with_the_exact_literal(monkeypatch):
    import pwd
    monkeypatch.setattr(pwd, "getpwuid", _raise_keyerror)
    with pytest.raises(SystemExit) as ei:
        D.resolve_user_home()
    assert str(ei.value) == f"cannot resolve the home directory of uid {os.getuid()}"


class _FakeTransport:
    channel = "telegram"
    token = TOKEN
    token_ref = "TEST_BOT_TOKEN"

    def __init__(self, script=None):
        self.offset = 0
        self.polls = 0
        self.script = list(script or [])

    def get_updates(self, timeout=30):
        self.polls += 1
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                raise step
            if callable(step):
                step()
        return []

    def parse(self, raw):
        return None

    def send(self, envelope):
        return True


def test_unresolvable_home_refuses_on_the_lock_path_before_polling(monkeypatch):
    import pwd
    monkeypatch.setattr(pwd, "getpwuid", _raise_keyerror)
    gw = D.Gateway(transport=_FakeTransport(), backends={})
    gw.lock = "file"
    gw.lock_token = TOKEN
    with pytest.raises(SystemExit) as ei:
        gw.run_locked()
    assert str(ei.value) == f"cannot resolve the home directory of uid {os.getuid()}"
    assert gw.transport.polls == 0


class _Stop(BaseException):
    """Ends an otherwise endless run_locked loop from inside a stub."""


def test_lock_file_never_imports_bot_locks_or_psycopg(tmp_path, monkeypatch):
    # A sys.modules entry of None makes any import of that name raise.
    monkeypatch.setitem(sys.modules, "psycopg", None)
    monkeypatch.setitem(sys.modules, "bot_locks", None)

    def stop():
        raise _Stop()

    tr = _FakeTransport(script=[None, stop])
    gw = D.Gateway(transport=tr, backends={})
    gw.lock, gw.lock_token, gw.test_probe_s = "file", TOKEN, 0.01
    with pytest.raises(_Stop):
        gw.run_locked(user_home=str(tmp_path))
    assert tr.polls == 2
    assert (_locks(tmp_path) / NAME).is_file()
    os.close(gw._file_lock_fd)


def test_second_in_process_holder_logs_once_and_takes_over(tmp_path, monkeypatch, capsys):
    holder = D.acquire_file_lock(TOKEN, str(tmp_path))
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) == 3:
            os.close(holder)             # the first process "exits"

    monkeypatch.setattr(D.time, "sleep", fake_sleep)
    gw = D.Gateway(transport=_FakeTransport(), backends={})
    gw.lock, gw.lock_token = "file", TOKEN
    fd = gw._acquire_file_lock(str(tmp_path))
    try:
        assert sleeps == [5.0, 5.0, 5.0], "standby retry is a fixed 5 s"
        err = capsys.readouterr().err
        assert err.count("another telegram-agents process holds this bot") == 1
    finally:
        os.close(fd)


# ── postgres lock: the outage classifier ─────────────────────────────────────

class _OperationalError(Exception):
    sqlstate = None


def _oe(state=None):
    e = _OperationalError(f"stub sqlstate={state}")
    e.sqlstate = state
    return e


@pytest.fixture
def fake_psycopg(monkeypatch):
    mod = types.ModuleType("psycopg")
    mod.OperationalError = _OperationalError
    monkeypatch.setitem(sys.modules, "psycopg", mod)
    return mod


class _Conn:
    def __init__(self, log):
        self.log = log

    def close(self):
        self.log.append("close")


class _Locks:
    """A stand-in bot_locks module: scripted _connect / _try_lock / _unlock."""

    def __init__(self, connect=None, try_lock=None, unlock=None):
        self.closes = []
        self.connects = 0
        self.connect_times = []
        self._c, self._t, self._u = connect, try_lock, unlock

    def module(self):
        m = types.ModuleType("bot_locks")
        m.bot_key = lambda ref, ch: 7
        m._connect = self.connect
        m._try_lock = self.try_lock
        m._unlock = self.unlock
        return m

    def connect(self):
        self.connects += 1
        self.connect_times.append(time.monotonic())
        if self._c:
            r = self._c(self.connects)
            if isinstance(r, BaseException):
                raise r
        return _Conn(self.closes)

    def try_lock(self, conn, key):
        if self._t:
            r = self._t()
            if isinstance(r, BaseException):
                raise r
        return True

    def unlock(self, conn, key):
        if self._u:
            r = self._u()
            if isinstance(r, BaseException):
                raise r


def _pg_gateway(monkeypatch, locks, transport=None):
    monkeypatch.setitem(sys.modules, "bot_locks", locks.module())
    gw = D.Gateway(transport=transport or _FakeTransport(), backends={})
    gw.test_probe_s = 0.01               # healthy cadence: fast
    return gw


def _outage_lines(err: str) -> int:
    return err.count(D.PG_OUTAGE_LINE)


def test_outage_line_literal_is_exact():
    assert D.PG_OUTAGE_LINE == "⏸️  lock database unreachable — standby until it returns"


def test_continuous_outage_logs_at_start_and_every_relog_interval(fake_psycopg, monkeypatch, capsys):
    start = {}

    def connect(n):
        if n == 1:
            return None
        start.setdefault("t", time.monotonic())
        if time.monotonic() - start["t"] >= 2.5:
            return _Stop()
        return _oe(None)

    locks = _Locks(connect=connect)
    gw = _pg_gateway(monkeypatch, locks)
    with pytest.raises(_Stop):
        gw.run_locked(retry_s=0.2, relog_s=1.0)
    assert _outage_lines(capsys.readouterr().err) == 3
    in_first_2s = [t for t in locks.connect_times[1:] if t - start["t"] < 2.0]
    assert len(in_first_2s) <= 11


def test_no_sqlstate_on_the_first_ever_connect_propagates(fake_psycopg, monkeypatch):
    locks = _Locks(connect=lambda n: _oe(None))
    gw = _pg_gateway(monkeypatch, locks)
    with pytest.raises(_OperationalError):
        gw.run_locked(retry_s=0.01)


@pytest.mark.parametrize("state", ["57P01", "57P02", "57P03"])
def test_try_lock_shutdown_states_stand_by_and_close_the_connection(fake_psycopg, monkeypatch,
                                                                    capsys, state):
    locks = _Locks(connect=lambda n: _Stop() if n > 3 else None,
                   try_lock=lambda: _oe(state))
    gw = _pg_gateway(monkeypatch, locks)
    with pytest.raises(_Stop):
        gw.run_locked(retry_s=0.01)
    assert locks.closes == ["close"] * 3, "every standby cycle closes its lock connection"
    assert _outage_lines(capsys.readouterr().err) == 1
    assert gw.transport.polls == 0


@pytest.mark.parametrize("err", [_oe("28P01"), _oe("28000"), _oe("3D000"),
                                 RuntimeError("bug in bot_locks")],
                         ids=["28P01", "28000", "3D000", "RuntimeError"])
def test_try_lock_other_errors_propagate(fake_psycopg, monkeypatch, err):
    locks = _Locks(try_lock=lambda: err)
    gw = _pg_gateway(monkeypatch, locks)
    with pytest.raises(type(err)) as ei:
        gw.run_locked(retry_s=0.01)
    assert ei.value is err


def test_unlock_57P02_mid_cycle_stands_by(fake_psycopg, monkeypatch, capsys):
    locks = _Locks(connect=lambda n: _Stop() if n > 2 else None,
                   unlock=lambda: _oe("57P02"))
    gw = _pg_gateway(monkeypatch, locks)
    with pytest.raises(_Stop):
        gw.run_locked(retry_s=0.01)
    assert gw.transport.polls == 2
    assert _outage_lines(capsys.readouterr().err) == 1


def test_operational_error_inside_poll_once_propagates(fake_psycopg, monkeypatch):
    boom = _oe("57P01")
    gw = _pg_gateway(monkeypatch, _Locks())
    monkeypatch.setattr(gw, "poll_once", lambda: (_ for _ in ()).throw(boom))
    with pytest.raises(_OperationalError) as ei:
        gw.run_locked(retry_s=0.01)
    assert ei.value is boom


def test_poll_once_error_wins_over_an_unlock_57P02(fake_psycopg, monkeypatch):
    boom = _oe(None)
    gw = _pg_gateway(monkeypatch, _Locks(unlock=lambda: _oe("57P02")))
    monkeypatch.setattr(gw, "poll_once", lambda: (_ for _ in ()).throw(boom))
    with pytest.raises(_OperationalError) as ei:
        gw.run_locked(retry_s=0.01)
    assert ei.value is boom


def test_outage_then_recovery_logs_once_and_a_second_outage_logs_again(fake_psycopg,
                                                                       monkeypatch, capsys):
    # connect: ok, 3× down, ok, ok, 2× down, then stop.
    plan = {1: None, 2: _oe(), 3: _oe(), 4: _oe(), 5: None, 6: None, 7: _oe(), 8: _oe()}
    locks = _Locks(connect=lambda n: plan.get(n, _Stop()))
    gw = _pg_gateway(monkeypatch, locks)
    with pytest.raises(_Stop):
        gw.run_locked(retry_s=0.01)      # default relog_s (600 s)
    assert gw.transport.polls == 3, "polling resumes after the outage"
    assert _outage_lines(capsys.readouterr().err) == 2


def test_classifier_table(fake_psycopg):
    for state in ("57P01", "57P02", "57P03"):
        assert D.lock_unreachable(_oe(state), connected_once=False)
    assert D.lock_unreachable(_oe(None), connected_once=True)
    assert not D.lock_unreachable(_oe(None), connected_once=False)
    for state in ("28P01", "28000", "3D000"):
        assert not D.lock_unreachable(_oe(state), connected_once=True)
    assert not D.lock_unreachable(RuntimeError("x"), connected_once=True)
