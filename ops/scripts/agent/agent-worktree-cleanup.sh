#!/usr/bin/env bash
# Hourly (cron-manifest.yaml): remove completed git worktrees — landed on
# origin/main, clean, idle and unused. Rules and safety: agent-janitor.py.
set -euo pipefail
exec python3 "${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/scripts/agent-janitor.py" \
  --apply --no-tasks --quiet --repo "$HOME/steadfaste-fleet" --discover
