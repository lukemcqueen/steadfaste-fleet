"""Tests for ops/scripts/security/pg_role_access.py (read-only TCP role check)."""
import importlib.util
import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "pg_role_access", REPO_ROOT / "ops" / "scripts" / "security" / "pg_role_access.py")
pra = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pra)

SECRET = "s3cr3t-never-printed"


class _Err(Exception):
    def __init__(self, msg, sqlstate=None):
        super().__init__(msg)
        self.sqlstate = sqlstate


class _Cur:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql):
        self.conn.executed.append(sql)
        outcome = self.conn.db.privs.get((self.conn.user, "ddl" if "CREATE" in sql else "write"))
        if outcome == "allow":
            return
        if outcome == "boom":
            raise _Err("server closed the connection unexpectedly")
        raise _Err("permission denied", sqlstate="42501")


class _Conn:
    def __init__(self, db, user):
        self.db, self.user, self.executed, self.rolled_back, self.closed = db, user, [], 0, False

    def cursor(self):
        return _Cur(self)

    def rollback(self):
        self.rolled_back += 1
        if self.db.rollback_fails:
            raise _Err("server closed the connection unexpectedly")

    def close(self):
        self.closed = True


class FakePG:
    """Models a server where pg_hba demands scram for every role."""
    def __init__(self, passwords=None, privs=None, open_hba=False, down=False):
        self.passwords = passwords or {}          # role -> password set on the server
        self.privs = privs or {}                  # (role, "ddl"|"write") -> allow|deny|boom
        self.open_hba, self.down = open_hba, down
        self.rollback_fails = False
        self.conns, self.calls = [], []

    def connect(self, **kw):
        self.calls.append(kw)
        if self.down:
            raise _Err("connection to server failed: Connection refused")
        user = kw["user"]
        supplied = kw.get("password") or ""
        pf = kw.get("passfile")
        if not supplied and pf and os.path.exists(pf):
            for line in Path(pf).read_text().splitlines():
                f = pra._split_pgpass(line)
                if len(f) == 5 and f[3] in (user, "*"):
                    supplied = f[4]
        if not self.open_hba:
            if not supplied:
                raise _Err("fe_sendauth: no password supplied")
            if self.passwords.get(user) != supplied:
                raise _Err(f'password authentication failed for user "{user}"')
        c = _Conn(self, user)
        self.conns.append(c)
        return c


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PGPASSFILE", str(tmp_path / ".pgpass"))
    return tmp_path


def _pgpass(home, lines, mode=0o600):
    p = home / ".pgpass"
    p.write_text("".join(l + "\n" for l in lines))
    os.chmod(p, mode)
    return p


ROLES = ("mycortex_mem_reader", "mycortex_mem_writer")
GOOD_LINES = [f"127.0.0.1:15432:mycortex:{r}:{SECRET}" for r in ROLES]
GOOD_PRIVS = {("mycortex_mem_reader", "ddl"): "deny", ("mycortex_mem_reader", "write"): "deny",
              ("mycortex_mem_writer", "ddl"): "deny"}


def _ready_db():
    return FakePG(passwords={r: SECRET for r in ROLES}, privs=dict(GOOD_PRIVS))


def test_all_ready_exits_0_and_rolls_back_every_probe(home, capsys):
    _pgpass(home, GOOD_LINES)
    db = _ready_db()
    rep = pra.run_check(ROLES, psycopg=db)
    assert rep["exit_code"] == 0, rep
    for r in rep["roles"]:
        assert all(r[k][0] == pra.PASS for k in ("entry", "login", "no_pw", "separation"))
    for c in db.conns:
        assert c.rolled_back >= len(c.executed) and c.closed
    reader = next(c for c in db.conns if c.user == "mycortex_mem_reader")
    assert len(reader.executed) == 2               # DDL + write probe
    writer = next(c for c in db.conns if c.user == "mycortex_mem_writer")
    assert len(writer.executed) == 1               # DDL only


def test_todays_state_no_pgpass_no_passwords_fails(home):
    """The live state on 2026-12-05: no pgpass, roles without passwords."""
    rep = pra.run_check(ROLES, psycopg=FakePG())
    assert rep["exit_code"] == 1
    assert rep["pgpass"][0] == pra.FAIL
    for r in rep["roles"]:
        assert r["entry"][0] == pra.FAIL and r["login"][0] == pra.FAIL
        assert r["no_pw"][0] == pra.PASS


@pytest.mark.parametrize("mode", [0o640, 0o644, 0o604, 0o660, 0o666])
def test_pgpass_with_group_or_other_bits_fails(home, mode):
    _pgpass(home, GOOD_LINES, mode=mode)
    rep = pra.run_check(ROLES, psycopg=_ready_db())
    assert rep["pgpass"][0] == pra.FAIL and rep["exit_code"] == 1


def test_pgpass_symlink_is_not_a_regular_file(home, tmp_path):
    real = _pgpass(tmp_path, GOOD_LINES)
    (home / ".pgpass").unlink()
    link = home / ".pgpass"
    os.symlink(real, link)
    assert pra.check_pgpass(link)[0] == pra.FAIL


def test_open_hba_passwordless_login_fails_the_check(home):
    _pgpass(home, GOOD_LINES)
    db = _ready_db()
    db.open_hba = True
    rep = pra.run_check(ROLES, psycopg=db)
    assert rep["exit_code"] == 1
    assert all(r["no_pw"][0] == pra.FAIL for r in rep["roles"])


@pytest.mark.parametrize("who,kind", [("mycortex_mem_reader", "write"),
                                      ("mycortex_mem_reader", "ddl"),
                                      ("mycortex_mem_writer", "ddl")])
def test_privilege_leak_fails_separation(home, who, kind):
    _pgpass(home, GOOD_LINES)
    db = _ready_db()
    db.privs[(who, kind)] = "allow"
    rep = pra.run_check(ROLES, psycopg=db)
    r = next(x for x in rep["roles"] if x["role"] == who)
    assert r["separation"][0] == pra.FAIL and rep["exit_code"] == 1
    assert all(c.rolled_back for c in db.conns if c.executed)   # still rolled back


def test_unexpected_probe_error_is_unknown_not_pass(home):
    _pgpass(home, GOOD_LINES)
    db = _ready_db()
    db.privs[("mycortex_mem_writer", "ddl")] = "boom"
    rep = pra.run_check(ROLES, psycopg=db)
    w = next(x for x in rep["roles"] if x["role"] == "mycortex_mem_writer")
    assert w["separation"][0] == pra.UNKNOWN and rep["exit_code"] == 2


def test_denied_probe_with_failed_rollback_is_unknown_not_pass(home):
    _pgpass(home, GOOD_LINES)
    db = _ready_db()
    db.rollback_fails = True
    rep = pra.run_check(ROLES, psycopg=db)
    for r in rep["roles"]:
        assert r["separation"][0] == pra.UNKNOWN, r
        assert "rollback failed" in r["separation"][1]
    assert rep["exit_code"] == 2


def test_allowed_probe_with_failed_rollback_is_still_fail(home):
    """A statement that was ALLOWED is a proven leak: FAIL, and the failed
    rollback is named, never hidden."""
    _pgpass(home, GOOD_LINES)
    db = _ready_db()
    db.privs[("mycortex_mem_writer", "ddl")] = "allow"
    db.rollback_fails = True
    rep = pra.run_check(ROLES, psycopg=db)
    w = next(x for x in rep["roles"] if x["role"] == "mycortex_mem_writer")
    assert w["separation"][0] == pra.FAIL and "rollback failed" in w["separation"][1]
    assert rep["exit_code"] == 1


def test_attempt_denied_direct_cases():
    db = _ready_db()
    c = _Conn(db, "mycortex_mem_reader")
    assert pra._attempt_denied(c, pra.WRITE_PROBE)[0] == pra.PASS
    db.rollback_fails = True
    assert pra._attempt_denied(c, pra.WRITE_PROBE)[0] == pra.UNKNOWN
    db.privs[("mycortex_mem_reader", "write")] = "boom"
    assert pra._attempt_denied(c, pra.WRITE_PROBE)[0] == pra.UNKNOWN


def test_unreadable_pgpass_is_unknown_not_fail_or_pass(home, monkeypatch):
    """stat() passes (0600, owned) but the read fails: cannot inspect -> UNKNOWN
    (exit 2), distinct from a definite FAIL like a missing file."""
    p = _pgpass(home, GOOD_LINES)
    real = Path.read_text

    def deny(self, *a, **k):
        if self == p:
            raise PermissionError("denied")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", deny)
    rep = pra.run_check(ROLES, psycopg=_ready_db())
    assert rep["pgpass"][0] == pra.UNKNOWN and "could not be read" in rep["pgpass"][1]
    assert all(r["entry"][0] == pra.UNKNOWN for r in rep["roles"])
    assert rep["exit_code"] == 2


def test_pgpass_vanishing_between_stat_and_read_is_unknown(home, monkeypatch):
    p = _pgpass(home, GOOD_LINES)
    real = Path.read_text

    def vanish(self, *a, **k):
        if self == p:
            p.unlink()
            raise FileNotFoundError(str(p))
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", vanish)
    rep = pra.run_check(ROLES, psycopg=_ready_db())
    # The file could not be inspected -> UNKNOWN, never PASS ...
    assert rep["pgpass"][0] == pra.UNKNOWN
    assert all(r["entry"][0] == pra.UNKNOWN for r in rep["roles"])
    # ... and with the file now gone, the pgpass login really fails: a definite
    # gap (FAIL) outranks "cannot determine", so the exit code is 1, not 0 or 2.
    assert all(r["login"][0] == pra.FAIL for r in rep["roles"])
    assert rep["exit_code"] == 1


def test_real_unreadable_pgpass_file(home):
    """A real file with mode 0000: stat() shows no group/other bits, but this
    user cannot read it. Never PASS. (Skipped when running as root, which can
    read anything.)"""
    if os.geteuid() == 0:
        pytest.skip("root can read mode-0000 files")
    p = _pgpass(home, GOOD_LINES, mode=0o000)
    try:
        rep = pra.run_check(ROLES, psycopg=_ready_db())
    finally:
        os.chmod(p, 0o600)
    assert rep["pgpass"][0] == pra.UNKNOWN and rep["exit_code"] == 2


def test_server_down_is_unknown_not_pass(home):
    _pgpass(home, GOOD_LINES)
    db = _ready_db()
    db.down = True
    rep = pra.run_check(ROLES, psycopg=db)
    assert rep["exit_code"] == 2
    for r in rep["roles"]:
        assert r["login"][0] == pra.UNKNOWN and r["no_pw"][0] == pra.UNKNOWN


def test_wrong_password_in_pgpass_fails_login(home):
    _pgpass(home, [l.replace(SECRET, "wrong") for l in GOOD_LINES])
    rep = pra.run_check(ROLES, psycopg=_ready_db())
    assert all(r["login"][0] == pra.FAIL for r in rep["roles"]) and rep["exit_code"] == 1


_REAL_RUN_CHECK = pra.run_check


@pytest.mark.parametrize("state", ["ready", "wrong-password", "no-pgpass"])
def test_password_never_in_output_or_report(home, capsys, monkeypatch, state):
    if state != "no-pgpass":
        _pgpass(home, GOOD_LINES if state == "ready"
                else [l.replace(SECRET, SECRET + "x") for l in GOOD_LINES])
    db = _ready_db()
    monkeypatch.setattr(pra, "run_check", lambda roles: _REAL_RUN_CHECK(roles, psycopg=db))
    for argv in (["--check"], ["--check", "--json"]):
        pra.main(argv)
    out = capsys.readouterr()
    assert SECRET not in out.out and SECRET not in out.err


def test_no_password_probe_never_reads_the_real_pgpass(home):
    _pgpass(home, GOOD_LINES)
    db = _ready_db()
    pra.run_check(ROLES, psycopg=db)
    nopw = [c for c in db.calls if c.get("password") == ""]
    assert nopw and all(c["passfile"] != str(home / ".pgpass") for c in nopw)


@pytest.mark.parametrize("text,expected", [
    ("127.0.0.1:15432:mycortex:mycortex_mem_reader:x", True),
    ("*:*:*:*:x", True),
    ("localhost:15432:mycortex:mycortex_mem_reader:x", False),     # host must match as given
    ("127.0.0.1:15433:mycortex:mycortex_mem_reader:x", False),
    ("127.0.0.1:15432:mycortex:mycortex_mem_reader:", False),       # empty password
    ("127.0.0.1:15432:mycortex:other:x", False),
    ("# 127.0.0.1:15432:mycortex:mycortex_mem_reader:x", False),
    ("127.0.0.1:15432:mycortex:mycortex_mem_reader:pa\\:ss", True),  # escaped colon
    ("too:few:fields", False),
])
def test_pgpass_matching(text, expected):
    assert pra.pgpass_has_entry(text, "mycortex_mem_reader") is expected


def test_missing_driver_fails(home, monkeypatch):
    import builtins
    real = builtins.__import__

    def no_pg(name, *a, **k):
        if name == "psycopg":
            raise ImportError("no psycopg")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no_pg)
    rep = pra.run_check(ROLES)
    assert rep["driver"][0] == pra.FAIL and rep["exit_code"] == 1


@pytest.mark.skipif(os.environ.get("FLEET_PG_LIVE") != "1",
                    reason="set FLEET_PG_LIVE=1 to check the live DB over TCP")
def test_live_passwordless_login_is_refused():
    """Live, read-only: a TCP login without a password is refused by auth for
    each agent role (pg_hba requires a password on the published port)."""
    rep = pra.run_check(ROLES)
    assert rep["driver"][0] == pra.PASS
    for r in rep["roles"]:
        assert r["no_pw"][0] == pra.PASS, r


# ── live, read-only, real libpq + real server; no credentials needed ─────────

_LIVE = pytest.mark.skipif(os.environ.get("FLEET_PG_LIVE") != "1",
                           reason="set FLEET_PG_LIVE=1 to check the live DB over TCP")


def _live_connect_error(passfile):
    import psycopg
    try:
        psycopg.connect(host=pra.HOST, port=pra.PORT, dbname=pra.DB,
                        user="mycortex_mem_reader", passfile=str(passfile),
                        connect_timeout=5).close()
    except psycopg.OperationalError as e:
        return str(e).lower()
    return ""


@_LIVE
def test_live_matching_pgpass_entry_is_the_credential_sent(tmp_path):
    """A 0600 pgpass with a BOGUS password for the role: the server reports a
    password authentication failure, so libpq really read and SENT that entry
    (with no usable entry, libpq would say 'no password supplied')."""
    pf = tmp_path / "pgpass"
    pf.write_text(f"{pra.HOST}:{pra.PORT}:{pra.DB}:mycortex_mem_reader:bogus-not-real\n")
    os.chmod(pf, 0o600)
    assert pra.pgpass_has_entry(pf.read_text(), "mycortex_mem_reader")
    assert "password authentication failed" in _live_connect_error(pf)


@_LIVE
@pytest.mark.parametrize("mode", [0o640, 0o644])
def test_live_libpq_ignores_group_readable_pgpass(tmp_path, mode):
    """The same file with group/other bits: libpq ignores it (no password is
    sent), and our check FAILs it too, so the two agree."""
    pf = tmp_path / "pgpass"
    pf.write_text(f"{pra.HOST}:{pra.PORT}:{pra.DB}:mycortex_mem_reader:bogus-not-real\n")
    os.chmod(pf, mode)
    assert "no password supplied" in _live_connect_error(pf)
    assert pra.check_pgpass(pf)[0] == pra.FAIL


@_LIVE
def test_live_host_matching_is_literal(tmp_path):
    """An entry for 'localhost' is NOT used when connecting to 127.0.0.1, which
    is what pgpass_has_entry mirrors (it returns False for it)."""
    line = f"localhost:{pra.PORT}:{pra.DB}:mycortex_mem_reader:bogus-not-real\n"
    pf = tmp_path / "pgpass"
    pf.write_text(line)
    os.chmod(pf, 0o600)
    assert not pra.pgpass_has_entry(line, "mycortex_mem_reader")
    assert "no password supplied" in _live_connect_error(pf)
