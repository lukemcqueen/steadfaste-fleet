#!/usr/bin/env python3
"""
mycortex migrate.py — schema_version-gated migration runner for the mycortex schema.

Applies SQL migrations from the sibling schema/ directory to the shared
mycortex-postgres database. Idempotent: re-running when current is a no-op.

Invoked by fleet-update.sh AFTER file sync (fleet-update itself has no DDL
path — this runner is the DDL path). New hosts: install.sh runs it once.

Usage:
    migrate.py [--db-name mycortex] [--schema-dir DIR] [--dry-run] [--verbose]

Migration discovery:
    - schema/mycortex.sql           → version 1  (v001, canonical)
    - schema/vNNN__*.sql            → version NNN (future migrations)

Role creation (mycortex_admin / mycortex_ingest / mycortex_reader) lives at the
top of mycortex.sql with DO $$ guards — PG has no CREATE ROLE IF NOT EXISTS.
"""
from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

# ── Config ────────────────────────────────────────────────────

DEFAULT_DB = "mycortex"


def _sg_docker_helps() -> bool:
    """True only when `sg docker` can add the docker group WITHOUT a prompt.

    That is one case: the user is LISTED in the docker group (so sg asks for
    no password) but this process does not carry the gid yet (a login session
    older than the `usermod -aG`). Everything else uses plain docker:
      - the process already has the gid, or is root: sg adds nothing;
      - no docker group (rootless, Docker Desktop): nothing to switch to;
      - the user is not listed in the group: sg would stop on a `Password:`
        prompt for a group password that does not exist and hang an
        unattended fleet-update. Plain docker fails at once with the
        daemon's own permission error instead.
    Group ids are compared as numbers: os.getgroups() returns gids, so the
    earlier check looked for the name "docker" among those numbers, so it was always true and forced sg
    on every non-root Linux run. Pinned for all four migrate.py runners by
    tests/test_migrate_docker_transport.py.
    """
    if platform.system() != "Linux":
        return False
    try:
        import grp
        import os
        import pwd
    except ImportError:
        return False
    try:
        docker = grp.getgrnam("docker")
    except KeyError:
        return False
    if os.geteuid() == 0 or os.getegid() == docker.gr_gid or docker.gr_gid in os.getgroups():
        return False
    try:
        user = pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return False
    return user in docker.gr_mem


def _docker_bin() -> str:
    """Resolve the docker CLI for this host.

    Launchd/cron sessions get a minimal PATH (/usr/bin:/bin:/usr/sbin:/sbin)
    that omits /usr/local/bin — where Docker Desktop installs its CLI — so a
    bare 'docker' name raises FileNotFoundError (measured: agent-mycortex-sync
    bridge, 2026-12-01, cycle #10634). Try PATH first (interactive shells),
    then the Docker Desktop install locations; fail with a diagnostic naming
    what was tried instead of an opaque FileNotFoundError.
    """
    import shutil

    exe = shutil.which("docker")
    if exe:
        return exe
    for cand in (
        "/usr/local/bin/docker",
        "/opt/homebrew/bin/docker",
        str(Path.home() / ".docker/bin/docker"),
        "/Applications/Docker.app/Contents/Resources/bin/docker",
    ):
        if os.path.exists(cand):
            return cand
    raise RuntimeError(
        "docker CLI not found — tried PATH plus /usr/local/bin, /opt/homebrew/bin, "
        "~/.docker/bin, /Applications/Docker.app; is Docker Desktop installed and running?"
    )


def _psql_base(db_name: str) -> list[str]:
    """Platform-appropriate psql invocation (task-db.py pattern).

    Both OSes → docker exec into mycortex-postgres: trust auth inside the
    container, no ~/.pgpass dependency. macOS Docker Desktop needs no
    `sg docker` group — same exec form as Linux minus the wrapper.
    """
    if platform.system() == "Darwin":
        # Same trust-auth container path as Linux — no pgpass dependency
        # (a scratch DB like mycortex_test has no .pgpass entry, so the old
        # direct-psql-over-TCP path prompted for a password and failed).
        return [
            _docker_bin(), "exec", "-i", "mycortex-postgres",
            "psql", "-U", "mycortex", "-d", db_name,
            "-v", "ON_ERROR_STOP=1", "-t", "-A",
        ]
    # Linux — docker exec: prefer plain docker when the user can already
    # talk to the daemon (docker group, rootless, or Arch/Omarchy where the
    # `sg` binary ships in no default package). Fall back to `sg docker`
    # only when the user is listed in the group but this process lacks the
    # gid (stale login session) — the one case sg works without a prompt.
    if shutil.which("sg") and _sg_docker_helps():
        return [
            "sg", "docker", "-c",
            f"{_docker_bin()} exec -i mycortex-postgres psql -U mycortex -d {db_name} -v ON_ERROR_STOP=1 -t -A",
        ]
    return [
        _docker_bin(), "exec", "-i", "mycortex-postgres",
        "psql", "-U", "mycortex", "-d", db_name,
        "-v", "ON_ERROR_STOP=1", "-t", "-A",
    ]


def psql_script(sql: str, db_name: str) -> tuple[int, str, str]:
    """Run a SQL script via psql, return (returncode, stdout, stderr)."""
    cmd = _psql_base(db_name)
    proc = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=120)
    return proc.returncode, proc.stdout, proc.stderr


def psql_query(sql: str, db_name: str) -> str:
    """Run a query and return trimmed stdout; raises on non-zero exit."""
    rc, out, err = psql_script(sql, db_name)
    if rc != 0:
        raise RuntimeError(f"psql failed (rc={rc}): {err.strip() or out.strip()}")
    return out.strip()


# ── Migration discovery ───────────────────────────────────────

def discover_migrations(schema_dir: Path) -> list[tuple[int, Path]]:
    """Return [(version, path)] sorted ascending.

    mycortex.sql = version 1; vNNN__*.sql = version NNN.
    """
    migrations: list[tuple[int, Path]] = []
    for p in sorted(schema_dir.glob("*.sql")):
        m = re.match(r"v(\d+)__", p.name)
        if p.name == "mycortex.sql":
            migrations.append((1, p))
        elif m:
            migrations.append((int(m.group(1)), p))
        else:
            print(f"  ⚠ skipping unrecognized schema file: {p.name}", file=sys.stderr)
    migrations.sort(key=lambda t: t[0])
    return migrations


def current_version(db_name: str) -> int:
    """Max applied version; 0 when the schema doesn't exist yet."""
    try:
        out = psql_query(
            "SELECT COALESCE(MAX(version), 0) FROM mycortex.schema_version;", db_name
        )
        return int(out.splitlines()[0] if out else 0)
    except RuntimeError as e:
        # Schema not present yet → version 0 (fresh DB / first apply)
        if "does not exist" in str(e) or "schema" in str(e).lower():
            return 0
        raise


# ── Main ─────────────────────────────────────────────────────

def main() -> int:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-name", default=DEFAULT_DB, help=f"target database (default: {DEFAULT_DB})")
    parser.add_argument("--schema-dir", type=Path, default=here / "schema",
                        help="directory containing migration SQL files")
    parser.add_argument("--dry-run", action="store_true", help="print what would run, change nothing")
    parser.add_argument("--verbose", action="store_true", help="show psql stdout")
    args = parser.parse_args()

    schema_dir = args.schema_dir.resolve()
    if not schema_dir.is_dir():
        print(f"ERROR: schema dir not found: {schema_dir}", file=sys.stderr)
        return 1

    migrations = discover_migrations(schema_dir)
    if not migrations:
        print(f"ERROR: no migration files found in {schema_dir}", file=sys.stderr)
        return 1

    current = current_version(args.db_name)
    pending = [(v, p) for v, p in migrations if v > current]

    if not pending:
        print(f"mycortex schema up to date (version {current}) — no-op")
        return 0

    print(f"mycortex schema: current={current}, applying {len(pending)} migration(s) to DB '{args.db_name}'")
    applied_max = current
    for version, path in pending:
        label = f"v{version:03d} ({path.name})"
        sql = path.read_text()
        if args.dry_run:
            print(f"  [dry-run] would apply {label}")
            continue
        print(f"  applying {label} …")
        rc, out, err = psql_script(sql, args.db_name)
        if rc != 0:
            print(f"  ❌ {label} FAILED (rc={rc}):", file=sys.stderr)
            print(err.strip()[-2000:] or out.strip()[-2000:], file=sys.stderr)
            return 1
        # Record the applied version (same DB, same schema)
        rec_rc, rec_out, rec_err = psql_script(
            f"INSERT INTO mycortex.schema_version (version) VALUES ({version}) "
            f"ON CONFLICT (version) DO NOTHING;",
            args.db_name,
        )
        if rec_rc != 0:
            print(f"  ❌ failed to record schema_version={version}: {rec_err.strip()}", file=sys.stderr)
            return 1
        if args.verbose and out:
            print(out.strip()[-2000:])
        applied_max = version

    if args.dry_run:
        print(f"  [dry-run] no changes made — schema stays at version {current}")
    else:
        print(f"mycortex schema at version {applied_max} — done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
