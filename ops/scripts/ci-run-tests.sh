#!/usr/bin/env bash
# ci-run-tests.sh: what the CI box runs for one push (operator 2026-12-28: a change is tested with the tests it
# needs; the full suite only when it is needed). Called by .github/workflows/ci-self-hosted.yml from the checkout.
#
#   ci-run-tests.sh --mode auto --base <ref>    ask lib/test-select.py which test files the change since <ref>
#                                               needs and run exactly those; run the full suite when it says so
#   ci-run-tests.sh --mode full                 the full suite
#   ... --log <file>                            where pytest's output is copied (default pytest.log)
#   ... --defer-full                            when the full suite is needed, run nothing: say so, write `full=yes`
#                                               to $GITHUB_OUTPUT and exit 0; the workflow's job `full` runs it
#   ... --main-record <file>                    for main only: <file> holds "<sha> <0|1>", the last commit whose tests
#                                               gave an answer, and <file>.full the last one the full suite answered
#
# --main-record: pushes that wait collapse to the newest one, so a push may never get a run of its own. The base is
# therefore the recorded commit, not --base; without a usable record the full suite is needed, and also when the
# recorded commit FAILED: the next change's own tests need not include the one that failed. A run that was
# stopped or crashed (any pytest status but 0 and 1) and a deferred full suite record nothing, so that change stays
# in the next run's range. The first attempt of a push run at a commit already recorded runs nothing and exits with
# the RECORDED status; auto reads <file>, full reads only <file>.full. A re-run or a manual run tests again (auto:
# the full suite). auto also writes `full=yes` until <file>.full names HEAD.
#
# auto: <ref> is the commit the push started from. When it is empty, all zeros (a new branch) or not a commit in
# this checkout, origin/main is used. When HEAD is that commit there is no change to select from: full suite.
#
# The first line printed and `kind=` in $GITHUB_OUTPUT say which it was:
#   ci-run-tests: kind=targeted files=<n> base=<sha>
#   ci-run-tests: kind=full reason=<why>
#   ci-run-tests: kind=nothing base=<sha>       no test covers the changed paths: NOTHING TO RUN, exit 0
#   ci-run-tests: kind=nothing reason=already-tested ...       see --main-record
#
# Workers: the full suite, and a targeted run of 20 files or more, runs on $CI_RUN_TESTS_WORKERS processes
# (default 3, never more than the CPUs; 0 or 1 = one process). One file stays on one worker (--dist loadfile), so
# tests that share a module or a fixture keep their order. Without pytest-xdist it runs on one process and says so.
#
# Exit: pytest's own status; 0 for kind=nothing; 2 when the selector failed or its answer could not be read (a
# selector that could not answer is never read as "nothing to run") or on a bad option.
# Interpreter: $CI_RUN_TESTS_PYTHON, else .venv/bin/python, else python3. Works with bash 3.2.
set -uo pipefail

mode=""; base=""; log="pytest.log"; defer=""; record=""
while [ $# -gt 0 ]; do
  case "$1" in
    --mode) [ $# -ge 2 ] || { echo "ci-run-tests: --mode needs auto or full" >&2; exit 2; }; mode="$2"; shift ;;
    --base) [ $# -ge 2 ] || { echo "ci-run-tests: --base needs a ref" >&2; exit 2; }; base="$2"; shift ;;
    --log) [ $# -ge 2 ] || { echo "ci-run-tests: --log needs a file" >&2; exit 2; }; log="$2"; shift ;;
    --defer-full) defer=yes ;;
    --main-record) [ $# -ge 2 ] && [ -n "$2" ] || { echo "ci-run-tests: --main-record needs a file" >&2; exit 2; }
      record="$2"; shift ;;
    *) echo "ci-run-tests: unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done
case "$mode" in auto|full) ;; *) echo "ci-run-tests: --mode must be auto or full" >&2; exit 2 ;; esac

REPO="$(git rev-parse --show-toplevel 2>/dev/null)" || { echo "ci-run-tests: not in a git checkout" >&2; exit 2; }
cd "$REPO" || exit 2
PY="${CI_RUN_TESTS_PYTHON:-}"
if [ -z "$PY" ]; then
  if [ -x .venv/bin/python ]; then PY=".venv/bin/python"; else PY="python3"; fi
fi
SELECT="${CI_RUN_TESTS_SELECT:-ops/scripts/lib/test-select.py}"

announce() {  # $1 kind, $2 the rest of the line
  echo "ci-run-tests: kind=$1 $2"
  if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "kind=$1" >> "$GITHUB_OUTPUT"; fi
}

want_full_job() { if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "full=yes" >> "$GITHUB_OUTPUT"; fi; }

read_record() {  # $1 file; sets rec_sha and rec_rc, both empty unless the file names a commit of this repository
  local _
  rec_sha=""; rec_rc=""
  [ -r "$1" ] || return 0
  read -r rec_sha rec_rc _ < "$1"
  case "$rec_rc" in 0|1) ;; *) rec_sha="" ;; esac
  case "$rec_sha" in *[!0-9a-f]*) rec_sha="" ;; esac
  if [ -z "$rec_sha" ] || ! git cat-file -e "${rec_sha}^{commit}" 2>/dev/null; then rec_sha=""; rec_rc=""; fi
}

record_answer() {  # $1 pytest's status; the rest: files to write
  local rc="$1" f
  shift
  [ -n "$record" ] || return 0
  case "$rc" in 0|1) ;; *) return 0 ;; esac      # stopped or crashed: this commit is not tested
  for f in "$@"; do
    read_record "$f"
    if [ -n "$rec_sha" ] && [ "$rec_sha" != "$head_sha" ] && git merge-base --is-ancestor "$head_sha" "$rec_sha"; then
      continue                                   # a newer commit is recorded already
    fi
    if ! { echo "$head_sha $rc" > "$f.$$" && mv -f "$f.$$" "$f"; } 2>/dev/null; then
      echo "ci-run-tests: could not record $head_sha in $f; the next run tests more than it needs" >&2
    fi
  done
}

ask_for_full_job() {  # on main: until the full suite has answered for this commit
  [ -n "$record" ] && [ -n "$defer" ] || return 0
  read_record "$record.full"
  [ "$rec_sha" = "$head_sha" ] || want_full_job
}

worker_args() {  # $1: number of test files, or "all"; prints pytest's parallel options, or nothing
  local want="${CI_RUN_TESTS_WORKERS:-3}" cpus
  case "$want" in ''|*[!0-9]*) echo "ci-run-tests: CI_RUN_TESTS_WORKERS must be a number: $want" >&2; want=3 ;; esac
  if [ "$1" != all ] && [ "$1" -lt 20 ]; then return 0; fi   # starting workers costs more than it saves
  cpus="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 1)"
  if [ "$want" -gt "$cpus" ]; then want="$cpus"; fi
  if [ "$want" -le 1 ]; then return 0; fi
  if ! env -u PYTHONPATH -u PYTHONHOME "$PY" -c 'import xdist' >/dev/null 2>&1; then
    echo "ci-run-tests: pytest-xdist is not installed: running on one process" >&2
    return 0
  fi
  echo "-n $want --dist loadfile"
}

run_pytest() {  # $1: number of test files, or "all"; the rest: what to run
  local workers
  workers="$(worker_args "$1")"
  shift
  # A test file that cannot be imported here (it needs a fleet host's bus or agent package) is listed as an ERROR
  # and the rest still runs; without the flag pytest stops before running anything.
  # shellcheck disable=SC2086  # $workers is our own option list, or empty
  "$PY" -m pytest "$@" $workers -q -rfE --tb=short --continue-on-collection-errors 2>&1 | tee "$log"
  return "${PIPESTATUS[0]}"
}

run_full() {  # $1 reason
  local rc
  if [ -n "$defer" ]; then
    announce full "reason=$1 deferred"
    echo "ci-run-tests: the full suite is needed; the job 'full' runs it" | tee "$log"
    want_full_job
    exit 0
  fi
  announce full "reason=$1"
  run_pytest all tests/ core/governance/tests/
  rc=$?
  record_answer "$rc" "$record" "$record.full"
  exit "$rc"
}

head_sha="$(git rev-parse HEAD)" || exit 2
if [ -n "$record" ]; then
  echo "ci-run-tests: testing main at $head_sha (this run was started for ${GITHUB_SHA:-an unknown commit})"
  if [ "$mode" = full ]; then read_record "$record.full"; else read_record "$record"; fi
  if [ "$rec_sha" = "$head_sha" ] && [ "${GITHUB_EVENT_NAME:-}" = push ] && [ "${GITHUB_RUN_ATTEMPT:-}" = 1 ]; then
    announce nothing "reason=already-tested commit=$head_sha status=$rec_rc"
    echo "ci-run-tests: an earlier run tested this commit; its status was $rec_rc" | tee "$log"
    recorded="$rec_rc"
    [ "$mode" = full ] || ask_for_full_job
    exit "$recorded"
  fi
fi

[ "$mode" = full ] && run_full "asked-for"

if [ -n "$record" ]; then
  if [ -z "$rec_sha" ] || ! git merge-base --is-ancestor "$rec_sha" "$head_sha"; then
    run_full "no-tested-main-commit"
  fi
  [ "$rec_rc" = 0 ] || run_full "last-tested-commit-failed"
  base="$rec_sha"
fi
base_sha=""
case "$base" in
  ''|*[!0]*) ;;
  *) base="" ;;                     # all zeros: the push made a new branch
esac
if [ -n "$base" ]; then base_sha="$(git rev-parse --verify --quiet "${base}^{commit}" 2>/dev/null)"; fi
if [ -z "$base_sha" ]; then
  base_sha="$(git rev-parse --verify --quiet 'origin/main^{commit}' 2>/dev/null)"
fi
[ -n "$base_sha" ] || run_full "no-base-commit"
[ "$base_sha" != "$head_sha" ] || run_full "nothing-to-diff"

sel="$(mktemp "${TMPDIR:-/tmp}/ci-run-tests.XXXXXX")"
trap 'rm -f "$sel"' EXIT
"$PY" "$SELECT" --repo "$REPO" --base "$base_sha" --json-file "$sel"
sel_rc=$?
if [ "$sel_rc" -ne 0 ] && [ "$sel_rc" -ne 3 ]; then
  echo "ci-run-tests: the selector failed (exit $sel_rc); nothing was tested" >&2
  exit 2
fi
# The answer is read from the file, and must agree with the exit status.
answer="$("$PY" - "$sel" "$sel_rc" <<'PYEOF'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    verdict, files = d["verdict"], d["test_files"]
    assert verdict in ("targeted", "full-required") and isinstance(files, list)
    assert all(isinstance(f, str) and f and not f.startswith("-") for f in files)
    assert (verdict == "full-required") == (sys.argv[2] == "3")
except Exception as exc:
    sys.stderr.write("ci-run-tests: unreadable selector answer: %r\n" % (exc,))
    sys.exit(1)
print(verdict)
for f in files:
    print(f)
PYEOF
)" || { echo "ci-run-tests: the selector's answer could not be read; nothing was tested" >&2; exit 2; }

verdict="$(printf '%s\n' "$answer" | head -n 1)"
[ "$verdict" = "targeted" ] || run_full "selector-requires-it"

files=()
while IFS= read -r f; do [ -n "$f" ] && files+=("$f"); done < <(printf '%s\n' "$answer" | tail -n +2)
if [ "${#files[@]}" -eq 0 ]; then
  announce nothing "base=$base_sha"
  echo "ci-run-tests: NOTHING TO RUN: no test covers the changed paths" | tee "$log"
  record_answer 0 "$record"
  ask_for_full_job
  exit 0
fi
announce targeted "files=${#files[@]} base=$base_sha"
run_pytest "${#files[@]}" "${files[@]}"
rc=$?
record_answer "$rc" "$record"
ask_for_full_job
exit "$rc"
