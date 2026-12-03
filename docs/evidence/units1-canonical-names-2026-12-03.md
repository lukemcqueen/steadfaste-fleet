# units/1 — Consolidated canonical user-unit table (2026-12-03)

Parent story: fleet_doctor `expected_user_units` names units that do not exist on any host,
so the stale-units check exempts nothing real while live units still trip it.
This slice (units/1) is research only — per-host live-unit survey on esther, joseph, kustos,
moses (gisu blocked per task a6fc254a; titus has no user-systemd bridge).

Evidence sources (all verified EXEC_RESULTs, 6-checkpoint rule):
- esther: corr `units1-selftest-20261203`, from=esther, exit 0 (2026-12-03 11:35:08Z)
- joseph: corr `units1-joseph-20261203`, from=joseph, exit 0 (2026-12-03 11:40:19Z)
- kustos: corr `units1-kustos-20261203`, from=kustos, exit 0 (2026-12-03 11:40:19Z)
- moses: corr `units1-mosesc-20261203`, from=moses, exit 0 (2026-12-03 12:05:18Z)

## Canonical user-unit name table (non-bridge units)

| Unit | esther | moses | joseph | kustos | Canonical? |
|---|---|---|---|---|---|
| fleet-bus.service | ✅ | ✅ | — | — | Canonical for orchestrators (esther/moses); NOT a server-agent unit |
| fleet-dashboard.service | ✅ | ✅ | — | — | Canonical for orchestrators; NOT a server-agent unit |
| fleet-gateway.service | ✅ | ✅ | — | — | Orchestrators only |
| fleet-gateway-<host>0001.service | ✅ (esther0001) | — | — | — | Host-specific orchestrator gateway |
| hermes-gateway.service | ✅ | ✅ | ✅ | ✅ | Canonical across ALL surveyed hosts |
| health-vector.service | ✅ | ✅ | ✅ | ✅ | Canonical across ALL surveyed hosts |
| ollama.service | ✅ | — | ✅ | ✅ | esther/joseph/kustos (moses serves via com.ollama.serve.service?) — see notes |
| com.ollama.serve.service | — | — | — | ✅ | kustos-specific (ollama package unit) |
| hermes-agent-worker.service | — | — | ✅ | — | joseph-specific |
| cortex-dashboard.service | — | — | ✅ | — | joseph-specific |
| gbrain-autopilot.service | — | — | ✅ | — | joseph-specific |
| com.gbrain.sync-watch.service | — | — | ✅ | — | joseph-specific |
| homebrew.postgresql@14.service | — | — | ✅ | — | joseph-specific |
| moses-restic-backup.service | — | ✅ | — | — | moses-specific |
| com.hermes.cortex-update.timer | — | — | ✅ | — | joseph-specific |
| xdg-desktop-portal-gtk.service | ✅ | ✅ | ✅ | ✅ | present everywhere; FAILED (masked) on moses only |

`steadfaste-fleet-langfuse.service` (doctor's expected list): **ABSENT on all four hosts** —
langfuse runs under Docker Compose, not as a user unit (false exemption, confirmed cross-host).

## Consolidated canonical-name column (what units/2 should drive the doctor from)

1. `fleet-bus.service` — orchestrator hosts only (esther, moses)
2. `fleet-dashboard.service` — orchestrator hosts only (esther, moses)
3. `fleet-gateway.service` — orchestrator hosts only (+ per-host `fleet-gateway-<host>0001.service` variant on esther)
4. `hermes-gateway.service`, `health-vector.service` — all surveyed hosts
5. `ollama.service` — esther, joseph, kustos (moses has no ollama user unit; kustos additionally has `com.ollama.serve.service`)
6. Host-specific: hermes-agent-worker/cortex-dashboard/gbrain-autopilot/com.gbrain.sync-watch/homebrew.postgresql@14 (joseph);
   moses-restic-backup (moses); com.ollama.serve (kustos)
7. `steadfaste-fleet-langfuse.service` — NO host has it; must be REMOVED from expected_user_units (langfuse = docker compose)

## Failed-state summary

- esther: 0 failed
- joseph: 0 failed
- kustos: 0 failed
- moses: 1 failed — `xdg-desktop-portal-gtk.service` (masked). Masked units are skipped by the
  doctor's stale-units check, but the doctor's failed-unit scan may still surface it — verify in units/2.

## Implication for fleet_doctor (feeds units/2)

The current expected_user_units set `{"fleet-dashboard.service", "steadfaste-fleet-langfuse.service",
"fleet-bus.service"}` (checks.py:3173):
- `fleet-bus.service` / `fleet-dashboard.service`: real only on orchestrators — on joseph/kustos they are
  absent, so the doctor must not require them there (platform-conditional canonical set).
- `steadfaste-fleet-langfuse.service`: false on every host — remove.
- Recommendation for units/2: per-platform canonical set (orchestrator vs server-agent) driven from ONE
  canonical source, with langfuse dropped.
