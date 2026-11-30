# Runbook — migrating crons to the fleet cron bridge

> **Audience:** any agent migrating a host's `no_agent` crons off the Hermes
> `cronjob` scheduler onto standalone fleet timers — **systemd user timers on
> Linux, launchd agents on macOS** (the launchd bridge landed 2026-11-30,
> cycle 10482, because the orchestrators run Linux and cannot develop or test
> macOS launchd machinery).
> **Status:** current since the S2a migration (2026-09-30), endpoint corrected
> 2026-10-01, macOS/launchd added 2026-11-30.

## The one rule — a bridged job has exactly ONE owner

A migrated job is **owned by its bridge unit** — a systemd timer on Linux, a
launchd agent (`com.fleet-bridge-<name>.plist`) on macOS — and its Hermes
`jobs.json` row is removed deliberately. Both of these are mistakes:

- **Creating a Hermes cron for a bridged name** — it then has two owners and
  runs twice. `cron_manifest.py --repair` did exactly this for 48 bridged names
  (2026-11-16) and is now guarded (`skipped-bridge`); never re-add `--workdir`
  or re-create these rows by hand. The installers and `check_drift` skip
  bridged names for the same reason.
- **Leaving the timer behind when retiring a job** — the generator only
  *creates* units (no prune step), so a retired job keeps firing and delivering
  with the cron gone from every listing (2026-10-02, `orch-task-board-digest`).

`fleet-doctor.py` enforces both directions under **Cron bridge ownership**:

- `DOUBLE OWNERSHIP` (**FAIL**) — timer *and* a `jobs.json` row. The unit's
  `ExecStart` is self-contained (`--name/--script/--deliver` inline), so the
  duplicate **Hermes row** is the side to drop.
- `UNDECLARED TIMER` (INFO) — a unit whose name is in neither
  `cron-manifest.yaml` nor `jobs.json`. Undetermined by construction: either a
  stale timer to retire in both places, or a wanted job missing from the
  manifest. It needs a human decision and is never auto-fixed.

A third direction is covered separately by `check_cron_bridge_migration`: an
eligible `no_agent` job with *no* unit at all (a migration gap).

## Why

The Hermes `cronjob` scheduler only runs while the Hermes gateway process is
alive. Hosting simple `no_agent` jobs on **systemd user timers** removes the
"gateway restart kills cron" coupling: the job fires whether or not Hermes is
up. LLM / chained jobs stay on the Hermes scheduler by design — they need the
agent loop.

## The one rule: exactly ONE owner

A job must be scheduled in exactly one place. A live timer **and** a live
Hermes entry = the job fires **twice**.

> **Remove the Hermes entry — do not merely pause it.**
> A paused row is not the endpoint. It is still an owner-in-waiting: a reinstall
> can resume it, and it leaves two sources of truth for one job. Pausing was an
> intermediate migration step; **removal is the finish line.**

Removal is now safe, because the installers and the doctor both understand
bridge ownership (see *Guards* below) — without them, removing a job was a
trap: `create_cron` recreates any missing job, so the next install would have
resurrected a second owner.

## Ownership marker

The marker is deliberately **filesystem-only** — a cron / install / doctor
context has no DBus (`systemctl --user`) or launchctl session. Per platform:

**Linux (systemd):** its own enable symlink:

```
~/.config/systemd/user/timers.target.wants/fleet-bridge-<name>.timer
```

Present ⇒ the bridge owns the job (it is enabled). Absent ⇒ the bridge does
**not** own it, even if a unit file exists on disk.

**macOS (launchd):** the plist's presence in `~/Library/LaunchAgents/` WITHOUT
`Disabled=true`. launchd loads every plist there at login, so presence means
owned; a job paused for a reason (bible-reading, hermes-update, …) is written
with `Disabled=true` — present but NOT owned, so it is still expected in
Hermes. The installers, `cron_manifest.py` and the doctor parse it with stdlib
`plistlib` (no launchctl session).

## Procedure — Linux (systemd timers)

```bash
cd ~/steadfaste-fleet && git pull --ff-only
bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh          # deploys the bridge scripts
```

1. **Generate the units** from the host's own `jobs.json`:
   ```bash
   python3 ~/steadfaste-fleet/ops/scripts/fleet-bus-bridge-generate.py --dry-run   # inspect first
   python3 ~/steadfaste-fleet/ops/scripts/fleet-bus-bridge-generate.py
   ```
   It skips LLM / chained / non-translatable jobs and only emits simple
   `no_agent` ones.

2. **Enable the timers** (reload first — new units are invisible otherwise):
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now fleet-bridge-<job>.timer
   ```
   ⚠️ **A job already paused for a reason** (e.g. `agent-daily-bible-reading`,
   `agent-hermes-update`, `orch-daily-regression-gate`, `agent-bus-retry-sweep`)
   gets a **disabled** unit — `enable --now` would undo a deliberate pause.
   Leave those paused in Hermes.

3. **Remove the Hermes entry** for every job whose timer you just enabled.
   Always list first — never guess IDs:
   ```bash
   hermes cron list                     # find the job_id by name
   hermes cron remove <job_id>
   ```

4. **Verify** (all three must hold):
   ```bash
   # a) no job is owned twice
   #    (timer active AND still present in Hermes jobs.json)
   # b) no job is owned by neither (silently stopped)
   # c) the doctor is healthy
   python3 ~/steadfaste-fleet/ops/scripts/manage/fleet-doctor.py --quiet
   ```

## Procedure — macOS (launchd agents)

The same one-owner rule; the unit is a launchd agent instead of a systemd
pair. The generator's `--launchd` mode reuses the identical eligibility
(`job_is_simple`) and schedule-translation core; only the output format and
enable step differ.

```bash
cd ~/steadfaste-fleet && git pull --ff-only
bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh          # deploys the bridge scripts
```

1. **Generate the plists** from the host's own `jobs.json`:
   ```bash
   python3 ~/steadfaste-fleet/ops/scripts/fleet-bus-bridge-generate.py --launchd --dry-run   # inspect first
   python3 ~/steadfaste-fleet/ops/scripts/fleet-bus-bridge-generate.py --launchd
   ```
   Writes `~/Library/LaunchAgents/com.fleet-bridge-<name>.plist` for every
   simple `no_agent` job. A job paused for a reason is written with
   `Disabled=true` (present but NOT owned). `AbandonProcessGroup=true` is set
   on every plist — the launchd analog of systemd `KillMode=process` (see the
   KillMode section below; the same UPDATE_REQUEST detached-worker kill it
   guards against was measured on systemd, 2026-10-24).

2. **Enable the agents** (reload first — new plists are invisible otherwise):
   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.fleet-bridge-<job>.plist
   ```
   (or `launchctl load`). ⚠️ A job already paused for a reason
   (`agent-daily-bible-reading`, `agent-hermes-update`, …) is written
   `Disabled=true` — do NOT bootstrap it; leave it present-but-disabled.

3. **Remove the Hermes entry** for every job whose plist you just enabled.
   Always list first — never guess IDs:
   ```bash
   hermes cron list                     # find the job_id by name
   hermes cron remove <job_id>
   ```

4. **Verify** (all three must hold — the doctor's darwin branches check them):
   ```bash
   python3 ~/steadfaste-fleet/ops/scripts/manage/fleet-doctor.py --quiet
   ```
   a) no job is owned twice (plist owned AND still in Hermes jobs.json);
   b) no job is owned by neither (silently stopped);
   c) `Cron bridge migration` reports PASS (or names only deliberately-left
      jobs); `Bridge unit kill mode` PASSes with `AbandonProcessGroup=true`.

## Guards (why this is safe now)

- **Installers** — `create_cron()` in `install-crons.sh` and
  `install-orch-crons.sh` returns early for a bridge-owned job, so an install
  run can never recreate one and hand the bridge a second owner.
- **Doctor** — `_bridge_owned_jobs()` in `fleet_doctor/checks.py` excludes
  bridge-owned names from the expected-cron comparison, the orphan scan and
  the extra-cron scan. Without it, every migrated job reports as `missing`
  (FAIL) the moment its Hermes row is removed.

## KillMode — a bridge tick must not kill its own detached workers

Every generated bridge service unit sets **`KillMode=process`**. Do not remove it.

A bridge unit is `Type=oneshot`, whose systemd default is
`KillMode=control-group`: the moment the tick's `ExecStart` exits, systemd tears
down the whole unit cgroup and SIGTERMs every remaining process — including a
worker the job deliberately detached (`start_new_session=True`). Measured
2026-10-24: that killed the `UPDATE_REQUEST` worker seconds after it was
spawned, so **no host could be updated by the fleet's own update protocol** and
all four requests answered only at the 30-minute sweep timeout
(`docs/evidence/cost4-host-cost-adapter/update-worker-2026-10-24.txt`).
`KillMode=process` kills only the tick itself.

- **New units** — the generator emits `KillMode=process` automatically.
- **macOS launchd analog** — the same detached-worker kill exists on launchd:
  when a job's main process exits, launchd kills the remaining processes in its
  process group unless `AbandonProcessGroup=true`. Every generated plist sets
  it; the doctor FAILs on an owned plist missing it (check: *Bridge unit kill
  mode*). Repair in place:
  ```bash
  python3 ~/steadfaste-fleet/ops/scripts/fleet-bus-bridge-generate.py --launchd --repair
  ```
- **Already-migrated hosts** — the template cannot reach them, because migration
  REMOVES the Hermes entry, so the job is gone from `jobs.json` and the
  generator will never emit that unit again. Repair in place:
  ```bash
  python3 ~/steadfaste-fleet/ops/scripts/fleet-bus-bridge-generate.py --repair
  systemctl --user daemon-reload
  ```
  Idempotent: a second run reports `0 unit(s) given`.
- **Guard** — the doctor FAILs on any enabled `fleet-bridge-*.service` with no
  explicit `KillMode` (check: *Bridge unit kill mode*), so this cannot regress
  silently.

## Pitfalls

- **Removing `KillMode=process` from a bridge unit.** It reintroduces the
  cgroup-teardown kill above and takes the whole fleet update path down with it;
  the doctor FAIL is the signal that it happened.
- **`enable --now` on a deliberately paused job.** It un-pauses it. Use
  `enable` alone (or leave it disabled) for jobs paused for a reason.
  (macOS: do NOT `launchctl bootstrap` a `Disabled=true` plist.)
- **`AbandonProcessGroup` removed from a bridge plist.** The launchd analog of
  removing KillMode=process — reintroduces the detached-worker kill; the doctor
  FAIL is the signal.
- **Removing a migrated job's Hermes row is required, not optional** — the
  runbook's one-owner rule applies identically on both platforms. A paused row
  is still an owner-in-waiting; removal is the finish line.
- **Testing a bridge unit can deliver for real.** The runner takes
  `--deliver <target>`; a `local` target saves to
  `~/.steadfaste-fleet/cron-output/<job>.log` and never sends, while anything
  else sends Telegram. Never let a test run the wrapper without an explicit
  `--deliver local` + temp `FLEET_DEPLOY_HOME`.
- **A silent watchdog proves nothing.** Exit 0 with empty stdout is the
  success case, so it cannot show the delivery chain works. Prove delivery on
  an always-output job, or check
  `systemctl --user status fleet-bridge-<job>.service` for
  `code=exited, status=0/SUCCESS` plus the runner's `--deliver` argument.
- **Verify with the marker, not with `is-active`** when running from a
  context that has no user DBus session.
