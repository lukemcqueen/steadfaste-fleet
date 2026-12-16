#!/usr/bin/env python3
"""Check (read-only) that agent DB roles work over TCP without Docker.

Phase A of docs/plans/container-socket-isolation.md moves agent database
access from running psql inside the container through the Docker CLI (which
needs the root-equivalent Docker socket) to psycopg
over the published loopback port with per-role passwords in ~/.pgpass. This
tool is the gate for that move: it reports whether the TCP path is ready and
safe, and it never changes anything.

  pg_role_access.py --check [--role R ...] [--json]

Checks, per run:
  driver      psycopg is importable
  pgpass      ~/.pgpass (or $PGPASSFILE) exists, is a regular file owned by
              this user, and grants NO group/other permission (0600 or tighter)
Per role:
  entry       a pgpass line matches host/port/db/role (password never shown)
  login       a TCP login as the role, using the pgpass, succeeds
  no_pw       a TCP login as the role WITHOUT a password is refused by auth
              (proves pg_hba requires a password on this path)
  separation  the reader roles cannot write, and no app role can run DDL
              (each attempt runs in a transaction that is always rolled back)

Verification scope: the hermetic tests pin this logic against a fake server.
Against the REAL server and real libpq (FLEET_PG_LIVE=1, no credentials needed):
a passwordless login is refused; the pgpass entry that matches is the
credential libpq actually sends; libpq ignores a group-readable pgpass; and
host matching is literal. The login, separation and rollback paths need real
role credentials, which only A2 `--apply` creates. Their real-server tests ship
with `--apply` and must pass before it runs anywhere.

Exit codes: 0 every check passed; 1 at least one check FAILED (a gap);
2 a check could not be determined (e.g. connection error, unexpected error).
A FAIL and an undetermined result are never read as passing.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path

HOST = "127.0.0.1"
PORT = int(os.environ.get("MYFLEET_MEM_PORT", "15432"))
DB = "mycortex"
CONNECT_TIMEOUT = 5
DEFAULT_ROLES = ("mycortex_mem_reader", "mycortex_mem_writer")
READER_ROLES = {"mycortex_mem_reader", "mycortex_reader"}
# A table every mem role can see; writes/DDL are attempted and rolled back.
WRITE_PROBE = "INSERT INTO mycortex_mem.interceptor_log (stage, action) VALUES ('probe', 'probe')"
DDL_PROBE = "CREATE TABLE mycortex_mem.__pg_role_access_probe (x int)"

PASS, FAIL, UNKNOWN = "PASS", "FAIL", "UNKNOWN"
_AUTH_REFUSED_MARKERS = ("no password supplied", "password authentication failed")


def pgpass_path() -> Path:
    return Path(os.environ.get("PGPASSFILE") or Path.home() / ".pgpass")


def _split_pgpass(line: str) -> list:
    """Split a pgpass line on unescaped ':' (libpq rules: \\: and \\\\ escape)."""
    fields, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            fields.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    fields.append("".join(cur))
    return fields


def pgpass_has_entry(text: str, role: str, host: str = HOST, port: int = PORT,
                     db: str = DB) -> bool:
    """True if a line would supply a password for (host, port, db, role).
    Mirrors libpq matching: exact or '*' per field. Never returns the password."""
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        f = _split_pgpass(raw)
        if len(f) != 5:
            continue
        h, p, d, u, pw = f
        if (h in (host, "*") and p in (str(port), "*") and d in (db, "*")
                and u in (role, "*") and pw != ""):
            return True
    return False


def check_pgpass(path: Path) -> tuple:
    """(status, detail) for the pgpass file's existence, type, owner and mode."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return FAIL, f"{path} does not exist"
    except OSError as e:
        return UNKNOWN, f"cannot stat {path}: {e.__class__.__name__}"
    if not stat.S_ISREG(st.st_mode):
        return FAIL, f"{path} is not a regular file"
    if st.st_uid != os.getuid():
        return FAIL, f"{path} is not owned by this user"
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        return FAIL, f"{path} mode {oct(mode)} grants group/other access (need 0600)"
    return PASS, f"{path} mode {oct(mode)}"


def _connect(psycopg, role: str, passfile: str | None):
    kw = dict(host=HOST, port=PORT, dbname=DB, user=role,
              connect_timeout=CONNECT_TIMEOUT, autocommit=False)
    if passfile is None:                       # explicitly NO password source
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".pgpass-empty") as empty:
            os.chmod(empty.name, 0o600)        # an empty, valid passfile
            kw.update(passfile=empty.name, password="")
            return psycopg.connect(**kw)
    kw.update(passfile=passfile)
    return psycopg.connect(**kw)


def _is_auth_refusal(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(m in msg for m in _AUTH_REFUSED_MARKERS)


def _attempt_denied(conn, sql: str) -> tuple:
    """Run sql in a transaction that is then rolled back.

    PASS only if the server refused it for privileges AND the rollback
    succeeded. If the statement was ALLOWED, that is a proven privilege leak:
    FAIL, whatever the rollback did (a failed rollback is named in the detail).
    Any other error, or a refusal followed by a failed rollback, is UNKNOWN."""
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        result = (FAIL, "statement was allowed")
    except Exception as e:  # noqa: BLE001 - classified below
        code = getattr(getattr(e, "diag", None), "sqlstate", None) or getattr(e, "sqlstate", None)
        if code == "42501":                    # insufficient_privilege
            result = (PASS, "refused: insufficient privilege")
        else:
            result = (UNKNOWN, f"{e.__class__.__name__} (sqlstate {code})")
    try:
        conn.rollback()
    except Exception as e:  # noqa: BLE001
        why = f"rollback failed: {e.__class__.__name__}"
        if result[0] == FAIL:
            return FAIL, f"{result[1]}; {why}"
        return UNKNOWN, f"{result[1]}; {why}"
    return result


def check_role(psycopg, role: str, passfile: Path, pgpass_text: str | None,
               pgpass_status: str = PASS) -> dict:
    out = {"role": role}
    if pgpass_status == FAIL:
        out["entry"] = (FAIL, "no usable pgpass file")
    elif pgpass_text is None:
        out["entry"] = (UNKNOWN, "pgpass could not be inspected")
    else:
        out["entry"] = ((PASS, "line present") if pgpass_has_entry(pgpass_text, role)
                        else (FAIL, f"no pgpass line for {HOST}:{PORT}:{DB}:{role}"))
    # Passwordless login must be REFUSED by auth.
    try:
        _connect(psycopg, role, None).close()
        out["no_pw"] = (FAIL, "login WITHOUT a password succeeded")
    except Exception as e:  # noqa: BLE001
        out["no_pw"] = ((PASS, "refused by auth") if _is_auth_refusal(e)
                        else (UNKNOWN, f"{e.__class__.__name__}: not an auth refusal"))
    conn = None
    try:
        conn = _connect(psycopg, role, str(passfile))
        out["login"] = (PASS, "TCP login ok")
    except Exception as e:  # noqa: BLE001
        out["login"] = ((FAIL, "auth refused (password missing or wrong)") if _is_auth_refusal(e)
                        else (UNKNOWN, f"{e.__class__.__name__}"))
    if conn is None:
        out["separation"] = (UNKNOWN, "no login, separation not measurable")
        return out
    try:
        results = [_attempt_denied(conn, DDL_PROBE)]
        if role in READER_ROLES:
            results.append(_attempt_denied(conn, WRITE_PROBE))
        worst = FAIL if any(s == FAIL for s, _ in results) else (
            UNKNOWN if any(s == UNKNOWN for s, _ in results) else PASS)
        out["separation"] = (worst, "; ".join(d for _, d in results))
    finally:
        conn.close()
    return out


def run_check(roles, psycopg=None) -> dict:
    report = {"host": HOST, "port": PORT, "db": DB, "roles": []}
    if psycopg is None:
        try:
            import psycopg as _pg
            psycopg = _pg
        except ImportError as e:
            report["driver"] = (FAIL, f"psycopg not importable: {e}")
    if "driver" not in report:
        report["driver"] = (PASS, "psycopg importable")
    path = pgpass_path()
    report["pgpass"] = check_pgpass(path)
    text = None
    if report["pgpass"][0] == PASS:
        try:
            text = path.read_text()
        except OSError as e:
            # stat said OK but the read failed (permissions, or the file changed
            # in between): the credential file cannot be inspected -> UNKNOWN,
            # distinct from a definite FAIL such as a missing file.
            report["pgpass"] = (UNKNOWN, f"{path} could not be read: {e.__class__.__name__}")
    if psycopg is not None and report["driver"][0] == PASS:
        report["roles"] = [check_role(psycopg, r, path, text, report["pgpass"][0])
                           for r in roles]
    statuses = [report["driver"][0], report["pgpass"][0]] + [
        v[0] for r in report["roles"] for k, v in r.items() if k != "role"]
    if report["driver"][0] != PASS:
        statuses.append(FAIL)
    report["exit_code"] = 1 if FAIL in statuses else (2 if UNKNOWN in statuses else 0)
    return report


def _human(rep: dict) -> str:
    lines = [f"target {rep['host']}:{rep['port']}/{rep['db']}",
             f"  driver  {rep['driver'][0]:<7} {rep['driver'][1]}",
             f"  pgpass  {rep['pgpass'][0]:<7} {rep['pgpass'][1]}"]
    for r in rep["roles"]:
        lines.append(f"  role {r['role']}")
        for k in ("entry", "login", "no_pw", "separation"):
            if k in r:
                lines.append(f"    {k:<10} {r[k][0]:<7} {r[k][1]}")
    lines.append({0: "OK: TCP role access ready", 1: "FAIL: gaps above",
                  2: "UNKNOWN: could not determine (see above)"}[rep["exit_code"]])
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", required=True,
                    help="read-only readiness check (the only mode)")
    ap.add_argument("--role", action="append", help="role to check (repeatable)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rep = run_check(tuple(a.role) if a.role else DEFAULT_ROLES)
    print(json.dumps(rep, indent=2) if a.json else _human(rep))
    return rep["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
