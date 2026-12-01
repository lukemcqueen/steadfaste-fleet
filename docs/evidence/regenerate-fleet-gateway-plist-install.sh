#!/usr/bin/env bash
# Regenerate and verify docs/evidence/fleet-gateway-plist-install-2026-12-01.txt —
# the committed, re-runnable target for the fleet-gateway plist install change
# (see ADV-8711-1: the gate-suite claim must be reproducible from a committed
# artifact, not asserted in a transcript). Run from anywhere:
#   bash docs/evidence/regenerate-fleet-gateway-plist-install.sh
# On any gate failure the wrapped command exits nonzero and this script exits
# nonzero too — a broken run is never a clean artifact (make-evidence default).
#
# The artifact is regenerated to a TEMP file first, and its body (everything
# except the Running:/rc:/when: header and the trailing sha256: line) is
# compared against the committed capture. A body mismatch = evidence drift and
# the script exits nonzero without touching the committed file. The header and
# sha trailer are timestamp-dependent, so byte equality across runs is
# impossible — the deterministic body is the reproducibility contract.
set -euo pipefail
cd "$(dirname "$0")/../.." || exit 1

OUT="${FLEET_GATEWAY_EVIDENCE_OUT:-docs/evidence/fleet-gateway-plist-install-2026-12-01.txt}"
TMP="$(mktemp)"
trap 'rm -f "$TMP" "$TMP.body" "$OUT.body"' EXIT

# The gate suite as ONE bash -c string (deterministic body; the drift-control
# test overrides it with a fast stub so it never recurses into this suite).
GATE_CMD='bash tests/test-restart-fleet-gateway.sh && bash -n ops/scripts/fleet-update.sh tests/test-restart-fleet-gateway.sh && python3 ops/scripts/quality/adversarial-verify.py --file ops/scripts/fleet-update.sh --level A4 --gate && python3 ops/scripts/quality/adversarial-verify.py --file tests/test-restart-fleet-gateway.sh --level A4 --gate'
RUN_CMD="${FLEET_GATEWAY_EVIDENCE_CMD:-$GATE_CMD}"
bash ops/scripts/make-evidence.sh "$TMP" -- bash -c "$RUN_CMD"

# Structural validation: both captures must carry the make-evidence header and
# a sha256 trailer, and the extracted body must be nonempty — an empty or
# partial body must never be compared as "matching" and installed (ADV-8711-2).
for f in "$OUT" "$TMP"; do
  grep -q '^Running: ' "$f" || { echo "make-evidence: $f missing Running header" >&2; exit 1; }
  grep -q '^rc: ' "$f"      || { echo "make-evidence: $f missing rc line" >&2; exit 1; }
  tail -n 1 "$f" | grep -q '^sha256: ' || { echo "make-evidence: $f missing sha256 trailer" >&2; exit 1; }
done

# Deterministic body: drop the 4-line header (Running/rc/when/blank) and the
# trailing sha256 trailer line.
sed -n '5,$p' "$OUT" | sed '$d' > "$OUT.body"
sed -n '5,$p' "$TMP" | sed '$d' > "$TMP.body"
[ -s "$OUT.body" ] || { echo "make-evidence: committed capture body is empty" >&2; exit 1; }
[ -s "$TMP.body" ] || { echo "make-evidence: regenerated body is empty" >&2; exit 1; }
if ! diff -u "$OUT.body" "$TMP.body" > /dev/null; then
  echo "make-evidence: regenerated body differs from the committed capture — evidence drift" >&2
  echo "  committed: $OUT" >&2
  echo "  fresh:     $TMP (kept; inspect the diff)" >&2
  diff -u "$OUT.body" "$TMP.body" | head -40 >&2
  exit 1
fi

mv "$TMP" "$OUT"
bash ops/scripts/make-evidence.sh --verify "$OUT"
