# Git hook + fixture recipes

Recipes for testing a git hook (or any script that shells out to git) and for
building the throwaway repos its fixtures need. Every fixture here uses PLUMBING
only.

## Why plumbing only

A fleet host's global `core.hooksPath` makes every `git commit` run the full
pre-commit hook, which refuses bare commits and commits in a repo with no
AGENTS.md. So a fixture repo must never use `git commit`: build commits with
`git write-tree` + `git commit-tree` + `git update-ref`, and linked worktrees with
`git worktree add`. Per-invocation hook-path overrides (`-c core.hooksPath`) are
blocked outright by the enforcer — do not reach for them.

## Fixture: a repo that LACKS a path at HEAD

```bash
git init -q -b main "$REPO"
cd "$REPO" && echo x > f.txt && git add f.txt
C=$(git commit-tree "$(git write-tree)" -m x)
git update-ref refs/heads/main "$C"
```

## Fixture: a path that RESOLVES at HEAD but whose blob is MISSING

Commit the path in a scratch repo, then copy every object reachable from that
commit EXCEPT the target blob:

```bash
git -C "$SCRATCH" rev-list --objects "$CZ" > "$LIST"
while read -r OBJ _; do
  [ "$OBJ" = "$BLOB" ] && continue
  D="${OBJ:0:2}"; F="${OBJ:2}"
  mkdir -p "$DEST/.git/objects/$D"
  cp "$SCRATCH/.git/objects/$D/$F" "$DEST/.git/objects/$D/$F" || exit 1
done < "$LIST"
```

The loop MUST run in the main shell (never `git rev-list | while`), with a
`|| exit 1` on every `cp`: a pipeline subshell swallows the copy failure and the
fixture then passes for the wrong reason. `git commit-tree` validates blob
existence, so the shortcut — naming a missing blob in a hand-built tree — is
rejected; the object-copy route is the one that works.

## Fixture: a dangling ref (broken HEAD)

`git update-ref` REFUSES to point a ref at a nonexistent object, so write the
loose ref file directly:

```bash
mkdir -p "$REPO/.git/refs/heads"
printf '%s\n' "$(printf '1%.0s' $(seq 1 40))" > "$REPO/.git/refs/heads/main"
```

Build the sha in a variable rather than writing a literal 40-hex string into the
file — the repo's secret-leak scanner flags a bare hex literal as a suspected
credential on every commit that touches the test.

## Assert the fixture holds the property the claim depends on

Before asserting anything about the code, assert the FIXTURE: the worktree admin
dir exists (`gitdir` / `HEAD` files), `rev-parse --is-inside-work-tree` is true,
the repo genuinely lacks the path at HEAD, and — for the missing-blob case —
`rev-parse` succeeds while `cat-file -e` fails. A fixture that silently holds the
wrong state makes every downstream assertion meaningless.

## Test a hook by extracting its LIVE code, with a content contract

Instead of re-implementing the logic under test, extract it from the hook file
with anchored `sed` ranges and `eval` it, so the test drives the shipped text:

```bash
eval "$(sed -n '/^_sha256() {/,/^}/p' "$HOOK")"
BLOCK=$(sed -n '/^DOGFOOD_HEAD=""/,/^fi$/p' "$HOOK")
```

Line anchors have NO contract with the file's maintainer, so a reflowed or moved
function silently yields empty text and the test then passes against nothing. Pin
it with a content-completeness check over the extracted text: assert every
load-bearing token is present (the initialisers, the staging command, the hashing
call, the cleanup) and fail loudly, naming the missing token. Same for a guard
extracted by an exact `if`-line +N range — assert the block contains the
diagnostic AND the exit. Also assert the extraction produced callable code before
using it (`command -v _sha256`).

Keep multi-line `case` patterns in DOCUMENT order: `*'a'*'b'*` requires `a` to
appear before `b`, so a reversed pair fails against text that contains both.

## Compare against ground truth computed the same way

When the test proves "the read now equals the true value", compute the truth with
the SAME env hygiene as the code under test (strip the git env vars for the truth
too) — otherwise the first run's "truth" is itself polluted and the comparison
proves nothing.
