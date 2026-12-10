#!/usr/bin/env bash
# Regression test: pre-commit-score's dogfood source read must not be fooled by
# the GIT_* environment git exports into hooks (linked-worktree commits).
#
# PREREQUISITES (same as the hook itself): the steadfaste-fleet repo must live
# at ${HOME}/steadfaste-fleet and contain plugins/governance-enforcer/__init__.py
# at HEAD. Run from anywhere: bash tests/test_pre_commit_score_dogfood.sh
#
# Bug (Claude Code agent report): in a linked worktree of another repo, git exports an
# ABSOLUTE GIT_DIR/GIT_INDEX_FILE. The old read did `cd ~/steadfaste-fleet && git
# show HEAD:plugins/governance-enforcer/__init__.py` — under that env, `git`
# reads the repo being committed instead, the lookup fails, and the empty pipe
# hashes to e3b0c442 (sha256 of NOTHING). That empty hash then compared unequal
# to the deployed hash → a false HARD BLOCK on every such worktree commit.
#
# The fix (2026-12-01): strip the GIT_* env (`_dogfood_git`), resolve the blob
# BEFORE hashing, and hash from a temp file with cat-file's exit status checked
# — an unreadable source is detected (fail closed), never hashed. This test
# extracts `_sha256`, `_dogfood_git`, the read block, and the fail-closed
# conditional from the LIVE hook file and executes them under:
#   A  a polluted worktree env (old vs new read)
#   B  a missing source (path absent, and blob absent from the store)
#   C  an unrelated repo (guard must stay silent)
set -uo pipefail

HOOK="$(cd "$(dirname "$0")/.." && pwd)/ops/scripts/pre-commit-score"
FLEET="${HOME}/steadfaste-fleet"
SCRATCH=$(mktemp -d)
trap 'rm -rf "$SCRATCH"' EXIT
FAILURES=0

ok()  { printf '  ✓ %s\n' "$*"; }
bad() { printf '  ✗ %s\n' "$*"; FAILURES=$((FAILURES + 1)); }

# ── build an "other" repo + linked worktree using plumbing only (no hooks) ──
git init -q -b main "$SCRATCH/other-repo"
( cd "$SCRATCH/other-repo" \
  && git config user.email t@t \
  && git config user.name t \
  && echo x > f.txt \
  && git add f.txt \
  && C=$(git commit-tree "$(git write-tree)" -m x) \
  && git update-ref refs/heads/main "$C" \
  && git worktree add -q "$SCRATCH/other-wt" "$C" ) || { echo "SETUP FAILED"; exit 1; }

# ── prove the fixture is a REAL linked worktree with the hook-shaped env ──
WT_ADMIN="$SCRATCH/other-repo/.git/worktrees/other-wt"
if [ ! -d "$WT_ADMIN" ] || [ ! -f "$WT_ADMIN/gitdir" ] || [ ! -f "$WT_ADMIN/HEAD" ]; then
  echo "FIXTURE INVALID: linked-worktree admin dir missing under $WT_ADMIN"; exit 1
fi
if ! git -C "$SCRATCH/other-wt" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "FIXTURE INVALID: other-wt is not inside a work tree"; exit 1
fi

# ── fake HOME #1: ~/steadfaste-fleet LACKS the enforcer path at HEAD ──
FAKE1="$SCRATCH/fake-home-1"
mkdir -p "$FAKE1"
git init -q -b main "$FAKE1/steadfaste-fleet"
( cd "$FAKE1/steadfaste-fleet" \
  && git config user.email t@t \
  && git config user.name t \
  && echo x > f.txt \
  && git add f.txt \
  && C=$(git commit-tree "$(git write-tree)" -m x) \
  && git update-ref refs/heads/main "$C" ) || { echo "FAKE1 SETUP FAILED"; exit 1; }

# ── fake HOME #2: enforcer path RESOLVES at HEAD but its blob is NOT in the
#    object store. Built by committing the enforcer in other-repo, then
#    copying ONLY the commit+tree objects into fake2's store (the blob itself
#    is deliberately left behind) — rev-parse succeeds, cat-file fails. ──
FAKE2="$SCRATCH/fake-home-2"
mkdir -p "$FAKE2"
git init -q -b main "$FAKE2/steadfaste-fleet"
( cd "$SCRATCH/other-repo" \
  && mkdir -p plugins/governance-enforcer \
  && echo 'fake-enforcer-content' > plugins/governance-enforcer/__init__.py \
  && git add plugins/governance-enforcer/__init__.py \
  && CZ=$(git commit-tree "$(git write-tree)" -m z) \
  && git update-ref refs/heads/enforcer "$CZ" \
  && printf '%s' "$CZ" > "$SCRATCH/cz.txt" ) || { echo "FAKE2 SOURCE SETUP FAILED"; exit 1; }
CZ=$(cat "$SCRATCH/cz.txt")
BZ=$(git -C "$SCRATCH/other-repo" rev-parse "$CZ:plugins/governance-enforcer/__init__.py")
# copy every object reachable from CZ EXCEPT the enforcer blob (content-addressed
# loose objects — copying preserves them verbatim). The loop runs in the MAIN
# shell (no pipeline subshell) and every cp failure aborts the test: a silently
# truncated store would make the fixture pass for the wrong reason.
git -C "$SCRATCH/other-repo" rev-list --objects "$CZ" > "$SCRATCH/fake2-objects.txt"
COPIED=0
while read -r OBJ _; do
  [ "$OBJ" = "$BZ" ] && continue
  D="${OBJ:0:2}"; F="${OBJ:2}"
  mkdir -p "$FAKE2/steadfaste-fleet/.git/objects/$D"
  cp "$SCRATCH/other-repo/.git/objects/$D/$F" "$FAKE2/steadfaste-fleet/.git/objects/$D/$F" \
    || { echo "FAKE2 object copy FAILED for $OBJ"; exit 1; }
  COPIED=$((COPIED + 1))
done < "$SCRATCH/fake2-objects.txt"
# the enforcer blob must have been the ONLY skip — the fixture depends on it
SKIPPED=$(grep -c "^$BZ " "$SCRATCH/fake2-objects.txt")
[ "$SKIPPED" -eq 1 ] || { echo "FAKE2 FIXTURE INVALID: enforcer blob not in object list (skipped=$SKIPPED)"; exit 1; }
[ "$COPIED" -ge 2 ] || { echo "FAKE2 FIXTURE INVALID: copied only $COPIED objects"; exit 1; }
( cd "$FAKE2/steadfaste-fleet" \
  && git config user.email t@t \
  && git config user.name t \
  && git update-ref refs/heads/main "$CZ" ) || { echo "FAKE2 SETUP FAILED"; exit 1; }
# prove the fixture: rev-parse resolves, cat-file fails
RESOLVED=$(git -C "$FAKE2/steadfaste-fleet" rev-parse --verify -q HEAD:plugins/governance-enforcer/__init__.py 2>/dev/null || echo "")
if [ -z "$RESOLVED" ] || git -C "$FAKE2/steadfaste-fleet" cat-file -e "$RESOLVED" 2>/dev/null; then
  echo "FAKE2 FIXTURE INVALID: resolved=$RESOLVED (blob unexpectedly present)"; exit 1
fi

# ── fake HOME #3: HEAD points at a commit object NOT in the store (broken
#    repo — rev-parse HEAD fails, so the diagnostic must not blame the path) ──
FAKE3="$SCRATCH/fake-home-3"
mkdir -p "$FAKE3"
git init -q -b main "$FAKE3/steadfaste-fleet"
( cd "$FAKE3/steadfaste-fleet" \
  && git config user.email t@t \
  && git config user.name t \
  && mkdir -p .git/refs/heads \
  && SHA_DANGLING=$(printf '1%.0s' $(seq 1 40)) \
  && printf '%s\n' "$SHA_DANGLING" > .git/refs/heads/main ) \
  || { echo "FAKE3 SETUP FAILED"; exit 1; }
git -C "$FAKE3/steadfaste-fleet" rev-parse --verify -q 'HEAD^{commit}' >/dev/null 2>&1 \
  && { echo "FAKE3 FIXTURE INVALID: HEAD unexpectedly resolves"; exit 1; }

# ── extract the LIVE code under test from the hook file ──
eval "$(sed -n '/^_sha256() {/,/^}/p' "$HOOK")"      || { echo "extract _sha256 failed"; exit 1; }
eval "$(sed -n '/^_dogfood_git() {/,/^}/p' "$HOOK")" || { echo "extract _dogfood_git failed"; exit 1; }
command -v _sha256 >/dev/null 2>&1 && command -v _dogfood_git >/dev/null 2>&1 \
  || { echo "function extraction did not define the code under test"; exit 1; }
# The read block: from `DOGFOOD_HEAD=""` through its closing `fi` (the inner
# ifs are indented, so `^fi$` matches only the block's own close).
DOGFOOD_READ=$(sed -n '/^DOGFOOD_HEAD=""/,/^fi$/p' "$HOOK")
[ -n "$DOGFOOD_READ" ] || { echo "extract dogfood read block failed"; exit 1; }
# Content-completeness contract (ADV-15387-1): the extraction is load-bearing,
# so a future hook edit must fail LOUDLY here, not silently test stale code.
# Every token below is a behavior the scenarios depend on.
for _tok in 'DOGFOOD_HEAD=""' 'DOGFOOD_UNREADABLE=0' 'DOGFOOD_FAIL_REASON=""' \
            'mktemp ' 'rev-parse --verify -q HEAD:' 'cat-file blob' \
            '_sha256 "$DOGFOOD_BLOB_TMP"' 'trap - EXIT'; do
  case "$DOGFOOD_READ" in
    *"$_tok"*) : ;;
    *) echo "extract dogfood read block: missing token '$_tok'"; exit 1;;
  esac
done
# The fail-closed conditional (exact match — the later compare-if shares only
# the `if [[ "$_DOGFOOD_TOPLEVEL"` prefix, not this full condition).
IDENTITY=$(sed -n '/^# BEGIN worktree-identity/,/^# END worktree-identity/p' "$HOOK")
[ -n "$IDENTITY" ] || { echo "extract identity helper failed"; exit 1; }
DOGFOOD_GUARD=$(sed -n '/^if \[\[ "\$_IS_FLEET" == 1 && "\$DOGFOOD_UNREADABLE" == "1" ]]; then/,/^fi$/p' "$HOOK")
[ -n "$DOGFOOD_GUARD" ] || { echo "extract dogfood guard failed"; exit 1; }
case "$DOGFOOD_GUARD" in
  *'refusing to compare against an unreadable source'*'exit 1'*) : ;;
  *) echo "extract dogfood guard: missing fail-closed exit/diagnostic"; exit 1;;
esac

echo "== Scenario A: the OLD read under a polluted worktree env (documents the bug) =="
cd "$FLEET"
# The env git exports into hooks when committing a linked worktree: GIT_DIR is
# ABSOLUTE and points at the worktree's admin dir, GIT_WORK_TREE at the tree,
# GIT_INDEX_FILE at that repo's index.
export GIT_DIR="$SCRATCH/other-repo/.git/worktrees/other-wt"
export GIT_WORK_TREE="$SCRATCH/other-wt"
export GIT_INDEX_FILE="$GIT_DIR/index"
export GIT_COMMON_DIR="$SCRATCH/other-repo/.git"
# assert the exported env matches a real worktree (the fixture must hold the
# properties the bug claim depends on: the paths exist, and the repo they name
# does NOT contain the enforcer at HEAD)
if [ ! -d "$GIT_DIR" ] || [ ! -f "$GIT_INDEX_FILE" ] || [ ! -d "$GIT_WORK_TREE" ]; then
  bad "polluted env does not resolve to real worktree paths (GIT_DIR=$GIT_DIR)"
fi
if git --git-dir="$GIT_DIR" show HEAD:plugins/governance-enforcer/__init__.py >/dev/null 2>&1; then
  bad "worktree repo unexpectedly CONTAINS the enforcer — the empty-pipe cause would not hold"
else
  ok "worktree repo (GIT_DIR=$GIT_DIR) lacks the enforcer at HEAD — the empty-pipe cause"
fi
OLD=$(cd "$FLEET" && git show HEAD:plugins/governance-enforcer/__init__.py 2>/dev/null | _sha256 | cut -d' ' -f1 || echo "")
EMPTY=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
# Scenario A documents the empty-pipe MECHANISM and its hash, not the full
# hard-block chain (compare → mismatch → exit 1). The false block was first
# observed by the Claude Code agent's dogfood pass on pre-commit-score (2026-12-02) and
# reproduced with the committed linked-worktree fixture; the mechanism here is
# the sha256-of-nothing on an empty pipe. The hash e3b0c442… IS the sha256 of
# the empty string, which is what makes an empty pipe a nonempty digest — that
# is the whole reason the old read could not fail closed.
if [ "$OLD" = "$EMPTY" ]; then
  ok "old read produced sha256-of-nothing (e3b0c442) — the false HARD BLOCK hash"
else
  bad "old read produced '$OLD' — expected the empty-pipe hash; the bug may already be fixed or the env differs"
fi

echo "== Scenario A: the NEW read (REAL hook block) under the same pollution =="
# _dogfood_git isolation proof (ADV-15387-2): the SAME polluted env (absolute
# GIT_DIR into another repo's worktree) that makes the unprefixed read return
# e3b0c442 must leave the env-stripped read producing the clean ground-truth
# hash. That contrast IS the behavior under test — the strip is exercised
# under exactly the conditions the bug report describes.
( cd "$FLEET" \
  && export GIT_DIR="$SCRATCH/other-repo/.git/worktrees/other-wt" \
  && export GIT_WORK_TREE="$SCRATCH/other-wt" \
  && export GIT_INDEX_FILE="$GIT_DIR/index" \
  && export GIT_COMMON_DIR="$SCRATCH/other-repo/.git" \
  && eval "$DOGFOOD_READ" \
  && printf 'HEAD=%s\nUNREADABLE=%s\n' "$DOGFOOD_HEAD" "$DOGFOOD_UNREADABLE" ) > "$SCRATCH/a.txt" 2>&1
TRUTH=$(env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_COMMON_DIR \
        -u GIT_OBJECT_DIRECTORY -u GIT_ALTERNATE_OBJECT_DIRECTORIES -u GIT_PREFIX \
        git -C "$FLEET" show HEAD:plugins/governance-enforcer/__init__.py | _sha256 | cut -d' ' -f1)
if grep -q "^HEAD=$TRUTH$" "$SCRATCH/a.txt" && grep -q '^UNREADABLE=0$' "$SCRATCH/a.txt"; then
  ok "new read equals the clean ground-truth hash ($TRUTH), UNREADABLE=0"
else
  bad "new read mismatch:"; cat "$SCRATCH/a.txt"
fi

echo "== Scenario B1: enforcer path absent at HEAD → UNREADABLE=1, REAL guard exits 1 =="
( cd "$FAKE1/steadfaste-fleet" \
  && export HOME="$FAKE1" \
  && unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
         GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX \
  && eval "$DOGFOOD_READ" \
  && _DOGFOOD_TOPLEVEL=$(git rev-parse --show-toplevel 2>/dev/null || echo "") \
  && printf 'HEAD=%s\nUNREADABLE=%s\nTOPL=%s\n' "$DOGFOOD_HEAD" "$DOGFOOD_UNREADABLE" "$_DOGFOOD_TOPLEVEL" \
  && eval "$IDENTITY" \
  && eval "$DOGFOOD_GUARD" ) > "$SCRATCH/b1.txt" 2>&1
B1_RC=$?
if [ "$B1_RC" -eq 1 ] \
   && grep -q '^UNREADABLE=1$' "$SCRATCH/b1.txt" \
   && grep -qi 'refusing to compare against an unreadable source' "$SCRATCH/b1.txt" \
   && grep -q 'enforcer path not found at ~/steadfaste-fleet HEAD' "$SCRATCH/b1.txt"; then
  ok "path absent → UNREADABLE=1 → fail-closed exit 1 + reason + diagnostic (rc=$B1_RC)"
else
  bad "B1 misbehaved (rc=$B1_RC):"; cat "$SCRATCH/b1.txt"
fi

echo "== Scenario B2: blob missing from the store → UNREADABLE=1 (status-checked read) =="
( cd "$FAKE2/steadfaste-fleet" \
  && export HOME="$FAKE2" \
  && unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
         GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX \
  && eval "$DOGFOOD_READ" \
  && printf 'HEAD=%s\nUNREADABLE=%s\nREASON=%s\n' "$DOGFOOD_HEAD" "$DOGFOOD_UNREADABLE" "$DOGFOOD_FAIL_REASON" ) > "$SCRATCH/b2.txt" 2>&1
if grep -q '^HEAD=$' "$SCRATCH/b2.txt" && grep -q '^UNREADABLE=1$' "$SCRATCH/b2.txt" \
   && grep -q '^REASON=cat-file failed' "$SCRATCH/b2.txt"; then
  ok "missing blob → HEAD empty → UNREADABLE=1 + cat-file reason (never hashed to e3b0c442)"
else
  bad "B2 misbehaved:"; cat "$SCRATCH/b2.txt"
fi

echo "== Scenario B4: mktemp failure → UNREADABLE=1 (fail closed, never compared) =="
( cd "$FAKE1/steadfaste-fleet" \
  && export HOME="$FAKE1" \
  && unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
         GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX \
  && export TMPDIR="$SCRATCH/definitely-missing-dir" \
  && eval "$DOGFOOD_READ" \
  && printf 'HEAD=%s\nUNREADABLE=%s\nREASON=%s\n' "$DOGFOOD_HEAD" "$DOGFOOD_UNREADABLE" "$DOGFOOD_FAIL_REASON" ) > "$SCRATCH/b4.txt" 2>&1
if grep -q '^UNREADABLE=1$' "$SCRATCH/b4.txt" && grep -q '^REASON=mktemp failed' "$SCRATCH/b4.txt"; then
  ok "mktemp failure → UNREADABLE=1 + mktemp reason (no compare against an unstaged source)"
else
  bad "B4 misbehaved:"; cat "$SCRATCH/b4.txt"
fi

echo "== Scenario B5: broken HEAD → UNREADABLE=1 + 'HEAD unreadable' reason =="
( cd "$FAKE3/steadfaste-fleet" \
  && export HOME="$FAKE3" \
  && unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
         GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX \
  && eval "$DOGFOOD_READ" \
  && printf 'HEAD=%s\nUNREADABLE=%s\nREASON=%s\n' "$DOGFOOD_HEAD" "$DOGFOOD_UNREADABLE" "$DOGFOOD_FAIL_REASON" ) > "$SCRATCH/b5.txt" 2>&1
if grep -q '^UNREADABLE=1$' "$SCRATCH/b5.txt" \
   && grep -q '^REASON=HEAD unreadable' "$SCRATCH/b5.txt"; then
  ok "broken HEAD → UNREADABLE=1 + 'HEAD unreadable' reason (not blamed on the path)"
else
  bad "B5 misbehaved:"; cat "$SCRATCH/b5.txt"
fi

echo "== Scenario B3: READABLE source falls through the REAL guard (rc=0) =="
( cd "$FLEET" \
  && unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
         GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX \
  && eval "$DOGFOOD_READ" \
  && _DOGFOOD_TOPLEVEL=$(git rev-parse --show-toplevel 2>/dev/null || echo "") \
  && eval "$IDENTITY" \
  && eval "$DOGFOOD_GUARD" ) > "$SCRATCH/b3.txt" 2>&1
B3_RC=$?
if [ "$B3_RC" -eq 0 ] && ! grep -q 'Refusing to compare' "$SCRATCH/b3.txt"; then
  ok "readable source falls through the guard (rc=0, no diagnostic)"
else
  bad "B3 misbehaved (rc=$B3_RC):"; cat "$SCRATCH/b3.txt"
fi

echo "== Scenario C: full flow in an unrelated repo — unreadable source can NOT block =="
# Scope note: this runs the REAL read block + the REAL fail-closed conditional
# back-to-back, in an unrelated repo, with HOME pointed at a fake fleet repo
# whose source is genuinely UNREADABLE (path absent at HEAD). The scope guard
# must swallow the marker (toplevel ≠ ${HOME}/steadfaste-fleet) → rc 0, no
# diagnostic. It does not run the full hook main flow, whose earlier gates
# (commit-scope, ancestry) are outside this fix's blast radius.
( cd "$SCRATCH/other-wt" \
  && export HOME="$FAKE1" \
  && unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
         GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX \
  && eval "$DOGFOOD_READ" \
  && _DOGFOOD_TOPLEVEL=$(git rev-parse --show-toplevel 2>/dev/null || echo "") \
  && printf 'UNREADABLE=%s\nTOPL=%s\n' "$DOGFOOD_UNREADABLE" "$_DOGFOOD_TOPLEVEL" \
  && eval "$IDENTITY" \
  && eval "$DOGFOOD_GUARD" ) > "$SCRATCH/c.txt" 2>&1
C_RC=$?
if [ "$C_RC" -eq 0 ] && grep -q '^UNREADABLE=1$' "$SCRATCH/c.txt" \
   && ! grep -qi 'refusing to compare' "$SCRATCH/c.txt"; then
  ok "unrelated repo: source unreadable (UNREADABLE=1) but guard stays silent (rc=0, no diagnostic)"
else
  bad "unrelated repo blocked by dogfood guard (rc=$C_RC):"; cat "$SCRATCH/c.txt"
fi

echo
if [ "$FAILURES" -eq 0 ]; then
  echo "RESULT: PASS"
  exit 0
else
  echo "RESULT: FAIL ($FAILURES)"
  exit 1
fi
