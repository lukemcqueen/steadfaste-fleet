#!/usr/bin/env bash
# Hourly (cron-manifest.yaml): remove finished worktrees of the fleet repo itself
# (agents in other repos remove their own), then old temp trees and docker's
# dangling images and old build cache. Rules: agent-janitor.py, disk-cleanup.py.
# Last, land finished work that no session landed (fleet-land.py sweep).
set -euo pipefail
scripts="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/scripts"
python3 "$scripts/agent-janitor.py" --apply --no-tasks --quiet --repo "$HOME/steadfaste-fleet" ||
  echo "agent-janitor failed" >&2
rc=0
python3 "$scripts/disk-cleanup.py" --apply || rc=$?
python3 "$scripts/fleet-land.py" sweep || echo "fleet-land sweep failed" >&2
exit "$rc"
