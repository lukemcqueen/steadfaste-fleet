#!/usr/bin/env bash
# install-gateway-agent.sh — run ONE MORE coding agent on Telegram, on its own bot.
#
# The fleet gateway serves one bot per process. Every coding agent (pi, claude,
# codex, opencode, …) gets:
#
#   config   ~/.steadfaste-fleet/gateway-<agent>.yaml   (a `kind: command` backend,
#            its own `state_namespace`, its own `bots[0].token_ref`)
#   job      com.hermes.fleet-gateway-<agent>            (launchd, rendered here from
#            docs/templates/com.hermes.fleet-gateway.plist — the same guard, venv
#            and /restart exit-75 policy as the original gateway)
#   log      ~/Library/Logs/com.hermes.fleet-gateway-<agent>.log
#
# Adding agent #N is therefore: an adapter if its CLI needs one (pi_control.py,
# claude_control.py), a config, a bot token in ~/steadfaste-fleet/.env, and
#
#   bash install-gateway-agent.sh <agent>            # render + (re)load the job
#   bash install-gateway-agent.sh <agent> --check    # validate only, change nothing
#
# Refuses (exit 1, nothing loaded) when: the config is missing or not JSON; it has
# no state_namespace (two bots see the same chat id — shared per-chat state makes
# /new on one bot rotate another agent's session); its token_ref is unset; or that
# token is the SAME bot as the Hermes gateway or any other gateway-*.yaml (two
# pollers on one bot 409 and the live channel loses).
set -euo pipefail

# Bootstrap a job and PROVE it is loaded: `launchctl` can exit 0 while printing an
# error, and a bootstrap issued right after a bootout can race the teardown — so the
# result is read back with `launchctl list`, retrying a few times before failing.
# Prints the last launchctl output on failure. Usage: load_verified <label> <plist>
load_verified() {
  local label="$1" plist="$2" out=""
  launchctl bootout "gui/$(id -u)/$label" >/dev/null 2>&1 || true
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

# --restart-loaded: called by fleet-update.sh after a deploy, because every
# per-agent gateway runs the deployed daemon code. Restarts ONLY the jobs launchd
# has loaded right now: a job an operator unloaded (a bot paused for a token
# problem) stays unloaded — a deploy must never re-enable it. Each restart is
# VERIFIED by `launchctl list <label>` afterwards, because `launchctl` can exit 0
# while printing an error. Exit 1 if any loaded job did not come back.
if [[ "${1:-}" == "--restart-loaded" ]]; then
  rc=0
  for plist in "$HOME"/Library/LaunchAgents/com.hermes.fleet-gateway-*.plist; do
    [[ -f "$plist" ]] || continue
    label="$(basename "$plist" .plist)"
    if ! launchctl list "$label" >/dev/null 2>&1; then
      echo "  ⊘ $label is not loaded — left as it is (load it with install-gateway-agent.sh)"
      continue
    fi
    if load_verified "$label" "$plist"; then
      echo "  ✓ restarted $label"
    else
      echo "  ✗ $label did not come back after restart" >&2
      rc=1
    fi
  done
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
LABEL="com.hermes.fleet-gateway-$agent"
TEMPLATE="${GATEWAY_PLIST_TEMPLATE:-$DEPLOY/templates/com.hermes.fleet-gateway.plist}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

[[ -f "$CONFIG" ]] || { echo "✗ no config at $CONFIG (start from gateway-$agent.example.yaml)" >&2; exit 1; }
[[ -f "$TEMPLATE" ]] || { echo "✗ no plist template at $TEMPLATE (run fleet-update.sh)" >&2; exit 1; }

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

if [[ "$mode" == "--check" ]]; then
  exit 0
fi

# Render: the template's label, log and config become this agent's.
mkdir -p "$(dirname "$PLIST")"
sed -e "s#<string>com.hermes.fleet-gateway</string>#<string>$LABEL</string>#" \
    -e "s#com.hermes.fleet-gateway.log#$LABEL.log#" \
    -e "s#\.steadfaste-fleet/gateway.yaml#.steadfaste-fleet/gateway-$agent.yaml#" \
    "$TEMPLATE" > "$PLIST.tmp"
grep -q "<string>$LABEL</string>" "$PLIST.tmp" && grep -q "gateway-$agent.yaml" "$PLIST.tmp" \
  || { rm -f "$PLIST.tmp"; echo "✗ template did not render (label/config not substituted)" >&2; exit 1; }
plutil -lint "$PLIST.tmp" >/dev/null
mv "$PLIST.tmp" "$PLIST"

if ! load_verified "$LABEL" "$PLIST"; then
  echo "✗ $LABEL is not loaded after bootstrap — see ~/Library/Logs/$LABEL.log" >&2
  exit 1
fi
echo "✓ loaded $LABEL — log: ~/Library/Logs/$LABEL.log"
