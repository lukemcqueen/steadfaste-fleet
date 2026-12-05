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

Produced by the committed tool at commit `fe90d0ed`, captured 2026-12-05T10:06:38Z. Re-run it to
see the current tree. The committed allowlist
(`ops/scripts/security/docker-callers.allow`) and
`tests/test_docker_callers.py::test_committed_allowlist_matches_the_tree` pin
the file list.

```text
$ python3 ops/scripts/security/docker_callers.py
72 files shell to docker (40 with exec/sg docker)

[agent-runtime] 4
  ops/services/mycortex-mem/store.py  (exec)
  plugins/governance-enforcer/__init__.py  (lifecycle)
  plugins/mycortex-mem/__init__.py  (exec)
  plugins/prompt-guard/__init__.py  (exec)

[agent-cli] 8
  ops/scripts/fleet/fleet.py  (exec)
  ops/scripts/manage/bus-grant-sweep.py  (exec)
  ops/scripts/manage/fleet-agent-manager.py  (exec)
  ops/scripts/manage/learning-ledger.py  (exec)
  ops/scripts/manage/migrate-bus-todos.py  (exec,lifecycle)
  ops/scripts/manage/mycortex  (exec)
  ops/scripts/manage/run-evals.py  (exec)
  ops/scripts/manage/task-db.py  (exec)

[install-migrate-oneoff] 35
  ops/deploy/ansible/provision.yml  (lifecycle)
  ops/deploy/bootstrap.sh  (lifecycle)
  ops/evidence/soul-refinement-2026-10-08.sh  (exec)
  ops/install/cron-manifest.yaml  (exec)
  ops/install/deploy/docker-compose.langfuse.yml  (lifecycle)
  ops/install/deploy/docker-compose.mycortex.yml  (lifecycle)
  ops/install/deploy/docker-compose.victoria-metrics.yml  (lifecycle)
  ops/install/deploy/extract_langfuse_env.py  (lifecycle)
  ops/install/harnesses/pi/extensions/fleet-governance.ts  (lifecycle)
  ops/install/harnesses/pi/verify-classify-parity.mjs  (exec,lifecycle)
  ops/install/harnesses/pi/verify-governance-extension.mjs  (exec,lifecycle)
  ops/install/install.sh  (lifecycle)
  ops/install/restore-moses-stack.sh  (lifecycle)
  ops/offline/code-corpus/snippets/core_snippets.py  (exec,lifecycle)
  ops/offline/code-corpus/snippets/infra1_snippets.py  (lifecycle)
  ops/offline/kiwix-docker-compose.yml  (lifecycle)
  ops/offline/offline-reader.py  (lifecycle)
  ops/offline/offline_knowledge.py  (lifecycle)
  ops/offline/opencode_lesson_mine.py  (lifecycle)
  ops/offline/prep-offline.sh  (lifecycle)
  ops/offline/session_mine.py  (lifecycle)
  ops/scripts/install/check-system.sh  (lifecycle)
  ops/scripts/install/fleet-setup-langfuse.sh  (lifecycle)
  ops/scripts/install/install-orch-crons.sh  (exec)
  ops/scripts/install/install-profile-reader-role.sh  (exec)
  ops/scripts/manage/migrate-victoria-data.sh  (lifecycle)
  ops/scripts/project-run-scripts/templates/run.sh  (lifecycle)
  ops/scripts/setup-fleet-langfuse.sh  (exec)
  ops/services/learnings/migrate.py  (exec)
  ops/services/mycortex-mem/migrate.py  (exec)
  ops/services/mycortex/migrate.py  (exec)
  ops/services/tasks/migrate.py  (exec)
  skills/devops/docker-management/templates/measure-container-memory.sh  (lifecycle)
  skills/devops/postfix-docker-relay/scripts/harden-postfix.sh  (exec)
  tools/fleet-search/docker/searxng/measure.sh  (exec,lifecycle)

[orchestrator-container-control] 25
  ops/scripts/agent/agent-diagnostic.py  (exec,lifecycle)
  ops/scripts/agent/install-worker.sh  (exec,lifecycle)
  ops/scripts/agent/orch-restic-backup.py  (exec,lifecycle)
  ops/scripts/agent/orch-weekly-auto-fix.py  (lifecycle)
  ops/scripts/fleet-update.sh  (exec,lifecycle)
  ops/scripts/fleet/local-orch-fleet-command-verifier.py  (exec)
  ops/scripts/health/agent-langfuse-health-watchdog.py  (exec,lifecycle)
  ops/scripts/health/agent-service-recovery.py  (exec,lifecycle)
  ops/scripts/health/agent-system-alert-watchdog.py  (lifecycle)
  ops/scripts/health/ch-truncate-system-logs.sh  (exec)
  ops/scripts/health/cron-auto-remediate.sh  (lifecycle)
  ops/scripts/health/health-vector.py  (lifecycle)
  ops/scripts/health/heartbeat.py  (lifecycle)
  ops/scripts/health/prod-watchdog.sh  (lifecycle)
  ops/scripts/manage/agent-mycortex-retention.py  (exec)
  ops/scripts/manage/capture-crons-receipt-evidence.py  (exec)
  ops/scripts/manage/fleet-update-check.py  (exec)
  ops/scripts/manage/fleet_doctor/checks.py  (exec,lifecycle)
  ops/scripts/orch-bus/orch-bus-audit-watchdog.py  (exec)
  ops/scripts/orch-bus/orch-bus-recover-timeouts.sh  (exec)
  ops/scripts/platform_utils.py  (lifecycle)
  ops/scripts/reflexion-check.py  (lifecycle)
  ops/scripts/security/container_socket_probe.py  (lifecycle)
  ops/services/dashboard/server.py  (exec)
  ops/services/fleet-governance/write_class.py  (lifecycle)

cron-manifest jobs whose prompt runs the mycortex CLI: 3

$ python3 ops/scripts/security/docker_callers.py --json   # cron_mycortex_cli_jobs
['agent-mycortex-dream-monthly', 'agent-mycortex-dream-nightly', 'agent-mycortex-dream-weekly']
```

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
