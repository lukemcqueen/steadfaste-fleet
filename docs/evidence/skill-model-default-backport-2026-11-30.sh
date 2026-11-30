#!/usr/bin/env bash
# Evidence: hermes-model-config skill backport — the stale model.default
# writer claim is corrected at the source, and the repo copy now equals the
# deployed copy (deployed->repo backport, per the file's provenance header).
set -u
REPO="${FLEET_REPO:-$HOME/steadfaste-fleet}"
SKILL=skills/devops/hermes-model-config/SKILL.md
DEPLOYED_SKILL="$HOME/.hermes/skills/devops/hermes-model-config/SKILL.md"
MATERIALIZER=ops/scripts/manage/materialize-fleet-model.sh

fails=0
claim() { # claim <name> <cmd...>
  local name="$1"; shift
  if "$@" >/dev/null 2>&1; then
    printf 'PASS  %s\n' "$name"
  else
    printf 'FAIL  %s\n' "$name"; fails=$((fails+1))
  fi
}

cd "$REPO" || { echo "FAIL  cd $REPO"; exit 1; }

# 1. The stale claim ("no fleet installer writes it") is gone from BOTH copies.
claim "1 stale-claim-absent-repo" bash -c "! grep -q 'no fleet installer writes it' '$SKILL'"
claim "2 stale-claim-absent-deployed" bash -c "! grep -q 'no fleet installer writes it' '$DEPLOYED_SKILL'"

# 2. The correct mechanism is stated in the repo copy: the materializer IS the writer.
claim "3 repo-mentions-materialize-fleet-model" grep -q "materialize-fleet-model.sh" "$SKILL"

# 3. The writer really exists and is invoked by fleet-update (run on every host).
claim "4 materializer-exists" test -f "$MATERIALIZER"
claim "5 fleet-update-invokes-materializer" grep -q "materialize-fleet-model" ops/scripts/fleet-update.sh

# 4. Repo source == deployed copy (zero diff, both directions).
claim "6 repo-equals-deployed" diff -q "$DEPLOYED_SKILL" "$SKILL"

# 5. Repo file is committed clean (no uncommitted changes to it).
claim "7 repo-clean" bash -c "git diff --quiet -- '$SKILL'"

echo "----"
if [ "$fails" -eq 0 ]; then echo "ALL CLAIMS PASS"; else echo "FAILED CLAIMS: $fails"; exit 1; fi
