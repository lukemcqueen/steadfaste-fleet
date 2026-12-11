# Plan: one gateway name per agent, no doubled service names

Operator rule (2026-12-11): every fleet gateway is named for the agent it serves.
No generic gateway name remains; a gateway that serves Hermes says `hermes`.
Hermes's own gateway (`ai.hermes.gateway` / `hermes-gateway.service`) is Hermes's
and is not touched.

## Names

| Thing | Old | New |
|---|---|---|
| config | `gateway.yaml` | `gateway-<agent>.yaml` |
| launchd | `com.fleet.fleet-gateway[-<agent>]` (and `com.hermes.` forms) | `com.fleet.gateway-<agent>` |
| systemd | `fleet-gateway.service` | `fleet-gateway-<agent>.service` (per-agent units keep their name) |
| chat state of the former primary | `gateway-{sessions,models,restarts}.json`, `paired_chats.json` | `gateway-<agent>-…json`, `paired_chats-<agent>.json` |
| other launchd jobs | `com.fleet.fleet-{update,dashboard,bus,bus-fallback}` | `com.fleet.{update,dashboard,bus,bus-fallback}` |
| templates | `com.fleet.fleet-gateway.plist`, `fleet-gateway.service` | `com.fleet.gateway-agent.plist`, `fleet-gateway-agent.service`, with `@AGENT@` placeholders |
| generic example | `gateway.yaml.example` | `gateway-hermes-bus.example.yaml` |

`<agent>` of the former primary = `routing.default` when it names a backend, else
the first backend (`backends` entries are objects with `name`, or plain strings).
A name outside `[a-z0-9][a-z0-9_-]{0,31}`, or an existing `gateway-<agent>.yaml`,
stops the migration for that gateway with a message; it keeps running as before.

## Migration (extends `ops/scripts/lib/fleet-services.sh`; run by fleet-update)

The existing mover keeps its rules: paused stays paused, disabled stays disabled,
a new job that does not start gives the old one back, a job never moves itself
while it is running the update.

For the former primary gateway, copy-then-commit:
1. stop the old job (it writes the chat state);
2. COPY config (adding `state_namespace` when absent, mode preserved) and state
   files to the new names;
3. install and start the new job;
4. only on success move the old config, state and job file into
   `state/old-services/`. On failure delete the copies and restart the old job,
   whose files were never changed.

A config with `state_namespace` already set keeps its state filenames. Poll
offsets and menu stamps are keyed by token_ref and do not move. Session ids are
`fleet-<agent>-<chat>`, independent of the namespace, so conversations continue.

**Interrupted migration (ADV-0-1).** Step 2 first writes a journal,
`state/old-services/gateway-primary.journal` (agent name and the copies made). A
run that finds it resumes: new job loaded → finish step 4; otherwise delete the
journalled copies, start the old job and migrate again. The existing-target stop
applies only to files the journal does not list.

**Hosts that cannot migrate (ADV-0-2).** Their installed job already passes
`--config .../gateway.yaml`, so a required `--config` changes nothing for them,
and `restart_running_fleet_gateways` still restarts a loaded old-name job.

A host with the config but no job still gets the config and state renamed.
Re-running is a no-op.

## Code

- `install-gateway-agent.sh`: remove the "primary" concept. Config is always
  `gateway-<agent>.yaml`; `state_namespace` is required and must be unused;
  jobs render from the `@AGENT@` template. `--restart-loaded` re-renders each
  loaded/enabled job from the template, then restarts it (the primary plist used
  to be kept aligned by a deploy register; this replaces that, for all agents).
- `fleet-update.sh`: drop the primary register, `restart_fleet_gateway` and the
  primary branch of `restart_running_fleet_gateways`. A first install is the
  installer's job, never a deploy side effect.
- daemon `--config` becomes required.
- doctor (`checks.py`, `gateway_integrations.py`), `config_repair.py`,
  `check-system.sh`, `install.sh`, `install-fleet-update-cron.sh`,
  `agent-remediation-sensor.py`, evidence scripts, docs: new names.

## Guards (each with a negative control)

- doctor FAILs when `~/.steadfaste-fleet/gateway.yaml` exists, naming the fix.
- repo test: no tracked installer/template/script creates a `com.fleet.fleet-`
  job or reads a generic `gateway.yaml` (migration lines say `old name`).
- the existing "Doubled tokens" check covers the live host, unchanged.
- migration tests with the stub launchctl/systemctl: success, rollback leaves
  old files byte-identical, paused, rerun, existing target, invalid agent name,
  interrupted after the copy and after the new job started; chat state content
  is identical before and after (session ids come from `agents.py` `_session_id`,
  offsets are keyed by token_ref and untouched).

## Not in scope

Token variable names (`PI_TELEGRAM_BOT_TOKEN` vs `TELEGRAM_BOT_TOKEN_<AGENT>`):
renaming them edits the operator's `.env`. `msg-gateway.py` (bus relay, not a
Telegram agent gateway). Hermes bot cutover.
