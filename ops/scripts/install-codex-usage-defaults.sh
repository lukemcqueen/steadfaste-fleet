#!/usr/bin/env bash
# Fleet's Codex native compaction default. Uses Codex's own config API.
set -euo pipefail

case "$#" in
  0) ;;
  1)
    case "$1" in
      --check) ;;
      --remove) echo "Codex usage defaults: retained native compaction settings"; exit 0 ;;
      *) exit 2 ;;
    esac
    ;;
  *) exit 2 ;;
esac

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMMON="${HERE}/mcp-surface.inc.sh"
if [[ ! -f "$COMMON" ]]; then COMMON="${HERE}/install/mcp-surface.inc.sh"; fi
. "$COMMON"
CODEX="$(resolve_cli codex || true)"
if [[ -z "$CODEX" ]]; then
  echo "Codex usage defaults: Codex is not installed"
  exit 0
fi

PY="${FLEET_PYTHON:-${HOME}/.steadfaste-fleet/venv/bin/python3}"
if [[ ! -x "$PY" ]]; then PY="$(resolve_python || true)"; fi
if [[ -z "$PY" ]]; then
  echo "Codex usage defaults: no Python interpreter found" >&2
  exit 3
fi

export PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}"
exec "$PY" -m fleet_lib.codex_usage_defaults "$CODEX" "$@"
