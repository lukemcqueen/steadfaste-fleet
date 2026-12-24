#!/usr/bin/env bash
# fleet-test: run the tests a change needs (operator 2026-12-24: smaller runs by default; a full run only when it
# is needed). One command for every repo on the host; deployed to ~/.steadfaste-fleet/scripts/fleet-test.sh.
#
#   fleet-test.sh                 select (lib/test-select.py), print the selection and reasons, run those test files
#   fleet-test.sh --dry-run       print the selection and stop
#   fleet-test.sh --full          full suite in a temporary clean worktree of HEAD (uncommitted changes are NOT in it)
#   fleet-test.sh --full --in-place   full suite in this working tree
#   fleet-test.sh --base REF      diff from REF (default origin/main)
#   fleet-test.sh ... -- ARGS     ARGS go to pytest
#
# When the selector says a full run is required this command starts one: in a clean worktree of HEAD when the
# working tree is clean, otherwise it stops (exit 3) and says to commit first or pass --full --in-place.
# The pytest heartbeat plugin takes the host slot (quick or long lane) itself; this script adds no wait.
#
# A failed full run is compared with what the selector would have picked for the same change: a failing test file
# the selection missed is an ESCAPE, written to ~/.steadfaste-fleet/state/test-select/escapes.jsonl.
#
# Exit: pytest's own code; 0 when nothing needs to run; 3 full run required but the tree is dirty; 2 usage.
# Interpreter: $FLEET_TEST_PYTHON, else the repo's .venv, else the fleet venv, else python3.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE="${STEADFASTE_STATE_DIR:-${HOME}/.steadfaste-fleet/state}"
full=0; in_place=0; dry=0; base=""; pytest_args=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --full) full=1 ;;
    --in-place) in_place=1 ;;
    --dry-run) dry=1 ;;
    --base) [[ $# -ge 2 ]] || { echo "fleet-test: --base needs a ref" >&2; exit 2; }; base="$2"; shift ;;
    -h|--help) sed -n '2,19p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    --) shift; pytest_args=("$@"); break ;;
    *) echo "fleet-test: unknown option $1 (pytest arguments go after --)" >&2; exit 2 ;;
  esac
  shift
done
if [[ "$in_place" == 1 && "$full" == 0 ]]; then echo "fleet-test: --in-place goes with --full" >&2; exit 2; fi

REPO="$(git rev-parse --show-toplevel 2>/dev/null)" || { echo "fleet-test: not in a git checkout" >&2; exit 2; }
SELECT="${FLEET_TEST_SELECT:-}"
if [[ -z "$SELECT" ]]; then
  for c in "${HERE}/lib/test-select.py" "${HOME}/.steadfaste-fleet/scripts/lib/test-select.py"; do
    [[ -f "$c" ]] && { SELECT="$c"; break; }
  done
fi
[[ -f "$SELECT" ]] || { echo "fleet-test: lib/test-select.py not found (run fleet-update.sh)" >&2; exit 2; }

PY="${FLEET_TEST_PYTHON:-}"
if [[ -z "$PY" ]]; then
  for c in "${REPO}/.venv/bin/python" "${HOME}/.steadfaste-fleet/venv/bin/python3"; do
    if [[ -x "$c" ]] && env -u PYTHONPATH -u PYTHONHOME "$c" -c 'import pytest' >/dev/null 2>&1; then PY="$c"; break; fi
  done
  PY="${PY:-python3}"
fi

sel_args=(--repo "$REPO"); [[ -n "$base" ]] && sel_args+=(--base "$base")
sel_file="$(mktemp "${TMPDIR:-/tmp}/fleet-test-selection.XXXXXX")"
python3 "$SELECT" "${sel_args[@]}" --json-file "$sel_file"; sel_rc=$?
selection="$(cat "$sel_file" 2>/dev/null)"; rm -f "$sel_file"
if [[ $sel_rc -ne 0 && $sel_rc -ne 3 ]] || [[ -z "$selection" ]]; then echo "fleet-test: the selector failed (exit $sel_rc)" >&2; exit 2; fi
field() { python3 -c 'import json,sys; d=json.load(sys.stdin); v=d[sys.argv[1]]; print("\n".join(v) if isinstance(v,list) else v)' "$1" <<<"$selection"; }

dirty=0; [[ -n "$(git -C "$REPO" status --porcelain 2>/dev/null)" ]] && dirty=1
if [[ "$full" == 0 && $sel_rc -eq 3 ]]; then
  if [[ "$dirty" == 1 ]]; then
    echo "fleet-test: a full run is required and the working tree has uncommitted changes." >&2
    echo "  Commit, then run fleet-test again (it runs HEAD in a clean worktree); or: fleet-test.sh --full --in-place" >&2
    exit 3
  fi
  full=1
fi
[[ "$dry" == 1 ]] && exit 0

if [[ "$full" == 0 ]]; then
  files=(); while IFS= read -r f; do [[ -n "$f" ]] && files+=("$f"); done < <(field test_files)
  if [[ ${#files[@]} -eq 0 ]]; then echo "fleet-test: nothing to run"; exit 0; fi
  cd "$REPO" || exit 2
  FLEET_TEST_KIND=targeted exec "$PY" -m pytest "${files[@]}" ${pytest_args[@]+"${pytest_args[@]}"}
fi

# ── full run ──────────────────────────────────────────────────────────────────────────────────────────────────────────
run_dir="$REPO"; tmp=""
cleanup() { [[ -n "$tmp" ]] && { git -C "$REPO" worktree remove --force "$tmp" >/dev/null 2>&1; rm -rf "$tmp"; git -C "$REPO" worktree prune >/dev/null 2>&1; }; return 0; }
if [[ "$in_place" == 0 ]]; then
  [[ "$dirty" == 1 ]] && echo "fleet-test: NOTE the working tree has uncommitted changes; this full run tests HEAD only, without them." >&2
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-full.XXXXXX")"; rmdir "$tmp"
  trap cleanup EXIT; trap 'exit 130' INT TERM
  git -C "$REPO" worktree add --detach "$tmp" HEAD >/dev/null || { echo "fleet-test: could not create a clean worktree" >&2; exit 2; }
  run_dir="$tmp"
  # the durations history is git-ignored: read and extend the main checkout's, so the ETA and the lane choice work
  common="$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"
  export STEADFASTE_PROGRESS_HISTORY="${STEADFASTE_PROGRESS_HISTORY:-$(dirname "$common")/.pytest_durations.json}"
  echo "fleet-test: full run of $(git -C "$REPO" rev-parse --short HEAD) in a clean worktree: $tmp"
fi
cd "$run_dir" || exit 2
rm -f .pytest_cache/v/cache/lastfailed
FLEET_TEST_KIND=full FLEET_TEST_SOURCE_REPO="$REPO" "$PY" -m pytest ${pytest_args[@]+"${pytest_args[@]}"}
rc=$?
if [[ $rc -ne 0 && -f .pytest_cache/v/cache/lastfailed ]]; then
  SELECTION="$selection" python3 - "$REPO" "$STATE" .pytest_cache/v/cache/lastfailed <<'PYEOF' || true
import json, os, subprocess, sys, time
from pathlib import Path
repo, state, lastfailed = sys.argv[1:4]
sel = json.loads(os.environ["SELECTION"])
failed = sorted({k.split("::", 1)[0] for k in json.loads(Path(lastfailed).read_text())})
missed = [f for f in failed if f not in set(sel["test_files"])]
if sel["verdict"] == "targeted" and sel["changed"] and missed:
    head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    out = Path(state) / "test-select" / "escapes.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a") as fh:
        fh.write(json.dumps({"ts": round(time.time()), "repo": repo, "head": head, "changed": sel["changed"],
                             "selected": sel["test_files"], "missed": missed, "rules_hash": sel["rules_hash"]}) + "\n")
    print(f"fleet-test: ESCAPE recorded: the targeted selection for this change missed {len(missed)} failing "
          f"test file(s): {', '.join(missed[:5])}", file=sys.stderr)
PYEOF
fi
exit $rc
