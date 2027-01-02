#!/usr/bin/env bash
# fleet-test: run the tests a change needs (operator 2026-12-24: smaller runs by default; a full run only when it
# is needed). One command for every repo on the host; deployed to ~/.steadfaste-fleet/scripts/fleet-test.sh.
#
#   fleet-test.sh                 select (lib/test-select.py), print the selection and reasons, run those test files
#   fleet-test.sh --dry-run       print the selection and stop
#   fleet-test.sh --review        run a small applicable selection for the code-review gate
#   fleet-test.sh --full          full suite in a temporary clean worktree of HEAD (uncommitted changes are NOT in it)
#                                 A full run (asked for or required) also takes in all work already merged into the
#                                 repo's main branch, here or on origin, on a new land/<time> branch: land that one.
#                                 Branches that are not merged are left alone.
#   fleet-test.sh --alone         a full run tests HEAD only, without the merged work
#   fleet-test.sh --full --in-place   full suite in this working tree
#   fleet-test.sh --combine REF [REF...]   merge HEAD and every REF on a new land/<time> branch and run the full suite
#                                 once on the result; waiting full runs of those commits step aside by themselves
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
# A full run in a clean worktree goes through lib/full-run-queue.py: it names other full runs of this repo that wait
# for a slot, and it steps aside for a combined commit that contains it (rules and limits in that file).
#
# Exit: pytest's own code; 0 when nothing needs to run; 2 usage; 3 full run required but the tree is dirty;
# 7 --combine hit a conflict (nothing kept); 8 NOT tested alone: stepped aside, land the combined commit it names.
# Interpreter: $FLEET_TEST_PYTHON, else the repo's .venv, else the fleet venv, else python3.
set -uo pipefail

# Launchers and coding agents can inherit only the system PATH. Keep the caller's
# tool choices first and add installed Fleet and package-manager bins as fallbacks.
for tool_dir in "${HOME}/.steadfaste-fleet/venv/bin" "${HOME}/.hermes/bin" "${HOME}/.local/bin" \
                /opt/homebrew/opt/libpq/bin /opt/homebrew/bin /usr/local/bin; do
  if [[ -d "$tool_dir" && ":${PATH:-}:" != *":$tool_dir:"* ]]; then
    PATH="${PATH:+$PATH:}$tool_dir"
  fi
done
export PATH

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE="${STEADFASTE_STATE_DIR:-${HOME}/.steadfaste-fleet/state}"
full=0; in_place=0; dry=0; alone=0; review=0; base=""; pytest_args=(); combine=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --full) full=1 ;;
    --in-place) in_place=1 ;;
    --dry-run) dry=1 ;;
    --review) review=1 ;;
    --alone) alone=1 ;;
    --combine)
      while [[ $# -ge 2 && "$2" != -* ]]; do combine+=("$2"); shift; done
      [[ ${#combine[@]} -gt 0 ]] || { echo "fleet-test: --combine needs at least one commit or branch" >&2; exit 2; }
      full=1 ;;
    --base) [[ $# -ge 2 ]] || { echo "fleet-test: --base needs a ref" >&2; exit 2; }; base="$2"; shift ;;
    -h|--help) sed -n '2,29p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    --) shift; pytest_args=("$@"); break ;;
    *) echo "fleet-test: unknown option $1 (pytest arguments go after --)" >&2; exit 2 ;;
  esac
  shift
done
if [[ "$review" == 1 && ${#combine[@]} -gt 0 ]]; then
  echo "fleet-test: --review does not go with --combine" >&2
  exit 2
fi
if [[ ${#combine[@]} -gt 0 && ( "$in_place" == 1 || "$dry" == 1 ) ]]; then
  echo "fleet-test: --combine does not go with --in-place or --dry-run" >&2; exit 2
fi
if [[ "$in_place" == 1 && "$full" == 0 ]]; then echo "fleet-test: --in-place goes with --full" >&2; exit 2; fi
if [[ "$review" == 1 && ( "$full" == 1 || "$alone" == 1 ) ]]; then
  echo "fleet-test: --review selects focused checks before the separate full gate" >&2
  exit 2
fi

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

# ── combine: from here on REPO is a worktree of the combined commit ───────────────────────────────────────────────────
MAIN_REPO="$REPO"; tmp=""; land=""; branch=""; auto_branch=""; left_out=""
drop() { git -C "$MAIN_REPO" worktree remove --force "$1" >/dev/null 2>&1; rm -rf "$1"; }
cleanup() { [[ -n "$tmp" ]] && drop "$tmp"; [[ -n "$land" ]] && drop "$land"; [[ -n "$tmp$land" ]] && git -C "$MAIN_REPO" worktree prune >/dev/null 2>&1
  # A gathered branch is worth keeping only when it passed; the next run makes it again. The work itself is on its own branches.
  [[ -n "$auto_branch" ]] && git -C "$MAIN_REPO" branch -D "$auto_branch" >/dev/null 2>&1
  return 0; }
QUEUE="${HERE}/lib/full-run-queue.py"
if [[ ${#combine[@]} -gt 0 ]]; then
  [[ -f "$QUEUE" ]] || { echo "fleet-test: lib/full-run-queue.py not found (run fleet-update.sh)" >&2; exit 2; }
  land="$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-land.XXXXXX")"; rmdir "$land"
  trap cleanup EXIT; trap 'exit 130' INT TERM
  branch="$(python3 "$QUEUE" combine --repo "$REPO" --worktree "$land" "${combine[@]}")" || exit $?
  REPO="$land"
  echo "fleet-test: combined $(git -C "$REPO" rev-parse HEAD) on branch ${branch}; review, push and deploy that one"
fi

choose() {  # sets selection and sel_rc for REPO
  local sel_file; local sel_args=(--repo "$REPO"); [[ -n "$base" ]] && sel_args+=(--base "$base")
  [[ "$dry" == 0 ]] && sel_args+=(--summary)
  sel_file="$(mktemp "${TMPDIR:-/tmp}/fleet-test-selection.XXXXXX")"
  python3 "$SELECT" "${sel_args[@]}" --json-file "$sel_file"; sel_rc=$?
  selection="$(cat "$sel_file" 2>/dev/null)"; rm -f "$sel_file"
  if [[ $sel_rc -ne 0 && $sel_rc -ne 3 ]] || [[ -z "$selection" ]]; then echo "fleet-test: the selector failed (exit $sel_rc)" >&2; exit 2; fi
}
choose
field() { python3 -c 'import json,sys; d=json.load(sys.stdin); v=d[sys.argv[1]]; print("\n".join(v) if isinstance(v,list) else v)' "$1" <<<"$selection"; }

if [[ "$dry" == 0 && ( "$review" == 1 || "$full" == 1 || "$sel_rc" == 3 ) && -f "$HERE/loop-gov.py" ]] &&
   git -C "$REPO" remote get-url origin >/dev/null 2>&1; then
  # Use Fleet's interpreter, since a project's test runner may be an executable wrapper.
  bash "$HERE/lib/python-with-module.sh" mcp "$HERE/loop-gov.py" review-preflight --repo "$REPO" || :
fi

if [[ "$review" == 1 ]]; then
  if ! review_files="$(python3 -c '
import json, sys
selection = json.load(sys.stdin)
files = selection["review_test_files"]
selected = selection["test_files"]
suite = selection["suite_files"]
verdict_status = {"targeted": 0, "full-required": 3}
if verdict_status.get(selection["verdict"]) != int(sys.argv[1]) or type(suite) is not int or suite < 0:
    sys.exit("invalid selector verdict")
for paths in (files, selected):
    if not isinstance(paths, list) or any(
        not isinstance(path, str) or not path or path.startswith("-") or "\n" in path or "\r" in path
        for path in paths
    ):
        sys.exit("invalid selected file list")
if selected and not files:
    sys.exit("applicable tests were omitted from the focused selection")
print("\n".join(files))
' "$sel_rc" <<<"$selection")"; then
    echo "fleet-test: the selector returned an invalid focused selection" >&2
    exit 2
  fi
  [[ "$dry" == 0 ]] || exit 0
  files=(); while IFS= read -r f; do [[ -n "$f" ]] && files+=("$f"); done <<<"$review_files"
  cd "$REPO" || exit 2
  if [[ ${#files[@]} -gt 0 ]]; then
    printf 'fleet-test: focused review check: %s\n' "${files[@]}"
    FLEET_TEST_KIND=targeted exec "$PY" -m pytest "${files[@]}" ${pytest_args[@]+"${pytest_args[@]}"}
  fi
  if [[ -f ops/scripts/test-command.sh ]]; then
    if [[ ! -x ops/scripts/test-command.sh ]]; then
      echo "fleet-test: configured ops/scripts/test-command.sh is not executable" >&2
      exit 2
    fi
    exec "$PY" "$HERE/lib/test-receipt-check.py" run --repo "$REPO" -- ops/scripts/test-command.sh
  fi
  if [[ $sel_rc -eq 3 && "$(field suite_files)" -gt 0 ]]; then
    echo "fleet-test: no focused tests are mapped for this range. Run fleet-test.sh for the required full tests." >&2
    exit 3
  fi
  echo "fleet-test: no configured tests selected for code review"
  exit 0
fi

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
# By default the full run takes in all work already merged into the main branch (rules: lib/full-run-queue.py, gather).
if [[ "$in_place" == 0 && "$alone" == 0 && ${#combine[@]} -eq 0 && ${#pytest_args[@]} -eq 0 && -f "$QUEUE" ]]; then
  land="$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-land.XXXXXX")"; rmdir "$land"
  trap cleanup EXIT; trap 'exit 130' INT TERM
  lands_before="$(git -C "$REPO" for-each-ref --format='%(refname:short)' refs/heads/land)"
  note="$(mktemp "${TMPDIR:-/tmp}/fleet-test-note.XXXXXX")"
  auto_branch="$(python3 "$QUEUE" gather --repo "$REPO" --worktree "$land" 2>"$note")" || auto_branch=""
  cat "$note" >&2; left_out="$(grep 'left out' "$note")"; rm -f "$note"
  if [[ -n "$auto_branch" && -d "$land" ]]; then
    REPO="$land"; branch="$auto_branch"
    echo "fleet-test: this run also tests the work already merged into main: $(git -C "$REPO" rev-parse HEAD) on branch ${branch}."
    echo "fleet-test: if it passes, review, push and deploy that branch, not your own (--alone tests only yours)."
    grep -qxF -- "$branch" <<<"$lands_before" && auto_branch=""   # made by an earlier run: not ours to remove
    choose
  else
    auto_branch=""
  fi
fi
run_dir="$REPO"; runner=()
if [[ "$in_place" == 0 ]]; then
  [[ "$dirty" == 1 ]] && echo "fleet-test: NOTE the working tree has uncommitted changes; this full run tests HEAD only, without them." >&2
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-full.XXXXXX")"; rmdir "$tmp"
  trap cleanup EXIT; trap 'exit 130' INT TERM
  git -C "$REPO" worktree add --detach "$tmp" HEAD >/dev/null || { echo "fleet-test: could not create a clean worktree" >&2; exit 2; }
  run_dir="$tmp"
  # the durations history is git-ignored: read and extend the main checkout's, so the ETA and the lane choice work
  common="$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"
  export STEADFASTE_PROGRESS_HISTORY="${STEADFASTE_PROGRESS_HISTORY:-$(dirname "$common")/.pytest_durations.json}"
  if [[ -f "$QUEUE" ]]; then
    runner=(python3 "$QUEUE" run --repo "$MAIN_REPO" --dir "$tmp" --branch "${branch:-$(git -C "$REPO" branch --show-current)}")
    [[ ${#pytest_args[@]} -gt 0 ]] && runner+=(--narrowed)
    runner+=(--)
  fi
  echo "fleet-test: full run of $(git -C "$REPO" rev-parse --short HEAD) in a clean worktree: $tmp"
fi
cd "$run_dir" || exit 2
rm -f .pytest_cache/v/cache/lastfailed
# Only suites that load Fleet's controller can account for parallel workers and
# produce a full receipt. Keep targeted runs and explicit selections as supplied.
if [[ ${#pytest_args[@]} -eq 0 && -f tests/plugins/fleet_pytest_progress.py && -f pytest.ini ]] &&
   grep -Eq '(^|[[:space:]])-p[[:space:]]+fleet_pytest_progress([[:space:]]|$)' pytest.ini; then
  workers=$("$PY" -c 'import runpy, sys, xdist; print(runpy.run_path(sys.argv[1])["parallel_test_workers"]())' \
    "$HERE/lib/heavy-slot.py" 2>/dev/null) || workers=1
  if [[ "$workers" -gt 1 ]]; then
    pytest_args=(-n "$workers" --dist loadfile)
    if [[ -f ops/scripts/fleet-land.py ]]; then
      # Large batches left two workers running all the slow landing cases.
      pytest_args=(-n "$workers" --dist load --maxschedchunk=4)
    fi
  fi
fi
FLEET_TEST_KIND=full FLEET_TEST_SOURCE_REPO="$REPO" ${runner[@]+"${runner[@]}"} "$PY" -m pytest ${pytest_args[@]+"${pytest_args[@]}"}
rc=$?
if [[ "$REPO" == "$land" && ${#combine[@]} -eq 0 ]]; then
  if [[ $rc -eq 0 ]]; then
    auto_branch=""
    # The run that made a shared land branch removes it when it fails; this pass is still a pass, so put it back.
    git -C "$MAIN_REPO" rev-parse --verify --quiet "refs/heads/${branch}" >/dev/null || git -C "$MAIN_REPO" branch "$branch" "$(git -C "$REPO" rev-parse HEAD)"
    echo "fleet-test: PASSED with the merged work: land branch ${branch}"
  elif [[ $rc -ne 8 ]]; then
    echo "fleet-test: the combined run did not pass; your own branch is as it was. To see whether your change is the cause: fleet-test.sh --full --alone" >&2
  fi
fi
[[ $rc -eq 0 && -n "$left_out" ]] && echo "fleet-test: NOT covered by this pass: ${left_out#fleet-test: }"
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
