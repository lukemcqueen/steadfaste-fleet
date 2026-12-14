#!/usr/bin/env bash
# install-gateway-agent.sh — run ONE MORE coding agent on Telegram, on its own bot.
#
# The fleet gateway serves one bot per process. Every coding agent (pi, claude,
# codex, opencode, …) gets:
#
#   config   ~/.steadfaste-fleet/gateway-<agent>.yaml   (a `kind: command` backend,
#            its own `state_namespace`, its own `bots[0].token_ref`)
#   job      macOS:  com.fleet.gateway-<agent>   (launchd, rendered from
#                    docs/templates/com.fleet.gateway-agent.plist — fleet
#                    venv guard and the /restart exit-75 policy)
#            Linux:  fleet-gateway-<agent>.service      (systemd --user, rendered
#                    from docs/templates/fleet-gateway-agent.service — same guard,
#                    venv and Restart=always)
#   log      macOS:  ~/Library/Logs/com.fleet.gateway-<agent>.log
#            Linux:  journalctl --user -u fleet-gateway-<agent>.service
#
# The runner is capability-detected, not uname-guessed: `launchctl` present ->
# launchd (macOS); else `systemctl` present -> systemd (Linux). CI drives the
# launchd path with a stub launchctl even on Linux, so both stay tested.
#
# Adding agent #N is therefore: an adapter if its CLI needs one (pi_control.py,
# claude_control.py), a config, a bot token in ~/steadfaste-fleet/.env, and
#
#   bash install-gateway-agent.sh <agent>            # render + (re)load the job
#   bash install-gateway-agent.sh <agent> --check    # validate only, change nothing
#
# There is no generic gateway: every one is named for its agent. A host that
# still has ~/.steadfaste-fleet/gateway.yaml (old name) is renamed by
# fleet-update.sh, or by installing that agent here.
#
# Refuses (exit 1, nothing loaded) when: the config is missing or not JSON; it has
# no state_namespace (two bots see the same chat id — shared per-chat state makes
# /new on one bot rotate another agent's session); its token_ref is unset; or that
# token is the SAME bot as the Hermes gateway or any other gateway-*.yaml (two
# pollers on one bot 409 and the live channel loses).
set -euo pipefail

# Capability detection (see header): which job runner does this host have?
# macOS runner — launchd jobs (darwin). systemd user units are the Linux
# equivalent (see header). Capability detection below, not uname guessing.
if command -v launchctl >/dev/null 2>&1; then
  RUNNER=launchd
elif command -v systemctl >/dev/null 2>&1; then
  RUNNER=systemd
else
  # --check validates config, tokens and the backend CLI: it needs no runner, so
  # it works on any host (a container, a Linux box without systemd). Loading or
  # restarting a job does, and refuses below via need_runner.
  RUNNER=none
fi
need_runner() {
  if [[ "$RUNNER" == "none" ]]; then
    echo "✗ neither launchctl (macOS) nor systemctl (Linux) found — cannot $1 (--check needs neither)" >&2
    exit 1
  fi
}

# Bootstrap a job and PROVE it is loaded: `launchctl` can exit 0 while printing an
# error, and a bootstrap issued right after a bootout can race the teardown — so the
# result is read back with `launchctl list`, retrying a few times before failing.
# bootout returns while a slow job (a gateway with a turn in progress) is still
# exiting and still listed, so wait until it is gone first: otherwise the old job
# passes for the new one and then disappears. The wait outlasts launchd's 20s
# exit timeout.
# Prints the last launchctl output on failure. Usage: load_verified <label> <plist>
load_verified() {
  local label="$1" plist="$2" out="" waited=0
  launchctl bootout "gui/$(id -u)/$label" >/dev/null 2>&1 || true
  while launchctl list "$label" >/dev/null 2>&1; do
    if (( ++waited > ${GATEWAY_STOP_WAIT_TRIES:-60} )); then
      echo "$label did not stop — once it has: launchctl bootstrap gui/$(id -u) $plist" >&2
      return 1
    fi
    sleep "${GATEWAY_STOP_POLL_S:-0.5}"
  done
  for _ in 1 2 3 4 5; do
    out="$(launchctl bootstrap "gui/$(id -u)" "$plist" 2>&1)" || true
    if launchctl list "$label" >/dev/null 2>&1; then
      return 0
    fi
    sleep "${GATEWAY_LOAD_RETRY_S:-1}"
  done
  [[ -n "$out" ]] && echo "$out" >&2
  return 1
}

# Same proof for systemd (Linux): `enable --now` can report success while the unit
# flips to failed a moment later, so the result is read back with `is-active`,
# retrying a few times before failing. Prints the diagnosis command on failure.
# Usage: load_verified_systemd <unit-name-without-.service>
load_verified_systemd() {
  local name="$1"
  # A failed reload means systemd may start the OLD unit. It is not fatal on its own (the
  # active check below is the verdict), but it is the first thing to look at when that check
  # fails, so say so instead of swallowing it.
  local reload_out
  if ! reload_out="$(systemctl --user daemon-reload 2>&1)"; then
    echo "⚠ systemctl --user daemon-reload failed — $name.service may run a stale unit: ${reload_out:-no output}" >&2
  fi
  systemctl --user enable --now "$name.service" >/dev/null 2>&1 || true
  for _ in 1 2 3 4 5; do
    if systemctl --user is-active --quiet "$name.service"; then
      return 0
    fi
    sleep "${GATEWAY_LOAD_RETRY_S:-1}"
  done
  echo "✗ $name.service is not active — see: journalctl --user -u $name.service -n 50" >&2
  return 1
}

# The template's @AGENT@ becomes this agent. Usage: render_job <agent> <template> <dest>
render_job() {
  local agent="$1" template="$2" dest="$3"
  mkdir -p "$(dirname "$dest")"
  sed "s#@AGENT@#$agent#g" "$template" > "$dest.tmp"
  if ! grep -q "gateway-$agent.yaml" "$dest.tmp" || grep -q "@AGENT@" "$dest.tmp"; then
    rm -f "$dest.tmp"
    echo "✗ $template did not render for $agent" >&2
    return 1
  fi
  if [[ "$dest" == *.plist ]]; then
    if command -v plutil >/dev/null 2>&1; then
      plutil -lint "$dest.tmp" >/dev/null || { rm -f "$dest.tmp"; return 1; }
    else
      echo "⚠ plutil not found — skipping plist lint (the launchctl bootstrap still proves the job loads)" >&2
    fi
  fi
  mv "$dest.tmp" "$dest"
}

# --restart-loaded: called by fleet-update.sh after a deploy, because every
# per-agent gateway runs the deployed daemon code. Restarts ONLY the jobs the
# runner has loaded right now (launchd: `launchctl list`; systemd: `is-enabled`):
# a job an operator unloaded (a bot paused for a token problem) stays unloaded —
# a deploy must never re-enable it. Each restart is VERIFIED afterwards, because
# both runners can exit 0 while printing an error. Exit 1 if any loaded job did
# not come back.
if [[ "${1:-}" == "--restart-loaded" ]]; then
  need_runner "restart gateway jobs"
  rc=0
  deploy="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}"
  template="${GATEWAY_PLIST_TEMPLATE:-$deploy/templates/com.fleet.gateway-agent.plist}"
  if [[ "$RUNNER" == "launchd" ]]; then
    doubled="fleet-"  # old labels: built from parts, they are not leftovers here
    for plist in "$HOME"/Library/LaunchAgents/com.fleet.gateway-*.plist \
                 "$HOME/Library/LaunchAgents/com.fleet.${doubled}gateway-"*.plist \
                 "$HOME"/Library/LaunchAgents/com.hermes.fleet-gateway-*.plist; do  # old name
      [[ -f "$plist" ]] || continue
      label="$(basename "$plist" .plist)"
      if ! launchctl list "$label" >/dev/null 2>&1; then
        echo "  ⊘ $label is not loaded — left as it is (load it with install-gateway-agent.sh)"
        continue
      fi
      # a loaded job picks up template changes; the replaced file is kept
      agent="${label#com.fleet.gateway-}"
      if [[ "$agent" != "$label" && -f "$template" ]] && grep -q "@AGENT@" "$template"; then
        mkdir -p "$deploy/state/old-services"
        cp "$plist" "$deploy/state/old-services/$label.plist.previous"
        render_job "$agent" "$template" "$plist" || rc=1
      fi
      if load_verified "$label" "$plist"; then
        echo "  ✓ restarted $label"
      else
        echo "  ✗ $label did not come back after restart" >&2
        rc=1
      fi
    done
  else
    for unit in "$HOME"/.config/systemd/user/fleet-gateway-*.service; do
      [[ -f "$unit" ]] || continue
      name="$(basename "$unit" .service)"
      if ! systemctl --user is-enabled --quiet "$name.service"; then
        echo "  ⊘ $name is not enabled — left as it is (load it with install-gateway-agent.sh)"
        continue
      fi
      systemctl --user restart "$name.service" >/dev/null 2>&1 || true
      if systemctl --user is-active --quiet "$name.service"; then
        echo "  ✓ restarted $name"
      else
        echo "  ✗ $name did not come back after restart — journalctl --user -u $name.service" >&2
        rc=1
      fi
    done
  fi
  exit "$rc"
fi

agent="${1:-}"
mode="${2:-install}"
if [[ ! "$agent" =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]]; then
  echo "usage: install-gateway-agent.sh <agent> [--check]   (agent: [a-z0-9_-])" >&2
  exit 1
fi

DEPLOY="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}"
ENV_FILE="${FLEET_ENV_FILE:-$HOME/steadfaste-fleet/.env}"
CONFIG="$DEPLOY/gateway-$agent.yaml"
LABEL="com.fleet.gateway-$agent"
UNIT="fleet-gateway-$agent"
if [[ "$RUNNER" == "launchd" ]]; then
  TEMPLATE="${GATEWAY_PLIST_TEMPLATE:-$DEPLOY/templates/com.fleet.gateway-agent.plist}"
  JOB_DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
else
  TEMPLATE="${GATEWAY_UNIT_TEMPLATE:-$DEPLOY/templates/fleet-gateway-agent.service}"
  JOB_DEST="$HOME/.config/systemd/user/$UNIT.service"
fi
services_lib() {
  local here lib
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  lib="$here/lib/fleet-services.sh"                    # deployed: scripts/lib
  [[ -f "$lib" ]] || lib="$here/../lib/fleet-services.sh"  # repo
  echo "$lib"
}
if [[ ! -f "$CONFIG" && -f "$DEPLOY/gateway.yaml" ]]; then  # old name
  if [[ "$mode" == "--check" ]]; then
    echo "✗ no $CONFIG; $DEPLOY/gateway.yaml is the old name — run fleet-update.sh --force" >&2  # old name
    exit 1
  fi
  source "$(services_lib)"
  FLEET_DEPLOY_HOME="$DEPLOY" fleet_move_primary_gateway \
    || { echo "✗ gateway.yaml could not be renamed — nothing changed" >&2; exit 1; }  # old name
fi

[[ -f "$CONFIG" ]] || { echo "✗ no config at $CONFIG (start from gateway-$agent.example.yaml)" >&2; exit 1; }

# Validate the config against the env — fingerprints only, a token is never printed.
HERMES_ENV="${HERMES_ENV_FILE:-$HOME/.hermes/.env}"
python3 - "$CONFIG" "$ENV_FILE" "$DEPLOY" "$agent" "$HERMES_ENV" <<'PY'
import glob, hashlib, json, os, sys
config, env_file, deploy, agent, hermes_env = sys.argv[1:6]

def env_values(path):
    vals = {}
    try:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line.startswith("export "):
                line = line[7:]
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return vals

env = {**env_values(env_file), **{k: v for k, v in os.environ.items() if k.startswith("TELEGRAM")}}
fp = lambda s: hashlib.sha256(s.encode()).hexdigest()[:12]

def load(path):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError) as e:
        sys.exit(f"✗ {path}: not readable JSON ({e})")

cfg = load(config)
ns = str(cfg.get("state_namespace") or "")
if not ns:
    sys.exit(f"✗ {config}: set \"state_namespace\": \"{agent}\" — without it this bot "
             "shares /new, /model and /restart state with the other gateway")
ref = ((cfg.get("bots") or [{}])[0]).get("token_ref", "")
token = env.get(ref, "")
if not token:
    sys.exit(f"✗ {config}: token_ref {ref!r} is not set in {env_file}")

# The Hermes bot is TELEGRAM_BOT_TOKEN — in Hermes's own env, and the primary of the
# family in the fleet env (docs/env-vars.md). A check that found NEITHER did not
# happen, and the success line must not claim it did.
hermes_tokens = {t for t in (env_values(hermes_env).get("TELEGRAM_BOT_TOKEN", ""),
                             env.get("TELEGRAM_BOT_TOKEN", "")) if t}
if token in hermes_tokens:
    sys.exit(f"✗ {ref} is the Hermes bot (sha {fp(token)}) — it already has a poller")
if not hermes_tokens:
    print(f"⚠ Hermes bot token not found (TELEGRAM_BOT_TOKEN in {hermes_env} or "
          f"{env_file}) — NOT checked against it", file=sys.stderr)
for other in sorted(glob.glob(os.path.join(deploy, "gateway*.yaml"))):
    # Examples are deployed beside the live configs (gateway-claude.example.yaml)
    # and are never run, so they are not "another gateway".
    if ".example" in os.path.basename(other) or os.path.samefile(other, config):
        continue
    try:
        o = json.load(open(other, encoding="utf-8"))
    except (OSError, ValueError) as e:
        # A gateway whose config cannot be read cannot be checked for the same bot
        # or namespace — the one collision this script exists to refuse.
        sys.exit(f"✗ {os.path.basename(other)} cannot be read as JSON ({e}) — cannot "
                 "prove this bot differs from it; fix or move that file first")
    oref = ((o.get("bots") or [{}])[0]).get("token_ref", "")
    if oref and env.get(oref) == token:
        sys.exit(f"✗ {ref} is the same bot as {os.path.basename(other)} ({oref}, "
                 f"sha {fp(token)}) — one bot per agent")
    if str(o.get("state_namespace") or "") == ns:
        sys.exit(f"✗ state_namespace {ns!r} is already used by {os.path.basename(other)}")
against = ("Hermes and every other gateway" if hermes_tokens
           else "every other gateway (Hermes NOT checked)")
print(f"✓ {os.path.basename(config)}: token_ref {ref} (sha {fp(token)}), "
      f"state_namespace {ns}, distinct from {against}")
PY

# Backend runnability: every `kind: command` backend should define a `doctor`
# command (adapter self-check, e.g. `claude_control.py doctor` runs `claude
# --version`). A bot whose CLI is broken — a mise shim with no activated
# version exists and is executable, so every token check above passes and every
# turn dies at spawn (measured 2026-12-07 on moses) — must be caught HERE,
# before the bot is (re)loaded. A backend without a doctor gets a warning, not
# a failure: older configs still run, but a fresh install is told to add one.
python3 - "$CONFIG" <<'PY'
import json, os, subprocess, sys
config = sys.argv[1]
try:
    cfg = json.load(open(config, encoding="utf-8"))
except (OSError, ValueError) as e:
    sys.exit(f"✗ {config}: not readable JSON ({e})")
fails = 0
for b in cfg.get("backends", []):
    if b.get("kind") != "command":
        continue
    name = str(b.get("name") or "?")
    doc = (b.get("commands") or {}).get("doctor")
    if not doc or not (doc.get("argv") or []):
        print(f"⚠ backend {name!r}: no `commands.doctor` — runnability NOT "
              f"checked (add one: an adapter self-check, e.g. `claude --version`)")
        continue
    argv = [str(a) for a in doc["argv"]]
    env = dict(os.environ)
    for k, v in (b.get("env") or {}).items():
        if "{" in str(v):          # session/model templates have no value here
            continue
        env[str(k)] = str(v)
    timeout = float(doc.get("timeout_s", 60))
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           env=env)
    except subprocess.TimeoutExpired:
        print(f"✗ backend {name!r}: doctor timed out after {timeout:g}s")
        fails += 1
        continue
    except OSError as e:
        print(f"✗ backend {name!r}: doctor could not run ({e})")
        fails += 1
        continue
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:]
        print(f"✗ backend {name!r}: doctor FAILED (rc={r.returncode})"
              + (f" — {tail[0]}" if tail else ""))
        print(f"  this bot can never answer until its CLI runs — fix the "
              f"executable (a mise shim needs `mise use -g <tool>@latest`), "
              f"then re-run --check")
        fails += 1
    else:
        print(f"✓ backend {name!r}: doctor ok — {' '.join(argv)}")
if fails:
    sys.exit(f"{fails} backend(s) cannot run — refusing to validate/load")
PY

if [[ "$mode" == "--check" ]]; then
  exit 0
fi

# Render: the template's label, log and config become this agent's. --check above
# exits before this — validation never needs a template, only install does.
need_runner "load the gateway job"
# An install under the old name is moved first: never two pollers on one bot.
if [[ "$RUNNER" == "launchd" ]]; then
  source "$(services_lib)"
  FLEET_SERVICE_RUNNER=launchd fleet_move_launchd "gateway-$agent" \
    || { echo "✗ the old-name job could not be moved — nothing changed" >&2; exit 1; }
fi
[[ -f "$TEMPLATE" ]] || { echo "✗ no job template at $TEMPLATE (run fleet-update.sh)" >&2; exit 1; }
render_job "$agent" "$TEMPLATE" "$JOB_DEST" || exit 1

if [[ "$RUNNER" == "launchd" ]]; then
  if ! load_verified "$LABEL" "$JOB_DEST"; then
    echo "✗ $LABEL is not loaded after bootstrap — see ~/Library/Logs/$LABEL.log" >&2
    exit 1
  fi
  echo "✓ loaded $LABEL — log: ~/Library/Logs/$LABEL.log"
else
  if ! load_verified_systemd "$UNIT"; then
    echo "✗ $UNIT is not active after install — journalctl --user -u $UNIT.service" >&2
    exit 1
  fi
  echo "✓ loaded $UNIT.service — logs: journalctl --user -u $UNIT.service"
fi
