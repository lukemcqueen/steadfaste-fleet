# Evidence: Phase A database-access facts (container-socket isolation plan)

> Redacted transcript, not verbatim. The home directory, agent user and host name are replaced with `<HOME>`, `<agent-user>` and `<host>`. Every command is read-only: it inspects and changes nothing. Re-run the commands to check the current state; this record is what they returned at capture time.

- Captured: 2026-12-05T09:42:11Z on `<host>` (the same host as `container-socket-isolation-2026-12-04.md`), from an interactive agent shell
- Governance cycle: 15472 (plan correction)
- Plan this evidences: `docs/plans/container-socket-isolation.md` (section "Measured for Phase A")
- Note: M3 and M4 are read through the existing `docker exec` path, which is exactly the access this plan removes. After B1 they must be re-measured from the operator account.

## M2. Host Postgres client
```text
$ command -v psql; head -5 "$(command -v psql)"
<HOME>/.local/bin/psql
#!/bin/bash
# psql wrapper — routes to mycortex-postgres docker container
# (was gbrain-postgres; gbrain decommissioned 2026-08-02)
exec docker exec -i mycortex-postgres psql "$@"
$ for py in <HOME>/.hermes/hermes-agent/venv/bin/python <HOME>/.steadfaste-fleet/venv/bin/python; do $py -c "find_spec(psycopg|psycopg2|pg8000|asyncpg)"; done
<HOME>/.hermes/hermes-agent/venv/bin/python: ['psycopg', 'asyncpg']
<HOME>/.steadfaste-fleet/venv/bin/python: ['psycopg']
```

## M3. Roles and whether each has a password (never the value)
```text
$ docker exec mycortex-postgres psql -U <superuser> -d mycortex -tA -c "select rolname, rolcanlogin, rolsuper, rolpassword is not null from pg_authid where rolname not like 'pg_%' order by 1"
mycortex|t|t|t
mycortex_admin|t|f|f
mycortex_ingest|t|f|f
mycortex_mem_admin|t|f|f
mycortex_mem_reader|t|f|f
mycortex_mem_writer|t|f|f
mycortex_reader|t|f|f
mycortex_reader_<host>|t|f|f
mycortex_reader_probe|t|f|f
tasks_orchestrator|f|f|f
tasks_verifier|f|f|f
todos_fleet_writer|f|f|f
```

## M4. pg_hba (non-comment lines), published port, bridge addresses
```text
$ docker exec mycortex-postgres sh -c 'grep -v "^#" "$PGDATA/pg_hba.conf" | grep -v "^$"'
local   all             all                                     trust
host    all             all             127.0.0.1/32            trust
host    all             all             ::1/128                 trust
local   replication     all                                     trust
host    replication     all             127.0.0.1/32            trust
host    replication     all             ::1/128                 trust
host all all all scram-sha-256
$ docker ps --format '{{.Names}} {{.Ports}}' | grep mycortex-postgres
mycortex-postgres 127.0.0.1:15432->5432/tcp
$ docker inspect mycortex-postgres --format 'gateway={{range .NetworkSettings.Networks}}{{.Gateway}} ip={{.IPAddress}}{{end}}'
gateway=172.20.0.1 ip=172.20.0.2
```

## M1. Docker-caller inventory
Reproducible with the committed tool: `python3 ops/scripts/security/docker_callers.py`. Its `--check` ratchet and the committed allowlist pin the count. It is not repeated here.

## M5. Committed, re-runnable check (no Docker): `pg_role_access.py --check`

Added under the same cycle. It re-establishes M3 and M4 live over TCP with psycopg, without the Docker path:
- `no_pw PASS`: pg_hba refuses a passwordless login on the published port (M4).
- `login FAIL` and `pgpass FAIL`: no role credentials exist yet (consistent with M3).

```text
$ python3 ops/scripts/security/pg_role_access.py --check   # captured 2026-12-05T09:46:15Z
target 127.0.0.1:15432/mycortex
  driver  PASS    psycopg importable
  pgpass  FAIL    <HOME>/.pgpass does not exist
  role mycortex_mem_reader
    entry      FAIL    no usable pgpass file
    login      FAIL    auth refused (password missing or wrong)
    no_pw      PASS    refused by auth
    separation UNKNOWN no login, separation not measurable
  role mycortex_mem_writer
    entry      FAIL    no usable pgpass file
    login      FAIL    auth refused (password missing or wrong)
    no_pw      PASS    refused by auth
    separation UNKNOWN no login, separation not measurable
FAIL: gaps above
(exit 1)
```
