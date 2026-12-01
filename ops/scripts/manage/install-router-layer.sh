#!/usr/bin/env bash
# Install or upgrade the Jev decision layer on THIS host.
#
# Jev takes the cheap decisions (which model a turn needs, which skill to load,
# which search results to open) so the expensive model does only the thinking.
# It is OPTIONAL per host — this script is the one way to put it on a host, and
# it is idempotent, so re-running it is the upgrade path.
#
#   install-router-layer.sh --check          report what would change, change nothing
#   install-router-layer.sh                  install / upgrade, then verify
#   install-router-layer.sh --force-pools    also rewrite the routing pools (cost-ordered)
#   install-router-layer.sh --commit <sha>   pin a different upstream revision
#
# What it does, in order:
#   1. clone or fetch the upstream repo (MIT) at the PINNED commit
#   2. run its installer with --check, print that, then run it for real
#   3. `jev doctor` — key present, endpoint reachable, pools loaded
#   4. write COST-ORDERED routing pools if none exist (or --force-pools)
#   5. print a VERDICT
#
# It never prints a credential, never uses sudo, and never touches the API key:
# `jev setup-key` is a separate, private step the person runs themselves.
#
# WHY THE POOLS ARE WRITTEN HERE RATHER THAN LEFT TO `jev models suggest --write`:
# that command bands by price and on the first host it was installed on it put a
# model at the head of medium/coding costing 6.5x what we already run — and first
# fit wins, so switching routing on as-shipped would have RAISED spend on every
# medium coding turn. Measured $/M blended at the time of writing: our default
# 0.56, qwen3.7-flash 0.05, kimi-k2.7-code 3.66. The doctor's `Jev decision layer`
# check now fails a pool that leads with a dearer model while routing is on, so
# this mistake cannot ship quietly twice.
set -u

UPSTREAM="${JEV_UPSTREAM:-https://github.com/kerpopule/hermes-jev-skills.git}"
PIN="${JEV_PIN:-2f490beb7f07628366186f2b17eed6c36cc46b94}"
CHECKOUT="${JEV_CHECKOUT:-$HOME/hermes-jev-skills}"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
MODE="install"
FORCE_POOLS=0

while [ $# -gt 0 ]; do
  case "$1" in
    --check) MODE="check" ;;
    --force-pools) FORCE_POOLS=1 ;;
    --commit) shift; PIN="${1:-}" ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

say() { printf '%s\n' "$*"; }
die() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

command -v git >/dev/null 2>&1 || die "git is required"
command -v python3 >/dev/null 2>&1 || die "python3 is required (the kit is stdlib-only, 3.9+)"
[ -n "$PIN" ] || die "empty --commit; refusing to install an unpinned revision"

say "== 1. checkout $PIN =="
if [ -d "$CHECKOUT/.git" ]; then
  git -C "$CHECKOUT" fetch --quiet origin || die "could not fetch from $UPSTREAM"
  git -C "$CHECKOUT" checkout --quiet "$PIN" || die "could not check out $PIN"
  say "  updated $CHECKOUT"
else
  git clone --quiet "$UPSTREAM" "$CHECKOUT" || die "could not clone $UPSTREAM"
  git -C "$CHECKOUT" checkout --quiet "$PIN" || die "could not check out $PIN"
  say "  cloned $CHECKOUT"
fi
ACTUAL="$(git -C "$CHECKOUT" rev-parse HEAD)"
[ "$ACTUAL" = "$PIN" ] || say "  NOTE: HEAD is $ACTUAL, not the pin $PIN"
say "  revision: $ACTUAL"

say "== 2. the upstream installer =="
if [ "$MODE" = "check" ]; then
  python3 "$CHECKOUT/install.py" --check --hermes-home "$HERMES_HOME" || die "installer --check failed"
  say "  (check mode: nothing was installed)"
else
  # The pre-flight result is PRINTED and its failure is fatal: a check that fails
  # and is ignored is a check that was never run, and the real install would then
  # fail later with a worse message (or half-install).
  # The rc is captured in the SAME statement as the capture, deliberately: this
  # script sets -u but not -e, so any statement a later edit inserts between a
  # separate `... ; RC=$?` pair would silently reset $? and turn a FAILED
  # pre-flight into a passing one.
  PREFLIGHT_RC=0
  PREFLIGHT="$(python3 "$CHECKOUT/install.py" --check --hermes-home "$HERMES_HOME" 2>&1)" || PREFLIGHT_RC=$?
  [ -n "$PREFLIGHT" ] && printf '%s\n' "$PREFLIGHT"
  [ "$PREFLIGHT_RC" -eq 0 ] || die "the upstream installer's pre-flight check failed (rc=$PREFLIGHT_RC) — nothing was installed"
  python3 "$CHECKOUT/install.py" --hermes-home "$HERMES_HOME" || die "installer failed"
fi

DOCTOR_FAILED=0
DECISION_OK=0
say "== 3. jev doctor (decision model must be present AND reachable) =="
JEV_BIN="$HERMES_HOME/bin/jev"
[ -x "$JEV_BIN" ] || JEV_BIN="$(command -v jev 2>/dev/null || true)"
if [ -z "$JEV_BIN" ]; then
  say "  SKIP: no \`jev\` command found — the gateway picks it up from \$HERMES_HOME/bin after a restart"
elif [ "$MODE" = "check" ]; then
  say "  (check mode: not running doctor)"
else
  # Fail CLOSED on the decision model: routing must never be armed on a host that
  # cannot actually ask the decision model. `jev doctor`'s exit code alone is not
  # enough (it returns 0 even when pools carry warnings), so capture its stdout
  # and parse the JSON for the two fields that prove the model is usable: key
  # present and endpoint reachable. A doctor error, non-JSON output, a missing
  # key, or an unreachable endpoint are all hard failures — no routing.
  # The key usually lives in $HERMES_HOME/.env and Jev resolves it from the
  # PROCESS ENVIRONMENT first (jevkit/keystore.py), so a bare shell — or this
  # installer's own subprocess — reports "present: false, provider: absent"
  # for an env-only key the gateway has been deciding with all day. Source the
  # Hermes env immediately before the doctor so it sees the real state; never
  # echo the key (doctor reports presence/length only). (gisu 2026-12-01)
  set -a; source "$HERMES_HOME/.env" 2>/dev/null || true; set +a
  DOCTOR_RC=0
  DOCTOR_JSON="$("$JEV_BIN" doctor 2>&1)" || DOCTOR_RC=$?
  if [ "$DOCTOR_RC" -ne 0 ]; then
    printf '%s\n' "$DOCTOR_JSON" | head -5
    say "  FAIL: \`jev doctor\` exited $DOCTOR_RC — the decision model could not be reached"
    DOCTOR_FAILED=1
  elif python3 -c '
import json,sys
try:
    d = json.loads(sys.stdin.read())
except Exception:
    print("FAIL: jev doctor returned non-JSON"); sys.exit(1)
key = d.get("key") or {}; jev = d.get("jev") or {}
if key.get("present") is not True:
    print("FAIL: decision model key is NOT set (run `jev setup-key` on this machine)"); sys.exit(1)
if jev.get("reachable") is not True:
    print("FAIL: decision model endpoint is NOT reachable"); sys.exit(1)
print("ok: decision model present and reachable")
' <<<"$DOCTOR_JSON"; then
    DECISION_OK=1
  else
    DOCTOR_FAILED=1
  fi
fi

say "== 4. cost-ordered routing pools =="
POOLS="$HERMES_HOME/jev/routing.json"
if [ -f "$POOLS" ] && [ "$FORCE_POOLS" -eq 0 ]; then
  say "  pools already exist at $POOLS (use --force-pools to reorder them)"
elif [ "$MODE" = "check" ]; then
  say "  would write $POOLS with the cheap model first in every simple/medium pool"
else
  if [ -x "$JEV_BIN" ]; then
    if ! SEED_OUT="$("$JEV_BIN" models suggest --write 2>&1)"; then
      say "  WARN: \`jev models suggest --write\` failed; writing the cost-ordered draft directly. Its output:"
      printf '%s\n' "$SEED_OUT" | head -5
    fi
  else
    say "  WARN: no \`jev\` command yet; writing the cost-ordered draft directly"
  fi
  # The fallback is a script, not an inline heredoc, so the rescue path is
  # testable: tests/test_router_pools_seed.py exercises exactly these inputs.
  python3 "$(dirname "$0")/router-pools-seed.py" "$POOLS" || die "could not write $POOLS"
fi

say
if [ "$MODE" = "check" ]; then
  say "VERDICT: check complete — nothing changed"
  exit 0
fi
if [ "$DOCTOR_FAILED" -ne 0 ]; then
  say "VERDICT: installed/upgraded at $ACTUAL, but NOT VERIFIED — \`jev doctor\` failed above, so routing is NOT enabled"
  exit 1
fi

say "== 5. enable routing (default ON for every profile) =="
STATE_FILE="$HERMES_HOME/jev/state.json"
# Routing defaults ON for any host that installs the layer, so the fleet's
# cheaper-to-better auto-routing is live without a human flipping a switch.
# Written to the SHARED state file (the default for every profile; a profile's
# own setting still wins), the same file `/jev routing on` would write.
if [ "$DECISION_OK" -eq 1 ]; then
  if STATE_FILE="$STATE_FILE" mkdir -p "$(dirname "$STATE_FILE")" && STATE_FILE="$STATE_FILE" python3 -c '
import json, os
p = os.environ["STATE_FILE"]
state = {}
try:
    state = json.load(open(p, encoding="utf-8"))
except Exception:
    state = {}
if not isinstance(state, dict):
    state = {}
state["routing"] = "on"
with open(p, "w", encoding="utf-8") as fh:
    json.dump(state, fh, indent=2)
print("  routing: on -> %s" % p)
' ; then
    say "  ok: routing enabled in shared state (default for every profile)"
  else
    say "  WARN: could not write $STATE_FILE — routing stays off; enable with \`/jev routing on\`"
    DOCTOR_FAILED=1
  fi
else
  say "  WARN: decision model not verified above — routing NOT enabled"
  DOCTOR_FAILED=1
fi

if [ "$DOCTOR_FAILED" -ne 0 ]; then
  say "VERDICT: installed/upgraded at $ACTUAL, but routing is NOT enabled (decision model not verified above)"
  exit 1
fi
say "VERDICT: installed/upgraded at $ACTUAL, doctor verified, routing ON"
say "NEXT: restart the gateway (the plugin loads at start), then in a session:"
say "  /jev            status   (should show \"routing: on\")"
say "  /jev notice on           if you want the one-line routing notice on routed replies"
