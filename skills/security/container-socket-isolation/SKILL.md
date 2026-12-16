---
name: container-socket-isolation
description: The Docker socket is root-equivalent; agent code must never shell to docker. How to check a host (probe, doctor), the docker-caller ratchet, what an agent may and may not do, and the operator steps that remove the access.
version: 1.0.0
author: Steadfaste Fleet
trigger: before writing code that runs docker, docker exec, sg docker or docker compose; before adding the agent user to a group; when the doctor reports "Container socket isolation" or "Docker caller ratchet"
---

# Container Socket Isolation

**Core fact:** on a rootful Docker daemon, any process that can open
`/run/docker.sock` can run `docker run -v /:/host --privileged` and own the
host. Membership of the `docker` group is root. Today every fleet agent runs
as a user in `docker`. That is what this skill exists to remove.

Plan: `docs/plans/container-socket-isolation.md`. Evidence:
`docs/evidence/container-socket-isolation-2026-12-04.md` (the socket) and
`docs/evidence/phase-a-db-access-2026-12-05.md` (the database path).

## The rule for agents

1. **Agent code never shells to docker.** No `docker exec`, `sg docker`,
   `docker compose|restart|ps|...`, in a plugin, an MCP server, a CLI an agent
   runs, or a script. Database access goes over TCP with psycopg (Phase A
   helper), never `docker exec ... psql`.
2. **Never add a file to `ops/scripts/security/docker-callers.allow`.** The
   list may only shrink. If the ratchet flags your file, remove the docker call;
   if your file merely *mentions* the command text (a classifier, a docstring),
   reword it. Adding an entry needs an orchestrator and an adversarial review.
3. **Never add a user to the `docker` group, and never `chmod` or `setfacl` a
   container socket.** It grants root.
4. **A unit-level restriction is not a boundary.** `InaccessiblePaths` and
   `NoNewPrivileges` on your own unit do not bind a fresh unit you start with
   `systemd-run --user` (measured; evidence claim 4). Never cite them as the fix.

## How to check a host

```bash
# Full doctor: two checks, "Container socket isolation" and "Docker caller ratchet"
~/.steadfaste-fleet/venv/bin/python3 ~/.steadfaste-fleet/scripts/fleet-doctor.py

# The probe directly (read-only: connect + GET /_ping + GET /info, never creates a container)
~/.steadfaste-fleet/venv/bin/python3 ~/.steadfaste-fleet/scripts/security/container_socket_probe.py

# The ratchet (repo): exit 0 = no new docker caller
~/.steadfaste-fleet/venv/bin/python3 ops/scripts/security/docker_callers.py --check

# Is the TCP database path ready? (read-only; never prints a password)
~/.steadfaste-fleet/venv/bin/python3 ops/scripts/security/pg_role_access.py --check
```

Probe exit codes: **0** clean; **1** a context reached a socket (violation);
**2** could not determine. The doctor treats **both 1 and 2 as FAIL**: an
unmeasured context is never read as clean.

On any host where the agent user is in `docker` and the daemon is rootful (as
measured on the evidence host, and as provisioning sets up every host today),
"Container socket isolation" FAILS until plan B1 lands. Run the doctor to see
a given host's real state. A FAIL there is the truthful state; do not "fix"
the check.

## What you may do when the doctor reports it

- Report it. Do not try to repair it from an agent: removing group membership
  and changing units need root or a gateway restart, which are operator actions.
- If **"Docker caller ratchet"** fails with `NEW docker caller`, that is your
  change: remove the docker call. With `STALE`, a caller was removed: delete
  that line from the allowlist in the same change (the list shrinks).

## Status and operator steps (from the plan)

| Step | What | Who | State |
|---|---|---|---|
| Probe + evidence | measure the exposure | done | implemented |
| A4 ratchet | block new docker callers | done | implemented |
| B3 doctor checks | surface it on every host | done | implemented |
| A2 `--check` | read-only TCP role readiness check | done | implemented |
| A2 `--apply` | set role passwords + `~/.pgpass` | operator, at deploy | not implemented (needs a real-Postgres test fixture first) |
| A1 | TCP database helper (psycopg) | agent work | not implemented |
| A3 | switch memory and prompt-guard off `docker exec` | agent work | not implemented (after A1 and A2 `--apply`) |
| B2 | `InaccessiblePaths` on both sockets in agent units | operator restart | not implemented (after A deploys) |
| B4 | separate operator vs agent unix account | **operator decision** | open |
| B1 | agent user out of `docker` (`gpasswd -d`) | operator, root | not implemented (after A and B4) |

`tests/test_container_socket_docs.py` pins this table: every "implemented" row
must name artifacts that exist, and the plan must list the same steps as not
implemented. Recorded run of every suite behind this table (source commit,
time, exact commands, output):
`docs/evidence/container-socket-isolation-tests-2026-12-05.txt`.

Order matters (the plan's reasoning; neither ordering has been tried):
- Today, agent memory and prompt-guard reach the database ONLY through
  `docker exec` from agent processes. So B2 (blocking the socket in agent
  units) or B1 before Phase A deploys would cut them off. After Phase A they
  use TCP, which neither step touches.
- Backups, watchdogs, recovery and deploys run as the same unix user and
  legitimately need container control. So B1 before B4 would break them.

## Pitfalls

- `~/.local/bin/psql` on fleet hosts is a **wrapper around `docker exec`**.
  "Just use psql over TCP" does not work there; use psycopg.
- The app database roles have no password yet, and pg_hba requires one from
  the host (scram on the bridge address). A passwordless TCP login is refused.
  That is correct, not a bug.
- The probe's restricted unit uses `InaccessiblePaths`; seeing it blocked
  proves only that the directive works, not that agents are contained. The
  same probe run shows a plain `systemd-run --user` unit reaching Docker with
  `NoNewPrivs: 0`.
  - **Re-check on any host** with the committed test
    `tests/test_container_socket_probe.py::test_live_claims_reproduce`
    (`FLEET_SECURITY_LIVE=1`). Its coverage is conditional:
    - It always asserts that the restricted control is effective (once Docker
      and the user manager are present).
    - It asserts the escape half (`escape:docker` reachable, NoNewPrivs 0)
      ONLY where the agent user is in `docker`. Elsewhere it skips with "agent
      user not in `docker` (the fix is in place)". That is the fixed state, and
      it proves nothing about escape there.
    For an unconditional per-host answer, use the probe or the doctor check
    (exit 0 clean, 1 reachable, 2 cannot determine).
  - **Recorded result** (the evidence host, 2026-12-04):
    `docs/evidence/container-socket-isolation-2026-12-04.md`, section "Live
    re-demonstration test". The generator refuses to write that record unless
    this test PASSED and its own probe run shows both claims.
