#!/usr/bin/env bash
# Evidence probe — orch-model-market-scan price-UNIT fix (cycle #15293, 2026-11-30).
#
# DEFECT: per_m() (catalog $/token -> list $/M) was applied only to price_changed
# and the hard-cap test, so the invariant violations, the state file's `prices`
# block and the unvetted-candidate figures still carried the catalog's raw $/TOKEN
# numbers while being printed with a "/M" label. The daily cron read
# "head ... ($0.000/M) not below baseline $0.000/M" as "the live price lookup
# failed" and refused to apply anything — while the state file, which the cron's
# apply step copies INTO config/router-models.json ($/M), would have written
# 7e-08 for a $0.07/M model.
#
# WHAT THIS PROVES: the SAME live catalog, run through the pinned PRE-FIX copy and
# through the working tree, disagrees in exactly the way the fix claims, and every
# post-fix figure is the pre-fix figure x1e6 (derived from the two runs, never a
# hardcoded price, so a real catalog move cannot rot the claim). Both runs write to
# a THROWAWAY state file and read the same list copy, so nothing live is mutated.
#
# Exits with the NUMBER OF FAILED CLAIMS (never a trailing echo), so rc=0 is a
# meaningful result rather than "the last command succeeded".
set -uo pipefail

REPO="${REPO:-$HOME/steadfaste-fleet}"
PY="${FLEET_VENV_PYTHON:-$HOME/.steadfaste-fleet/venv/bin/python}"
[ -x "$PY" ] || PY=python3
# LITERAL pre-fix sha, deliberately not origin/main or HEAD: either ref becomes the
# FIXED revision as soon as this lands, and the probe would then compare the change
# with itself and print success. Re-pin via BASE=<sha> when the base moves.
BASE="${BASE:-192206bb}"
SCAN="ops/scripts/manage/orch-model-market-scan.py"
WORK="$(mktemp -d)"
fails=0

claim() {  # claim <0|1> <description>
  if [ "$1" -eq 0 ]; then echo "  PASS  $2"; else echo "  FAIL  $2"; fails=$((fails + 1)); fi
}

echo "repo        : $REPO"
echo "interpreter : $PY"
echo "base sha    : $BASE   (literal pin)"
echo "work dir    : $WORK"
cd "$REPO" || exit 99

# The pre-fix copy keeps its real .py basename (a suffix-less mktemp path cannot be
# loaded as a module) and sits 3 levels deep so the scan's REPO_ROOT resolves to
# $WORK — where we place a COPY of the committed list, so both runs price the same
# list and neither run touches the live tree.
mkdir -p "$WORK/a/b/c" "$WORK/config"
git show "$BASE:$SCAN" > "$WORK/a/b/c/pre-scan.py" || exit 99
cp config/router-models.json "$WORK/config/router-models.json" || exit 99

# The materialised baseline must really BE the pre-fix copy: identifiers the fix
# introduced have to be ABSENT from it, or a baseline that silently resolves to the
# fixed file would pass this probe vacuously.
if grep -q 'price_unit' "$WORK/a/b/c/pre-scan.py"; then claim 1 "baseline is the pre-fix copy (post-fix marker 'price_unit' absent)"; else claim 0 "baseline is the pre-fix copy (post-fix marker 'price_unit' absent)"; fi
if grep -q 'this converts ONCE' "$WORK/a/b/c/pre-scan.py"; then claim 1 "baseline carries no fix docstring"; else claim 0 "baseline carries no fix docstring"; fi

PRE_STATE="$WORK/pre-state.json"
POST_STATE="$WORK/post-state.json"
MODEL_MARKET_STATE="$PRE_STATE" "$PY" "$WORK/a/b/c/pre-scan.py" --json > "$WORK/pre-out.json" 2>&1
pre_rc=$?
MODEL_MARKET_STATE="$POST_STATE" "$PY" "$SCAN" --json > "$WORK/post-out.json" 2>&1
post_rc=$?

echo
echo "pre-fix  rc=$pre_rc   $(tr -d '\n' < "$WORK/pre-out.json" | head -c 180)"
echo "post-fix rc=$post_rc  $(tr -d '\n' < "$WORK/post-out.json" | head -c 180)"
echo

# Both runs must fail closed (3): a violation is present on each side. The fix
# changes the REPORTING, not the verdict — if either rc moves, the probe is
# measuring a different state and its other claims mean nothing.
[ "$pre_rc" -eq 3 ]; claim $? "pre-fix run fails closed (rc=3)"
[ "$post_rc" -eq 3 ]; claim $? "post-fix run fails closed (rc=3) — rc contract unchanged"

"$PY" - "$PRE_STATE" "$POST_STATE" <<'PYEOF' > "$WORK/facts.json"
import json, sys
pre = json.load(open(sys.argv[1]))
post = json.load(open(sys.argv[2]))
HEAD = "openrouter:openai/gpt-oss-20b"
BASE = "openrouter:qwen/qwen3-coder-30b-a3b-instruct"
pi, po = pre["prices"].get(HEAD, {}), post["prices"].get(HEAD, {})
print(json.dumps({
    "pre_unit": pre.get("price_unit", "ABSENT"),
    "post_unit": post.get("price_unit", "ABSENT"),
    "pre_head": pi,
    "post_head": po,
    "factor_ok": (po.get("in") == round((pi.get("in") or 0) * 1e6, 6)
                  and po.get("out") == round((pi.get("out") or 0) * 1e6, 6)),
    "pre_violations": pre["violations"],
    "post_violations": post["violations"],
    "post_head_per_m": round((po.get("in") or 0) + (po.get("out") or 0), 3),
    "post_base_per_m": round((post["prices"].get(BASE, {}).get("in") or 0)
                             + (post["prices"].get(BASE, {}).get("out") or 0), 3),
    # The scan formats these with :.3f, so the probe must compare against the SAME
    # 3-decimal rendering (0.350, not 0.35) or it reports its own formatting as a
    # failed claim about the code.
    "post_head_per_m_str": f"{(po.get('in') or 0) + (po.get('out') or 0):.3f}",
    "post_base_per_m_str": f"{(post['prices'].get(BASE, {}).get('in') or 0) + (post['prices'].get(BASE, {}).get('out') or 0):.3f}",
    "post_first_candidate": next(iter(post["unvetted_cheaper_candidates"].values()), [{}])[0],
    # Derived on BOTH sides: the candidate gap is compared against the run's own head
    # price below, so no live-catalog literal is baked into this probe (a catalog move
    # must not be able to fail the claim).
    "post_first_candidate_vs_head_str": f"{next(iter(post['unvetted_cheaper_candidates'].values()), [{}])[0].get('vs_head_usd', -1):.3f}",
}))
PYEOF

echo "--- facts ---"
cat "$WORK/facts.json"
echo
pre_viol="$(grep -o '"pre_violations": \[[^]]*\]' "$WORK/facts.json")"
post_viol="$(grep -o '"post_violations": \[[^]]*\]' "$WORK/facts.json")"
POST_HEAD_PER_M="$(sed -n 's/.*"post_head_per_m_str": "\([0-9.]*\)".*/\1/p' "$WORK/facts.json")"
POST_BASE_PER_M="$(sed -n 's/.*"post_base_per_m_str": "\([0-9.]*\)".*/\1/p' "$WORK/facts.json")"

# ── The defect, on the pinned pre-fix side ──────────────────────────────────
echo "$pre_viol" | grep -q '\$0\.000/M'
claim $? "pre-fix violation text IS the defect: raw \$/token printed as '\$0.000/M'"

# ── The fix, on the working-tree side ───────────────────────────────────────
echo "$post_viol" | grep -q '\$0\.000/M'
[ $? -ne 0 ]; claim $? "post-fix violation text contains NO '\$0.000/M'"
echo "$post_viol" | grep -q "(\$${POST_HEAD_PER_M}/M) not below baseline \$${POST_BASE_PER_M}/M"
claim $? "post-fix violation quotes the run's OWN \$/M values (\$${POST_HEAD_PER_M}/M vs baseline \$${POST_BASE_PER_M}/M)"
grep -q '"post_unit": "usd_per_million"' "$WORK/facts.json"
claim $? "post-fix state declares price_unit=usd_per_million"
grep -q '"factor_ok": true' "$WORK/facts.json"
claim $? "post-fix state prices are exactly the pre-fix \$/token values x1e6 (same run, same list)"
CAND_GAP="$(sed -n 's/.*"post_first_candidate_vs_head_str": "\([0-9.]*\)".*/\1/p' "$WORK/facts.json")"
[ "$CAND_GAP" = "$POST_HEAD_PER_M" ]
claim $? "post-fix candidate gap (\$${CAND_GAP}/M) equals the run's OWN head price \$${POST_HEAD_PER_M}/M — derived both sides, no live-catalog literal (a raw leak reads 0.000)"

# ── The suite that pins the contract ────────────────────────────────────────
"$PY" -m pytest tests/test_model_market_scan.py -q > "$WORK/pytest.log" 2>&1
rc=$?
[ "$rc" -eq 0 ]; claim $? "scanner suite green: $(tail -1 "$WORK/pytest.log")"

echo
echo "failed claims: $fails"
exit "$fails"
