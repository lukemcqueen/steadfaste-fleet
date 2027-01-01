#!/usr/bin/env bash
# ci-offload.sh: test the current commit on the fleet's CI box, not on this host.
#
#   ci-offload.sh              push HEAD to ci/<agent>/<name>, wait, report
#   ci-offload.sh --no-wait    push, print the run's address, return
#   ci-offload.sh --result     report on the run for this commit's branch
#
# Options: --name <name>   branch name under ci/<agent>/ (default: first 12
#                          characters of the commit id)
#          --timeout <min> how long to wait for the run to finish (default 90)
#          --keep-branch   do not delete the ci/ branch afterwards
#          --full          run the full suite (branch ci/<agent>/<name>.full)
#          --alone         do not add the merged work (next paragraph)
#          --landing       follow the immutable repository candidate branch and keep it
#
# When the full suite is needed or asked for, the commit sent also holds all work
# already merged into the main branch, here or on the remote, on a land/<time>
# branch: that branch is what a pass is for, so land that one. Branches that are
# not merged are left alone (rules: lib/full-run-queue.py, gather).
#
# What the CI box runs: the test files the commit's change from main needs
# (ops/scripts/ci-run-tests.sh asks the selector), or the full suite when the
# selector requires it or --full is given. The result says which it was.
#
# Exit status. 0 means one thing only: the run for the exact commit pushed
# completed with conclusion "success" and a passed count above zero was read
# from its log, with no failed or errored tests in it.
#   1  tests failed, or the run failed
#   2  refused before anything ran (uncommitted changes, nothing new to test,
#      no agent name, bad option, push failed)
#   3  the run was cancelled (a newer push to the same branch does this)
#   4  the CI box's job gate refused the job
#   5  timed out waiting; the run may still finish, see --result
#   6  the run says success but no passed count could be read from its log
#   7  no run started for this commit (the workflow's path filter skipped it,
#      or the workflow is not on this commit)
#   8  the run found is not for the commit pushed
#   9  --result: the run has not finished yet
#  10  the remote or gh could not answer, so nothing is known: with --result,
#      or after a push when gh could not list runs at the last look for one
#      (the ci/ branch is then kept, so --result can ask again; 7 is given
#      only when gh answered and listed no run)
#  11  the suite was stopped at its own time limit on the CI box before it
#      finished (pytest's fleet_run_timeout, exit 124 there): not a pass, and
#      no failed test is shown in the log. The tests counted at the last
#      progress line (at most a minute before the stop) are printed. If the
#      log shows a failed test, the answer is 1 and says both.
#  12  the run succeeded but ran no test: the selector found no test for the
#      commit's change from main. Not a pass. Write the test, or use --full.
# After --no-wait, 0 only means "pushed and a run exists"; ask --result.
#
# Preconditions it states and checks: a git checkout whose remote
# ($CI_OFFLOAD_REMOTE, default origin) holds the workflow
# .github/workflows/ci-self-hosted.yml; `gh` logged in for that repository;
# python3. AGENT_NAME from the environment or ~/.steadfaste-fleet/agent.env.
# It stores no token. Works with bash 3.2 (macOS) and bash 5 (Linux).
#
# Two agents at once: each pushes its own ci/<agent>/<commit> branch, so they
# do not touch each other's branch or run. Two runs of this helper for the
# SAME commit and agent share one branch and one run: the second finds the
# branch already at its commit, pushes nothing and follows that run. With
# --name, a second commit pushed under the same name cancels the first
# commit's run (exit 3 for the first). The branch is deleted only while it
# still holds the commit this call tested (the remote checks that as part of
# the delete), so the first caller never removes the second caller's branch.
#
# Trying the same commit again after its run finished and its branch was
# deleted (a flaky test, a cancelled run) starts a NEW run: runs listed before
# the push are never read as this push's result. If the branch is still there
# (it could not be deleted), its last run is reported again; delete the branch
# to run the commit again.
#
# Design: docs/design/ci-branch-offload-plan.md

set -euo pipefail

WORKFLOW="ci-self-hosted.yml"
REMOTE="${CI_OFFLOAD_REMOTE:-origin}"
BASE="${CI_OFFLOAD_BASE:-main}"
POLL="${CI_OFFLOAD_POLL_SECONDS:-30}"
START_WAIT="${CI_OFFLOAD_START_SECONDS:-180}"
START_POLL="${CI_OFFLOAD_START_POLL_SECONDS:-5}"   # whole seconds between looks for the new run; 0 would never end
case "$START_POLL" in ''|0*|*[!0-9]*) START_POLL=5 ;; esac
PY="${FLEET_PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python3

mode="wait"
name=""
name_given=0
timeout_min=90
keep_branch=0
full=0
alone=0
landing=0

say()  { printf 'ci-offload: %s\n' "$*"; }
warn() { printf 'ci-offload: %s\n' "$*" >&2; }
die()  { code="$1"; shift; warn "$*"; exit "$code"; }

usage() { sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --no-wait) mode="nowait" ;;
    --result) mode="result" ;;
    --keep-branch) keep_branch=1 ;;
    --full) full=1 ;;
    --alone) alone=1 ;;
    --landing) landing=1; alone=1; keep_branch=1 ;;
    --name) [ $# -ge 2 ] || die 2 "--name needs a value"; name="$2"; name_given=1; shift ;;
    --timeout) [ $# -ge 2 ] || die 2 "--timeout needs minutes"; timeout_min="$2"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die 2 "unknown option: $1 (see --help)" ;;
  esac
  shift
done

case "$timeout_min" in ''|*[!0-9]*) die 2 "--timeout takes whole minutes, got: $timeout_min" ;; esac

for tool in git gh "$PY"; do
  command -v "$tool" >/dev/null 2>&1 || die 2 "needs $tool on PATH"
done
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die 2 "run it inside a git checkout"

# Agent name: environment first, then the fleet's agent.env (read, not sourced).
agent="${AGENT_NAME:-}"
[ "$landing" -eq 0 ] || agent="fleet-landing"
if [ -z "$agent" ] && [ -f "${HOME}/.steadfaste-fleet/agent.env" ]; then
  agent="$(sed -n 's/^AGENT_NAME=//p' "${HOME}/.steadfaste-fleet/agent.env" | head -n 1 | tr -d "\"'")"
fi
[ -n "$agent" ] || die 2 "no agent name: set AGENT_NAME, or AGENT_NAME=<name> in ~/.steadfaste-fleet/agent.env"

# Both parts of the branch name: letters, digits, dot, dash, underscore; must
# start with a letter or digit. Nothing that could leave ci/<agent>/.
valid_part() {
  case "$1" in ''|[!A-Za-z0-9]*|*[!A-Za-z0-9._-]*|*..*) return 1 ;; esac
  return 0
}
valid_part "$agent" || die 2 "agent name '$agent' cannot be used in a branch name"
if [ "$landing" -eq 0 ] && [ "$agent" = fleet-landing ]; then
  die 2 "fleet-landing is reserved for the repository release worker"
fi

sha="$(git rev-parse HEAD)"
if [ "$landing" -eq 1 ]; then
  [ "$name_given" -eq 0 ] || die 2 "--landing reserves the branch name for this exact commit"
  name="$sha"
  name_given=1
fi
if [ "$name_given" -eq 0 ]; then name="$(printf '%s' "$sha" | cut -c1-12)"; fi
valid_part "$name" || die 2 "--name must be letters, digits, dot, dash or underscore, starting with a letter or digit"
# The workflow runs the full suite for a branch named ci/**.full. The name printed
# for --result already carries the ending, so it finds the branch with or without --full.
if [ "$full" -eq 1 ]; then
  case "$name" in *.full) ;; *) name="${name}.full" ;; esac
fi
branch="ci/${agent}/${name}"

tmp="$(mktemp -d "${TMPDIR:-/tmp}/ci-offload.XXXXXX")"
top="$(git rev-parse --show-toplevel)"
trap 'cd "$top" 2>/dev/null; if [ -d "$tmp/land" ]; then git worktree remove --force "$tmp/land" >/dev/null 2>&1; fi; rm -rf "$tmp"; git worktree prune >/dev/null 2>&1 || true' EXIT

# --- reading gh's answers -------------------------------------------------

# Print "<id> <status> <conclusion|-> <url>" for the newest listed run of commit $1
# whose id is not in the file $2 (one id per line: runs listed before this push),
# or nothing. With $3 = ids, print the id of every listed run of the commit.
# These functions run inside $(...), so "gh could not answer" is a marker file,
# not a variable: $tmp/list.failed.
: > "$tmp/before.ids"
find_run() {
  rm -f "$tmp/list.failed"
  if ! gh run list --workflow "$WORKFLOW" --branch "$branch" --limit 30 \
       --json databaseId,headSha,status,conclusion,url > "$tmp/list.json" 2> "$tmp/list.err"; then
    : > "$tmp/list.failed"
    return 0
  fi
  "$PY" - "$tmp/list.json" "$1" "${2:-}" "${3:-first}" <<'PY'
import json, os, sys
try:
    runs = json.load(open(sys.argv[1]))
except Exception:
    runs = []
skip = set(open(sys.argv[3]).read().split()) if sys.argv[3] and os.path.exists(sys.argv[3]) else set()
for r in runs if isinstance(runs, list) else []:
    if r.get("headSha") == sys.argv[2] and str(r.get("databaseId")) not in skip:
        if sys.argv[4] == "ids":
            print(r.get("databaseId"))
            continue
        print(r.get("databaseId"), r.get("status") or "-", r.get("conclusion") or "-", r.get("url") or "-")
        break
PY
}

# Print the commit the remote branch holds now, or nothing if it is gone.
# $tmp/remote.failed exists afterwards if the remote did not answer.
remote_branch_sha() {
  rm -f "$tmp/remote.failed"
  if ! git ls-remote "$REMOTE" "refs/heads/${branch}" > "$tmp/lsremote.out" 2> "$tmp/lsremote.err"; then
    : > "$tmp/remote.failed"
    return 0
  fi
  cut -f1 "$tmp/lsremote.out" | head -n 1
}

# Print "<status> <conclusion|-> <headSha|->" for run $1, or nothing if gh could not say.
view_run() {
  gh run view "$1" --json status,conclusion,headSha,url > "$tmp/view.json" 2> "$tmp/view.err" || return 0
  "$PY" - "$tmp/view.json" <<'PY'
import json, sys
try:
    r = json.load(open(sys.argv[1]))
except Exception:
    r = {}
if isinstance(r, dict) and r.get("status"):
    print(r.get("status"), r.get("conclusion") or "-", r.get("headSha") or "-")
PY
}

delete_branch() {
  [ "$keep_branch" -eq 1 ] && { say "kept branch ${branch} (--keep-branch)"; return 0; }
  holds="$(remote_branch_sha)"
  if [ ! -e "$tmp/remote.failed" ]; then
    [ -n "$holds" ] || return 0
    if [ "$holds" != "$sha" ]; then
      say "left branch ${branch} alone: it now holds another commit ($(printf '%s' "$holds" | cut -c1-12))"
      return 0
    fi
  fi
  # The lease makes the remote refuse the delete if the branch moved after the look above.
  if git push --quiet "--force-with-lease=refs/heads/${branch}:${sha}" "$REMOTE" ":refs/heads/${branch}" > "$tmp/delete.out" 2>&1; then
    say "deleted branch ${branch}"
  else
    warn "could not delete branch ${branch}; delete it by hand: git push ${REMOTE} --delete ${branch}"
    sed 's/^/    /' "$tmp/delete.out" | tail -n 8 >&2
  fi
  return 0
}

# Read the finished run $1 with conclusion $2, print the result, exit with its status.
report() {
  run_id="$1"; conclusion="$2"
  log_ok=1
  gh run view "$run_id" --log > "$tmp/run.log" 2> "$tmp/log.err" || log_ok=0
  [ "$log_ok" -eq 1 ] || : > "$tmp/run.log"
  set +e
  "$PY" - "$tmp/run.log" "$conclusion" "$log_ok" <<'PY'
import re, sys
text = open(sys.argv[1], errors="replace").read()
conclusion, log_ok = sys.argv[2], sys.argv[3] == "1"
counts, summary = {}, None
for m in re.finditer(r"=+ ((?:\d+ [a-z]+(?:, )?)+) in [0-9.]+s[^=\n]*=+", text):
    summary = m.group(1)
if summary:
    for n, word in re.findall(r"(\d+) ([a-z]+)", summary):
        counts[word.rstrip("s") if word in ("errors", "warnings") else word] = int(n)
passed, failed, errors, skipped = (counts.get(k, 0) for k in ("passed", "failed", "error", "skipped"))
failing = []
for m in re.finditer(r"(?:FAILED|ERROR) (\S+::\S+|\S+\.py)", text):
    if m.group(1) not in failing:
        failing.append(m.group(1))
line = "%d passed, %d failed, %d errors, %d skipped" % (passed, failed, errors, skipped)
# What the CI box chose to run: the last line ops/scripts/ci-run-tests.sh printed about it.
kind = None
for m in re.finditer(r"ci-run-tests: kind=(targeted|full|nothing)\b([^\n]*)", text):
    kind = m
if kind:
    what = {"targeted": "the test files the change needs", "full": "the full suite",
            "nothing": "no test"}[kind.group(1)]
    print("ci-offload: the CI box ran %s (kind=%s%s)" % (what, kind.group(1), kind.group(2).rstrip()))
def out(code, verdict):
    print("ci-offload: %s: %s (run conclusion: %s)" % (verdict, line if summary else "no test counts in the log", conclusion))
    for t in failing[:50]:
        print("  " + t)
    if len(failing) > 50:
        print("  ... and %d more" % (len(failing) - 50))
    sys.exit(code)
if "ci job gate: refused" in text:
    m = re.search(r"ci job gate: refused \(([^)]*)\)", text)
    print("ci-offload: REFUSED by the CI box's job gate (%s)" % (m.group(1) if m else "no reason given"))
    sys.exit(4)
if conclusion == "cancelled":
    print("ci-offload: CANCELLED: the run was cancelled before it finished (a newer push to the same branch does this)")
    sys.exit(3)
# The suite's own limit (conftest.py prints this line, then exits 124) leaves no
# summary line, so without this the stop read as "FAIL: no test counts".
limit = re.search(r"test run exceeded (\d+)s \(fleet_run_timeout\)", text)
if limit:
    done = None
    for m in re.finditer(r"\[progress [^\]]*\] (\d+)/(\d+) [^|]*\| pass (\d+) fail (\d+) skip (\d+)", text):
        done = m.groups()
    where = ("%s of %s tests done (%s passed, %s failed, %s skipped)" % done) if done else "no progress line in the log"
    stopped = "the suite was stopped at its %s s limit on the CI box; at the last progress line: %s" % (limit.group(1), where)
    if failing or (done and int(done[3]) > 0):
        print("ci-offload: FAIL, and %s (run conclusion: %s)" % (stopped, conclusion))
        for t in failing[:50]:
            print("  " + t)
        sys.exit(1)
    print("ci-offload: SUITE TIMED OUT: %s. Not a pass; the log shows no failed test before the stop (run conclusion: %s)" % (stopped, conclusion))
    sys.exit(11)
if failed or errors or failing:
    out(1, "FAIL")
if conclusion == "timed_out":
    out(5, "TIMED OUT on the CI box")
if conclusion != "success":
    out(1, "FAIL")
if not log_ok:
    print("ci-offload: NOT A PASS: the run says success but its log could not be read, so no test was counted")
    sys.exit(6)
if kind and kind.group(1) == "nothing" and passed <= 0:
    print("ci-offload: NOT A PASS: no test covers this commit's change from main, so the CI box ran none. "
          "Write the test, or run the full suite with --full")
    sys.exit(12)
if passed <= 0:
    print("ci-offload: NOT A PASS: the run says success but no passed count was found in its log")
    sys.exit(6)
out(0, "PASS")
PY
  status=$?
  set -e
  delete_branch
  exit "$status"
}

# Wait for run $1 to finish, then report.
wait_and_report() {
  run_id="$1"
  deadline=$(( $(date +%s) + timeout_min * 60 ))
  while :; do
    set -- $(view_run "$run_id")
    run_status="${1:-unknown}"; run_conclusion="${2:--}"; run_sha="${3:--}"
    if [ "$run_status" = "completed" ]; then
      if [ "$run_sha" != "$sha" ]; then
        warn "NOT A PASS: run ${run_id} is for commit ${run_sha}, not the commit pushed (${sha})"
        delete_branch
        exit 8
      fi
      report "$run_id" "$run_conclusion"
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      warn "TIMED OUT after ${timeout_min} min; run ${run_id} is ${run_status}. Branch ${branch} is kept."
      warn "When it has finished: $(basename "$0") --result --name ${name}"
      exit 5
    fi
    sleep "$POLL"
  done
}

# --- --result ---------------------------------------------------------------

if [ "$mode" = "result" ]; then
  # The commit under test is what the branch holds; HEAD may have moved on.
  remote_sha="$(remote_branch_sha)"
  [ ! -e "$tmp/remote.failed" ] || die 10 "NOTHING KNOWN: ${REMOTE} did not answer: $(tail -n 1 "$tmp/lsremote.err")"
  if [ "$landing" -eq 1 ] && [ "$remote_sha" != "$sha" ]; then
    die 8 "expected the release worker to publish the immutable landing branch at ${sha}"
  fi
  [ -n "$remote_sha" ] && sha="$remote_sha"
  run_line="$(find_run "$sha")"
  [ ! -e "$tmp/list.failed" ] || die 10 "NOTHING KNOWN: gh could not list runs: $(tail -n 1 "$tmp/list.err")"
  set -- $run_line
  [ $# -ge 1 ] || die 7 "NOT A PASS: no run found for ${sha} on ${branch}"
  run_id="$1"
  set -- $(view_run "$run_id")
  [ $# -ge 1 ] || die 10 "NOTHING KNOWN: gh could not read run ${run_id}: $(tail -n 1 "$tmp/view.err")"
  if [ "${1:-unknown}" != "completed" ]; then
    warn "run ${run_id} has not finished (${1:-unknown}); ask again later"
    exit 9
  fi
  if [ "${3:--}" != "$sha" ]; then
    warn "NOT A PASS: run ${run_id} is for commit ${3:--}, not ${sha}"
    exit 8
  fi
  report "$run_id" "${2:--}"
fi

# --- push -------------------------------------------------------------------

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  die 2 "uncommitted changes: the CI box tests commits, so commit first"
fi
untracked="$(git status --porcelain --untracked-files=normal | grep -c '^??' || true)"
[ "$untracked" = "0" ] || warn "note: ${untracked} untracked path(s) are not part of the commit and will not be tested"

git fetch --quiet "$REMOTE" "$BASE" 2> "$tmp/fetch.err" \
  || die 2 "could not fetch ${BASE} from ${REMOTE}: $(tail -n 1 "$tmp/fetch.err")"
if git merge-base --is-ancestor "$sha" FETCH_HEAD; then
  die 2 "${BASE} on ${REMOTE} already has this commit: nothing new to test (a ci/ branch with no commit of its own starts no run)"
fi

# --- add the merged work to a full run --------------------------------------

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
lib=""
for c in "$here/lib" "${HOME}/.steadfaste-fleet/scripts/lib"; do
  if [ -f "$c/full-run-queue.py" ] && [ -f "$c/test-select.py" ]; then lib="$c"; break; fi
done
if [ "$alone" -eq 0 ] && [ -z "$lib" ]; then
  warn "note: full-run-queue.py or test-select.py was not found (run fleet-update.sh), so work already merged into ${BASE} is not added to this run"
elif [ "$alone" -eq 0 ]; then
  needs_full="$full"
  if [ "$needs_full" -eq 0 ]; then
    sel=0; "$PY" "$lib/test-select.py" --repo "$top" --base FETCH_HEAD > /dev/null 2> "$tmp/select.err" || sel=$?
    case "$sel" in
      0) ;;
      3) needs_full=1 ;;
      *) warn "note: the test selector failed (exit ${sel}), so work already merged into ${BASE} is not added to this run: $(tail -n 1 "$tmp/select.err")" ;;
    esac
  fi
  if [ "$needs_full" -eq 1 ]; then
    land="$("$PY" "$lib/full-run-queue.py" gather --repo "$top" --worktree "$tmp/land")" || land=""
    if [ -n "$land" ] && [ -d "$tmp/land" ]; then
      cd "$tmp/land"
      sha="$(git rev-parse HEAD)"
      if [ "$name_given" -eq 0 ]; then
        name="$(printf '%s' "$sha" | cut -c1-12)"
        [ "$full" -eq 0 ] || name="${name}.full"
        branch="ci/${agent}/${name}"
      fi
      say "a full run is needed, so it also tests the work already merged into ${BASE}: $(printf '%s' "$sha" | cut -c1-12) on local branch ${land}"
      say "if it passes, land ${land}, not your own branch (--alone tests only yours)"
    fi
  fi
fi

already="$(remote_branch_sha)"
[ ! -e "$tmp/remote.failed" ] || die 2 "could not read ${branch} on ${REMOTE}: $(tail -n 1 "$tmp/lsremote.err")"
if [ "$already" = "$sha" ]; then
  # An earlier call pushed this commit and its branch is still there. Follow that run.
  say "${branch} already holds $(printf '%s' "$sha" | cut -c1-12): pushing nothing, following its run"
else
  [ "$landing" -eq 0 ] || die 2 "expected the release worker to publish the immutable landing branch at ${sha}"
  # Runs of this commit listed before the push belong to an earlier try. Never read them as this one's.
  find_run "$sha" "" ids > "$tmp/before.ids"
  [ ! -e "$tmp/list.failed" ] || die 2 "gh could not list runs, so a new run could not be told from an older one: $(tail -n 1 "$tmp/list.err")"
  say "pushing $(printf '%s' "$sha" | cut -c1-12) to ${branch} on ${REMOTE}"
  git push "$REMOTE" "HEAD:refs/heads/${branch}" || die 2 "push failed (see above); nothing was sent to the CI box"
fi

# The run appears a few seconds after the push. No run at all is a failure.
waited=0
run_line=""
while :; do
  run_line="$(find_run "$sha" "$tmp/before.ids")"
  [ -n "$run_line" ] && break
  [ "$waited" -ge "$START_WAIT" ] && break
  sleep "$START_POLL"
  waited=$(( waited + START_POLL ))
done
if [ -z "$run_line" ] && [ -e "$tmp/list.failed" ]; then
  # The last look did not get an answer, so "no run" was never observed. A run for this push may be
  # going: say nothing is known and keep the branch, which --result needs to find that run.
  warn "NOTHING KNOWN: gh could not list runs for ${branch}, so whether a run started is not known: $(tail -n 1 "$tmp/list.err")"
  warn "The branch ${branch} is kept on ${REMOTE}. Ask again (the name finds the branch even after HEAD has moved): $(basename "$0") --result --name ${name}"
  exit 10
fi
if [ -z "$run_line" ]; then
  warn "NOT A PASS: no run started for ${sha} on ${branch} within ${START_WAIT}s."
  warn "Likely the workflow's path filter skipped this push, or ${WORKFLOW} on this commit does not start on ci/ branches."
  delete_branch
  exit 7
fi
set -- $run_line
run_id="$1"; run_url="${4:--}"
say "run ${run_id}: ${run_url}"

if [ "$mode" = "nowait" ]; then
  say "not waiting. For the result (and to delete the branch): $(basename "$0") --result --name ${name}"
  exit 0
fi

say "waiting up to ${timeout_min} min (the tests a change needs take minutes; a full suite about 47 min once the box is free)"
wait_and_report "$run_id"
