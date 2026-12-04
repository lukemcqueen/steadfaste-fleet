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
# pollers on one bot 409 and the live channel loses); or a telegram-agents kit home
# uses that token too, or a kit home cannot be checked (the tga-token-check block).
#
#   --user-home <dir>   TEST ONLY: the kit-token check looks for kit homes under <dir>
#                       instead of the uid's home (works with install, --check and
#                       --restart-loaded; prints a TEST MODE line on stderr).
set -euo pipefail

# Options anywhere on the line: --user-home <dir> is taken out, the rest stay positional.
tga_user_home_arg=""
_positional=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --user-home)
      if [[ $# -lt 2 || -z "$2" ]]; then
        echo "usage: install-gateway-agent.sh ... --user-home <dir>" >&2
        exit 1
      fi
      tga_user_home_arg="$2"
      shift 2 ;;
    *) _positional+=("$1"); shift ;;
  esac
done
set -- ${_positional[@]+"${_positional[@]}"}
if [[ -n "$tga_user_home_arg" ]]; then
  echo "TEST MODE: kit-token check uses $tga_user_home_arg" >&2
fi

DEPLOY="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}"
ENV_FILE="${FLEET_ENV_FILE:-$HOME/steadfaste-fleet/.env}"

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

# Print the fleet job <agent>'s bot token on stdout (no newline): bots[0].token_ref of
# $DEPLOY/gateway-<agent>.yaml, looked up in $ENV_FILE with TELEGRAM* process vars on
# top — the same rule the config validation below uses. Silent; rc 0 = token printed,
# 124 = not read within its own fixed 10 s alarm (a FIFO, a hung mount), anything else
# = no token (python3 absent, config unreadable, token_ref unset).
# Usage: read_job_token <agent>
read_job_token() {
  python3 - "$DEPLOY/gateway-$1.yaml" "$ENV_FILE" <<'PY'
import json, os, signal, sys
signal.signal(signal.SIGALRM, lambda *_: os._exit(124))
signal.setitimer(signal.ITIMER_REAL, 10)
config, env_file = sys.argv[1:3]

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

try:
    env = {**env_values(env_file), **{k: v for k, v in os.environ.items() if k.startswith("TELEGRAM")}}
    cfg = json.load(open(config, encoding="utf-8"))
    ref = ((cfg.get("bots") or [{}])[0]).get("token_ref", "")
    token = env.get(ref, "")
except Exception:
    sys.exit(1)
if not token:
    sys.exit(1)
signal.setitimer(signal.ITIMER_REAL, 0)
sys.stdout.write(token)
PY
}

# BEGIN tga-token-check
# Refuse a fleet bot token that a telegram-agents kit home also uses. The kit-side
# lookup is ALL in tga_homes.py (token on stdin; prints MATCH <home> / CANNOT <path>
# <reason>; rc 10 match, 11 cannot check, 0 clean). Which tga_homes.py is decided by
# this script's own location ONLY: the repo layout (.../ops/scripts/install inside a
# git checkout) uses ops/telegram-agents/tga_homes.py, any other location uses the
# tga_homes.py deployed beside this script. No fallback between the two.
tga_sd="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
case "$tga_sd" in
  */ops/scripts/install)
    if [[ -e "$tga_sd/../../../.git" ]]; then
      tga_helper="$tga_sd/../../telegram-agents/tga_homes.py"
    else
      tga_helper="$tga_sd/tga_homes.py"
    fi ;;
  *) tga_helper="$tga_sd/tga_homes.py" ;;
esac

# Run the helper for one token and print what it found, in its order:
#   mode install -> "refused: ..." lines (the caller prints "nothing installed")
#   mode restart -> "warning: ..." lines
# Returns 0 when the token is clean, 1 otherwise. Any helper outcome that is not
# exactly the contract (rc not 0/10/11, rc 0 with output, rc 10/11 without lines,
# rc 10 without a MATCH, rc 11 with one, a line of neither form) is "helper failed",
# and then the helper's stdout is discarded.
# Usage: tga_check_token <label> <token> <install|restart>
tga_check_token() {
  local label="$1" token="$2" mode="$3" out hrc errf body line path reason r
  local ok=1 n_match=0 n_lines=0 rendered=""
  errf="$(mktemp "${TMPDIR:-/tmp}/tga-check.XXXXXX")"
  out="$(
    set +e +o pipefail
    if [[ -n "$tga_user_home_arg" ]]; then
      printf '%s\n' "$token" | python3 -I "$tga_helper" check-token --user-home "$tga_user_home_arg" 2>"$errf"
    else
      printf '%s\n' "$token" | python3 -I "$tga_helper" check-token 2>"$errf"
    fi
    echo "tga-rc:${PIPESTATUS[1]}"
  )"
  # The helper's own TEST MODE line repeats ours; the rest of its stderr passes on.
  grep -v -x -F "TEST MODE: kit-token check uses $tga_user_home_arg" "$errf" >&2 || true
  rm -f "$errf"
  hrc="${out##*tga-rc:}"
  body="${out%tga-rc:*}"
  case "$hrc" in 0|10|11) ;; *) ok=0 ;; esac
  if [[ $ok -eq 1 ]]; then
    while IFS= read -r line; do
      [[ -z "$line" ]] && continue
      n_lines=$((n_lines + 1))
      case "$line" in
        "MATCH "?*)
          n_match=$((n_match + 1))
          if [[ "$mode" == install ]]; then
            rendered="${rendered}refused: $label uses a token also used by kit home ${line#MATCH }"$'\n'
          else
            rendered="${rendered}warning: $label uses a token also used by kit home ${line#MATCH }; it will crash-loop until one of them changes token"$'\n'
          fi ;;
        "CANNOT "?*)
          reason=""
          for r in "unreadable" "not searchable" "home lookup failed" "not a regular file" "timed out"; do
            case "$line" in "CANNOT "?*" $r") reason="$r"; break ;; esac
          done
          if [[ -z "$reason" && "$line" =~ \ (line\ [0-9]+:\ not\ an\ absolute\ or\ ./\ path)$ ]]; then
            reason="${BASH_REMATCH[1]}"
          fi
          if [[ -z "$reason" ]]; then ok=0; break; fi
          path="${line#CANNOT }"
          path="${path% "$reason"}"
          if [[ -z "$path" ]]; then ok=0; break; fi
          if [[ "$mode" == install ]]; then
            rendered="${rendered}refused: cannot verify against $path ($reason)"$'\n'
          else
            rendered="${rendered}warning: cannot verify against $path ($reason); token overlap not checked"$'\n'
          fi ;;
        *) ok=0; break ;;
      esac
    done <<< "$body"
  fi
  if [[ $ok -eq 1 ]]; then
    case "$hrc" in
      0)  [[ $n_lines -eq 0 ]] || ok=0 ;;
      10) [[ $n_match -gt 0 ]] || ok=0 ;;
      11) [[ $n_lines -gt 0 && $n_match -eq 0 ]] || ok=0 ;;
    esac
  fi
  if [[ $ok -eq 0 ]]; then
    if [[ "$mode" == install ]]; then
      echo "refused: cannot verify kit-token overlap (helper failed: rc $hrc)"
    else
      echo "warning: cannot verify kit-token overlap (helper failed: rc $hrc); token overlap not checked"
    fi
    return 1
  fi
  [[ "$hrc" == 0 ]] && return 0
  printf '%s' "$rendered"
  return 1
}
# END tga-token-check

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
  # Kit-token overlap, AFTER every restart so no check can delay one: warnings only,
  # and the exit code stays the restart loop's.
  for plist in "$HOME"/Library/LaunchAgents/com.hermes.fleet-gateway-*.plist; do
    [[ -f "$plist" ]] || continue
    label="$(basename "$plist" .plist)"
    launchctl list "$label" >/dev/null 2>&1 || continue
    job_token=""
    if ! job_token="$(read_job_token "${label#com.hermes.fleet-gateway-}")" || [[ -z "$job_token" ]]; then
      echo "warning: cannot read $label's token; token overlap not checked"
      continue
    fi
    tga_check_token "$label" "$job_token" restart || true
  done
  exit "$rc"
fi

agent="${1:-}"
mode="${2:-install}"
if [[ ! "$agent" =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]]; then
  echo "usage: install-gateway-agent.sh <agent> [--check]   (agent: [a-z0-9_-])" >&2
  exit 1
fi

CONFIG="$DEPLOY/gateway-$agent.yaml"
LABEL="com.hermes.fleet-gateway-$agent"
TEMPLATE="${GATEWAY_PLIST_TEMPLATE:-$DEPLOY/templates/com.hermes.fleet-gateway.plist}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

[[ -f "$CONFIG" ]] || { echo "✗ no config at $CONFIG (start from gateway-$agent.example.yaml)" >&2; exit 1; }
[[ -f "$TEMPLATE" ]] || { echo "✗ no plist template at $TEMPLATE (run fleet-update.sh)" >&2; exit 1; }

# Read the token first, under its own 10 s bound (a FIFO or hung-mount env file must
# not hang the install). A token that cannot be read otherwise is reported by the
# validation below, with its reason.
JOB_TOKEN=""
token_rc=0
JOB_TOKEN="$(read_job_token "$agent")" || token_rc=$?
if [[ $token_rc -eq 124 ]]; then
  echo "✗ $ENV_FILE: could not read the token within 10 s" >&2
  exit 1
fi
if [[ $token_rc -eq 0 && -n "$JOB_TOKEN" ]]; then
  if ! tga_check_token "$LABEL" "$JOB_TOKEN" install; then
    echo "nothing installed"
    exit 1
  fi
fi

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

# The validation passed, so the token is set; a read that failed anyway was not checked.
if [[ $token_rc -ne 0 || -z "$JOB_TOKEN" ]]; then
  echo "✗ could not read the token for $LABEL — kit-token overlap not checked; nothing installed" >&2
  exit 1
fi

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
