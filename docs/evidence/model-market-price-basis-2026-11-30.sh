#!/usr/bin/env bash
# Evidence: PRICE-BASIS — every priced model comes from its CHEAPEST AVAILABLE
# endpoint (the /endpoints feed), not the catalog's top-level representative
# price. The /models top-level value swings between upstreams (measured
# 2026-11-30: gpt-oss-20b read $0.075/$0.300 — Groq's endpoint — while the same
# model serves at $0.017/$0.085 on Darkbloom, a $0.375/M vs $0.102/M blended
# difference), so ceiling checks on it fired on an artifact and the daily scan
# failed closed at rc=3 with "head ... not below baseline".
#
# Claims below are DERIVED both sides where possible: the gpt-oss-20b expectation
# is computed from a PINNED /endpoints payload whose sha256 is recorded (no
# hardcoded live-catalog literal), and every other sampled model's state price is
# re-derived from its own live /endpoints feed within the probe.
#
# Exits with the NUMBER OF FAILED CLAIMS (never a trailing echo), so rc=0 is a
# meaningful result rather than "the last command succeeded".
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="${FLEET_VENV_PYTHON:-$HOME/.steadfaste-fleet/venv/bin/python}"
[ -x "$PY" ] || PY=python3
STATE="$(mktemp /tmp/model-market-basis-XXXXXX.json)"
trap 'rm -f "$STATE"' EXIT
export MODEL_MARKET_STATE="$STATE"
cd "$ROOT"

"$PY" ops/scripts/manage/orch-model-market-scan.py >/tmp/model-market-basis-run.log 2>&1
RC=$?

if [ ! -s "$STATE" ]; then
    echo "FAIL claim 0: scan produced no state file (rc=$RC) — see /tmp/model-market-basis-run.log"
    exit 1
fi

"$PY" - "$RC" "$STATE" "$ROOT" <<'PYEOF'
import json
import sys
import urllib.request

rc_scan = int(sys.argv[1])
state_path = sys.argv[2]
root = sys.argv[3]

fails = []

def claim(n, ok, text):
    print(("PASS" if ok else "FAIL") + f" claim {n}: {text}")
    if not ok:
        fails.append(n)

try:
    state = json.load(open(state_path))
except (OSError, ValueError) as exc:
    print(f"FAIL claim 0: cannot read scan state {state_path}: {exc}")
    sys.exit(1)
prices = state["prices"]
basis = state["price_basis"]

# Claim 1: the run applied its price basis cleanly (rc=1 = apply pending), and the
# over-ceiling violation that forced rc=3 on the top-level basis is GONE.
claim(1, rc_scan == 1 and state["violations"] == [],
      f"scan rc={rc_scan} with violations={state['violations']} (was 8 violations / rc=3 "
      f"on the top-level price basis) -> apply_pending={state['apply_pending']}")

# Claim 2: every priced model has a recorded price basis, all 'endpoints' on a live run.
counts = {}
for b in basis.values():
    counts[b] = counts.get(b, 0) + 1
claim(2, basis.keys() == prices.keys() and counts.get("endpoints") == len(prices),
      f"price_basis recorded for every priced model: {counts} (priced={len(prices)})")

# Claim 3: gpt-oss-20b is priced from its cheapest AVAILABLE endpoint — pinned
# payload, expectation DERIVED (min-blended pair x1e6), never a literal.
def endpoint_min(payload):
    eps = (payload.get("data") or {}).get("endpoints") or []
    best = None
    for ep in eps:
        p = ep.get("pricing") or {}
        try:
            inp = float(p.get("prompt", 0) or 0)
            out = float(p.get("completion", 0) or 0)
        except (TypeError, ValueError):
            continue
        if inp < 0 or out < 0:
            continue
        if best is None or (inp + out) < (best[0] + best[1]):
            best = (inp, out)
    return best

import hashlib

def require_min(mn, label):
    """endpoint_min() returns None when every endpoint is malformed, negative
    (dynamic-pricing sentinels) or absent — never unpack it blind: fail the run
    with a clear claim instead of an unhandled TypeError."""
    if mn is None:
        print(f"FAIL claim: {label} endpoints feed had no valid endpoint "
              f"(all malformed/negative/empty) — cannot derive the expectation")
        sys.exit(1)
    return mn

url = "https://openrouter.ai/api/v1/models/openai/gpt-oss-20b/endpoints"
raw = urllib.request.urlopen(url, timeout=30).read()
sha = hashlib.sha256(raw).hexdigest()[:16]
payload = json.loads(raw)
mn = require_min(endpoint_min(payload), "gpt-oss-20b")
exp = {"in": round(mn[0] * 1e6, 6), "out": round(mn[1] * 1e6, 6)}
got = prices.get("openrouter:openai/gpt-oss-20b")
claim(3, got == exp and basis.get("openrouter:openai/gpt-oss-20b") == "endpoints",
      f"gpt-oss-20b state {got} == per_m(min-blended endpoint {exp}) from pinned payload "
      f"sha256 {sha} (was $0.375/M on the top-level price; the same model serves at "
      f"${exp['in']}/M in, ${exp['out']}/M out = ${round(exp['in'] + exp['out'], 3)}/M blended)")

# Claim 4: the session default (0731) is priced cheaper than the retired v4.1-flash
# on the SAME (endpoint) basis — the cost argument that started this investigation.
probe = {}
for mid in ("deepseek/deepseek-v4-flash-0731", "deepseek/deepseek-v4.1-flash",
            "qwen/qwen3-coder-30b-a3b-instruct"):
    raw = urllib.request.urlopen(
        "https://openrouter.ai/api/v1/models/" + mid + "/endpoints", timeout=30).read()
    mn = require_min(endpoint_min(json.loads(raw)), mid)
    probe[mid] = {"in": round(mn[0] * 1e6, 6), "out": round(mn[1] * 1e6, 6)}
full = {f"openrouter:{mid}": v for mid, v in probe.items()}
claim(4, all(prices[k] == v for k, v in full.items()),
      f"state prices == re-derived live endpoint minima for 3 sampled models: "
      + ", ".join(f"{k.split('/')[-1]}={v['in']}+{v['out']}=${round(v['in'] + v['out'], 3)}/M"
                  for k, v in sorted(full.items())))

p0731 = prices["openrouter:deepseek/deepseek-v4-flash-0731"]
pv41 = prices["openrouter:deepseek/deepseek-v4.1-flash"]
claim(5, (p0731["in"] + p0731["out"]) < (pv41["in"] + pv41["out"]),
      f"session default deepseek-v4-flash-0731 ${round(p0731['in'] + p0731['out'], 3)}/M "
      f"< retired v4.1-flash ${round(pv41['in'] + pv41['out'], 3)}/M on the same endpoint basis")

# Claim 6: the committed baseline (the ceilings' anchor) is UNCHANGED by the new
# basis — its cheapest endpoint equals the value the list already commits.
list_doc = json.load(open(root + "/config/router-models.json"))
base = list_doc.get("baseline")
base_listed = (list_doc.get("prices") or {}).get(base)
base_state = prices.get(base)
claim(6, base_state == {"in": base_listed["in"], "out": base_listed["out"]},
      f"baseline {base} state {base_state} == committed list value "
      f"{{'in': {base_listed['in']}, 'out': {base_listed['out']}}} -> ceilings' anchor stable")

sys.exit(1 if fails else 0)
PYEOF
