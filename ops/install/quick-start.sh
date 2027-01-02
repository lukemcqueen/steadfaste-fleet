#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
#  Steadfaste Fleet — Quick Start (the lean public install, plan I4)
#
#  From a git clone (a ZIP download is not supported):
#    git clone https://github.com/lukemcqueen/steadfaste-fleet.git ~/steadfaste-fleet
#    bash ~/steadfaste-fleet/ops/install/quick-start.sh [--check]
#
#  preflight (git, python3 >= 3.11, bash >= 3.2) → record this clone as the source
#  dir → deploy to ~/.steadfaste-fleet (fleet-update.sh --no-wire) → `fleet
#  install` (every harness present on this host, git hooks, the daily update
#  job) → `fleet doctor`. Agent identity comes from the same os-config.sh
#  routine install.sh uses (AGENT_NAME env, else ~/.steadfaste-fleet/agent.env).
#
#  --check   preflight only; writes nothing.
#
#  The full host stack (Ollama, knowledge brain, dashboard, nginx) is
#  ops/install/install.sh. bash 3.2 compatible (macOS /bin/bash).
# ─────────────────────────────────────────────────────────────
set -euo pipefail

_qs_usage() {
  echo "Usage: bash quick-start.sh [--check]"
  echo "  --check   preflight only; writes nothing"
}

CHECK=false
for _qs_arg in "$@"; do
  case "$_qs_arg" in
    --check) CHECK=true ;;
    -h|--help) _qs_usage; exit 0 ;;
    *) echo "quick-start.sh: unknown option: ${_qs_arg}" >&2; _qs_usage >&2; exit 2 ;;
  esac
done

# The clone root, canonicalised the same way install.sh's I0 does.
_QS_HERE="$(cd -P "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
REPO_ROOT="$(cd -P "${_QS_HERE}/../.." && pwd)"
if [[ ! -f "${REPO_ROOT}/ops/scripts/install/local-install.inc.sh" ]]; then
  echo "quick-start.sh: run it from a steadfaste-fleet git clone (ops/install/quick-start.sh);" >&2
  echo "  install with: git clone https://github.com/lukemcqueen/steadfaste-fleet.git ~/steadfaste-fleet (a ZIP download is not supported)" >&2
  exit 1
fi
# shellcheck source=../scripts/install/local-install.inc.sh
. "${REPO_ROOT}/ops/scripts/install/local-install.inc.sh"

if $CHECK; then
  fleet_preflight --check
  exit $?
fi

echo ""
echo "Steadfaste Fleet — Quick Start (source: ${REPO_ROOT})"
fleet_local_install
