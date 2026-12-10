#!/usr/bin/env bash
# Hourly (cron-manifest.yaml): remove finished worktrees of the fleet repo itself
# (agents in other repos remove their own), then old temp trees and docker's
# dangling images and old build cache. Rules: agent-janitor.py, disk-cleanup.py.
set -euo pipefail
scripts="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/scripts"
python3 "$scripts/agent-janitor.py" --apply --no-tasks --quiet --repo "$HOME/steadfaste-fleet" ||
  echo "agent-janitor failed" >&2
exec python3 "$scripts/disk-cleanup.py" --apply
