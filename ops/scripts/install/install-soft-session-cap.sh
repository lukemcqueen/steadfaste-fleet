#!/usr/bin/env bash
# Apply the Fleet context budget through Hermes's native configuration CLI.
set -euo pipefail

# Native settings can be owned by the operator. Unregistering Fleet does not
# have enough provenance to delete a configured limit safely.
case "${1:-}" in
  "") ;;
  --remove) echo "Hermes usage defaults: retained native compaction settings"; exit 0 ;;
  *) exit 2 ;;
esac
if [[ $# -gt 1 ]]; then exit 2; fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "${HERE}/mcp-surface.inc.sh"
HERMES_CMD="$(resolve_cli hermes || true)"
if [[ -z "$HERMES_CMD" ]]; then
  echo "Hermes usage defaults: Hermes is not installed"
  exit 0
fi

# This existing per-host override still takes priority over the Fleet default.
CAP="${SOFT_SESSION_CAP_TOKENS:-}"
FLEET_ENV="${HOME}/steadfaste-fleet/.env"
if [[ -z "$CAP" && ( -e "$FLEET_ENV" || -L "$FLEET_ENV" ) ]]; then
  if ! CAP="$(awk '/^SOFT_SESSION_CAP_TOKENS=/ {
      cap = substr($0, length("SOFT_SESSION_CAP_TOKENS=") + 1); gsub(/"/, "", cap)
    } END { print cap }' "$FLEET_ENV")"; then
    echo "Hermes usage defaults: could not read the per-host context override" >&2
    exit 3
  fi
fi

KEY="compression.threshold_tokens"
CURRENT="$("$HERMES_CMD" config get "$KEY" --json)"
if [[ -z "$CAP" ]]; then
  PY="$(resolve_python)"
  SCRIPTS="$HERE"
  if [[ -f "$HERE/../fleet_lib/context_budget.py" ]]; then SCRIPTS="$(dirname "$HERE")"; fi
  CAP="$(PYTHONPATH="$SCRIPTS${PYTHONPATH:+:$PYTHONPATH}" "$PY" -c '
import json
import sys
from fleet_lib.context_budget import COMPACT_AT_TOKENS

current = json.loads(sys.argv[1])
if current is not None and (type(current) is not int or current < 1):
    sys.exit("Hermes usage defaults: native compaction limit is invalid")
print(min(current, COMPACT_AT_TOKENS) if current is not None else COMPACT_AT_TOKENS)
' "$CURRENT")"
fi

if [[ ! "$CAP" =~ ^[1-9][0-9]{0,8}$ ]]; then
  echo "Hermes usage defaults: compaction limit must be a positive integer" >&2
  exit 3
fi
if [[ "$CURRENT" == "$CAP" ]]; then
  echo "Hermes usage defaults: native compaction limit already set"
  exit 0
fi

"$HERMES_CMD" config set "$KEY" "$CAP" >/dev/null
if [[ "$("$HERMES_CMD" config get "$KEY" --json)" != "$CAP" ]]; then
  echo "Hermes usage defaults: Hermes did not confirm the configured limit" >&2
  exit 3
fi
echo "Hermes usage defaults: native compaction limit set to $CAP tokens"
