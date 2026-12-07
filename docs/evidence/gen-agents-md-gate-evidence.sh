#!/usr/bin/env bash
# Regenerates the machine-checked sections of
# docs/evidence/agents-md-gate-noverify-2026-12-07.txt (cycle 11598).
#
# Usage: bash docs/evidence/gen-agents-md-gate-evidence.sh [OUT] [PRIVATE_DETAIL]
#   OUT             public evidence (default: stdout). Fleet-owned repos are named; every other
#                   repo appears only in aggregate counts (ADV-11598-60: this repo is shareable,
#                   the operator's private/client repo inventory is not).
#   PRIVATE_DETAIL  optional path for the full per-repo table; keep it OUT of the repo.
# Deletes nothing: scratch repos go to a fresh mktemp -d directory that is left in place.
set -u
REPO=$(cd "$(dirname "$0")/../.." && pwd)
OUT=${1:-/dev/stdout}
PRIV=${2:-/dev/null}
RUN=$(mktemp -d "${TMPDIR:-/tmp}/agents-md-evidence.XXXXXX")
GATE="$RUN/gate-live.sh"
cd "$REPO" || exit 1
# The live AGENTS.md gate block from pre-commit-score, run as-is; prints PASS if it does not exit.
sed -n '/^# ── Governance: AGENTS.md section check/,/^# ── Markdown fence/p' ops/scripts/pre-commit-score | sed '$d' > "$GATE"
echo 'echo PASS' >> "$GATE"
rules() { grep -cE '^[0-9]+\. \*\*' "$1"; }
{
echo "== 1. Template rule count (lines matching ^[0-9]+\\. \\*\\*) per historical commit of docs/templates/AGENTS.seed.md"
for c in $(git log --format=%h -12 origin/main -- docs/templates/AGENTS.seed.md); do
  echo "$c rules=$(git show "$c":docs/templates/AGENTS.seed.md | grep -cE '^[0-9]+\. \*\*') $(git log -1 --format='%ad %s' --date=short "$c" | cut -c1-90)"
done
echo "working tree (this change): rules=$(rules docs/templates/AGENTS.seed.md)"
echo
echo "== 2. Gate introduced: $(git log -1 --format='%h %ad %s' --date=short -S'too few numbered rules' origin/main -- ops/scripts/pre-commit-score)"
echo
echo "== 3. Seeding a fresh repo: pre-change template (origin/main) vs this change; live gate block"
for ref in origin-main worktree; do
  mkdir -p "$RUN/$ref"; git init -q "$RUN/$ref/r"
  if [ "$ref" = worktree ]; then cp docs/templates/AGENTS.seed.md "$RUN/$ref/t.md"
  else git show origin/main:docs/templates/AGENTS.seed.md > "$RUN/$ref/t.md"; fi
  bash ops/scripts/install/seed-project.sh --project="$RUN/$ref/r" --components=AGENTS.md --template="$RUN/$ref/t.md" >/dev/null 2>&1
  printf '%-12s seeded rules=%s gate=%s\n' "$ref" "$(rules "$RUN/$ref/r/AGENTS.md")" \
    "$(cd "$RUN/$ref/r" && bash "$GATE" 2>&1 | grep -E 'PASS|too few' | head -1 | sed 's/^ *//' | cut -c1-70)"
done
echo
echo "== 4. Repo-root AGENTS.md files under \$HOME (excl. node_modules, Library, .venv), current state"
echo "   gate = live block; stale = doctor criterion (mtime >1d older than HEAD);"
echo "   endorse = lines endorsing a bypass ('only in emergencies' / 'Bypass: SKIP_SCORE' / '3 tolerated')"
} > "$OUT"
total=0; pass=0; stale=0; endorse=0; fleet_rows=""; priv_rows=""
while read -r f; do
  d=$(dirname "$f"); top=$(git -C "$d" rev-parse --show-toplevel 2>/dev/null) || continue
  [ "$top" = "$(cd "$d" && pwd)" ] || continue
  ct=$(git -C "$d" log -1 --format=%ct HEAD 2>/dev/null); mt=$(stat -f %m "$f" 2>/dev/null || stat -c %Y "$f"); st=no
  [ -n "$ct" ] && [ $(( (mt - ct) / 86400 )) -lt -1 ] && st=STALE
  g=$(cd "$d" && bash "$GATE" 2>&1 | grep -q PASS && echo PASS || echo FAIL)
  e=$(grep -c -E 'only in emergencies|Bypass: `SKIP_SCORE|3 tolerated' "$f")
  row="${d#"$HOME"/} | $(rules "$f") | $g | $st | $e"
  total=$((total+1)); [ "$g" = PASS ] && pass=$((pass+1)); [ "$st" = STALE ] && stale=$((stale+1))
  [ "$e" -gt 0 ] && endorse=$((endorse+1))
  priv_rows="$priv_rows$row"$'\n'
  case "${d#"$HOME"/}" in steadfaste-fleet*) fleet_rows="$fleet_rows$row"$'\n' ;; esac
done < <(find "$HOME" -maxdepth 6 -name AGENTS.md -not -path '*/node_modules/*' -not -path "$HOME/Library/*" -not -path '*/.venv/*' 2>/dev/null | sort)
{
echo "   all repos: total=$total gate_pass=$pass gate_fail=$((total-pass)) stale=$stale endorsing=$endorse"
echo "   fleet-owned repos (others in aggregate only):"
echo "   repo | rules | gate | stale | endorse"
printf '%s' "$fleet_rows" | sed 's/^/   /'
} >> "$OUT"
printf 'repo | rules | gate | stale | endorse\n%s' "$priv_rows" > "$PRIV"
