#!/usr/bin/env bash
# ci-run-tests.sh: what the CI box runs for one push (operator 2026-12-28: a change is tested with the tests it
# needs; the full suite only when it is needed). Called by .github/workflows/ci-self-hosted.yml from the checkout.
#
#   ci-run-tests.sh --mode auto --base <ref>    ask lib/test-select.py which test files the change since <ref>
#                                               needs and run exactly those; run the full suite when it says so
#   ci-run-tests.sh --mode full                 the full suite
#   ... --log <file>                            where pytest's output is copied (default pytest.log)
#
# auto: <ref> is the commit the push started from. When it is empty, all zeros (a new branch) or not a commit in
# this checkout, origin/main is used. When HEAD is that commit there is no change to select from: full suite.
#
# The first line printed and `kind=` in $GITHUB_OUTPUT say which it was:
#   ci-run-tests: kind=targeted files=<n> base=<sha>
#   ci-run-tests: kind=full reason=<why>
#   ci-run-tests: kind=nothing base=<sha>       no test covers the changed paths: NOTHING TO RUN, exit 0
#
# Workers: the full suite, and a targeted run of 20 files or more, runs on $CI_RUN_TESTS_WORKERS processes
# (default 3, never more than the CPUs; 0 or 1 = one process). One file stays on one worker (--dist loadfile), so
# tests that share a module or a fixture keep their order. Without pytest-xdist it runs on one process and says so.
#
# Exit: pytest's own status; 0 for kind=nothing; 2 when the selector failed or its answer could not be read (a
# selector that could not answer is never read as "nothing to run") or on a bad option.
# Interpreter: $CI_RUN_TESTS_PYTHON, else .venv/bin/python, else python3. Works with bash 3.2.
set -uo pipefail

mode=""; base=""; log="pytest.log"
while [ $# -gt 0 ]; do
  case "$1" in
    --mode) [ $# -ge 2 ] || { echo "ci-run-tests: --mode needs auto or full" >&2; exit 2; }; mode="$2"; shift ;;
    --base) [ $# -ge 2 ] || { echo "ci-run-tests: --base needs a ref" >&2; exit 2; }; base="$2"; shift ;;
    --log) [ $# -ge 2 ] || { echo "ci-run-tests: --log needs a file" >&2; exit 2; }; log="$2"; shift ;;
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
  announce full "reason=$1"
  run_pytest all tests/ core/governance/tests/
  exit $?
}

[ "$mode" = full ] && run_full "asked-for"

head_sha="$(git rev-parse HEAD)" || exit 2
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
  exit 0
fi
announce targeted "files=${#files[@]} base=$base_sha"
run_pytest "${#files[@]}" "${files[@]}"
exit $?
