# The Deploy Gate, and the Writes That Survive After end_change

## The push can still fail AFTER a clean close — on deploy state, not review state

`git push` re-runs the deploy checks. The signature of a deploy rejection:

```
✅  No active governance lock, but a CLEAN review receipt covers this range
❌  Push blocked: doctor reports 3 failures.
      ❌ Deploy sync
      ❌ Checksum: <file-a>
      ❌ Checksum: <file-b>
```

Read it correctly: the receipt is FINE and the review is done. The deployed tree is
one revision behind the reviewed source, because the close-review fold commits
edited files after the last deploy ran. Do not re-open the review, and do not try to
argue with the receipt — re-deploy.

The deploy check is per-RANGE, not per-file: ONE deploy-mapped file in the range
(skill, script, MCP server, plugin) fails the whole push on deploy-sync until the
deploy runs, even when the rest of the range is docs. The docs-only exemption
applies only to a range that is 100% documentation.

## The remedy is a governed cycle of its own — UNLESS a CLEAN receipt already covers the range

`fleet-dogfood.sh` is an interpreter-run script, so the enforcer classifies it
write-class and refuses it outside a lock. A lock-free attempt just returns the
GOVERNANCE LOCK REQUIRED block, which costs a turn and looks like a wall.

**A receipt that covers the current tip makes the "cycle of its own" step unnecessary.**
The receipt is keyed to tip+base and blob content, and the dogfood deploy changes
none of those — so after the deploy, the bare push is authorised by the receipt
alone. If you are already inside a cycle (lock held), dogfood in-cycle, push, then
close: the close answers `No review receipt — HEAD is already origin/main … nothing to
push`, the tell that the push landed on the receipt and the close correctly wrote
nothing. Only a rebase inside the dogfood (new blobs pulled in) rewrites the range
and demands the re-close from the next section. The full cycle below is for the
other case: no receipt exists and the dogfood's deploy is itself the work of a new
cycle.

```
begin_change(task_id="deploy-sync-<reason>",
             description="re-deploy so the deployed tree matches the reviewed source "
                         "(push gate: Deploy sync / Checksum FAILs)")
bash ~/.steadfaste-fleet/scripts/fleet-dogfood.sh --force     # rc=0 required, ~3 min
#   read its doctor verdict: 0 FAIL (disposed warns/info are fine)
#   confirm: "✅ Deploy sync — deployed commit matches HEAD" and a "✅ Checksum: <file>"
#   line for every file the gate named
feedback_accept(cycle_id=<id>, completeness=10, quality=10, progress=10,
                note="verified: dogfood rc=0; deploy sync + checksums ok; doctor N/0 FAIL")
end_change(task_id="deploy-sync-<reason>")
git push                       # lone, once
```

The dogfood also PULLS. That is where a fast-forward problem surfaces if a peer has
pushed meanwhile (next section).

## A peer pushed first: rebase, RE-CLOSE, then push

The push is refused `non-fast-forward` when origin advanced. Sequence, all inside a
cycle (fetch/rebase are write-class):

1. `begin_change(task_id="reconcile-origin-and-reclose", description=...)`.
2. `git fetch --prune`, then read both sides before touching anything:
   `git log --oneline HEAD..origin/main` (theirs) and `git log --oneline origin/main..HEAD` (yours).
3. `git -c rebase.autoStash=true pull --rebase origin main`. Rebase, not merge — the
   fleet's own sync tool rebases, and a merge commit cannot land through the
   commit-scope guard. Plain `pull --rebase` refuses a dirty tree while the
   skill-reconcile pipeline deliberately leaves `skills/*.md` uncommitted, which is
   what `autoStash` is for.
4. Conflict in a GENERATED artifact (a drift/parity/evidence table under `docs/evidence/`):
   **take the upstream side.** During a rebase `--ours` is the branch you are rebasing
   ONTO, so `git checkout --ours <path>`, `git add <path>`,
   `git -c core.editor=true rebase --continue`. The newer pipeline run supersedes your
   stale copy; your own write to a generated artifact is never the one to keep.
5. The rebase REWRITES THE SHAS and the receipt is keyed to the commit range, so the
   frozen receipt no longer matches the tip. Re-close over the rewritten range —
   verdicts are keyed by blob CONTENT, so unchanged files are already covered and the
   close returns immediately — then push.

Expect to re-run the touched test files after the rebase and to see the peer's own
suite failures in the tree; a red test that also fails at the range base is theirs to
fix and yours to record, not to fold into your commits.

## What survives after end_change

- `git push` — permitted lone, authorised by the receipt. LONE means one bare command:
  any compound shape (pipe, redirect, `&&`, background) is refused as unprovable and
  fails closed.
- The re-deploy / dogfood — needs its own cycle ONLY when the range has no covering
  receipt; with a CLEAN receipt on the tip (including one from a cycle that closed
  over the same range), dogfood runs in-cycle and the bare push rides the receipt.
- Everything else — a file edit, a `git stash pop`, running a verification script, a
  compound inspection that trips the write classifier — needs `begin_change` first.

## Verify the landing with read primitives

After the push, confirm with single bare read commands rather than a compound line
(`echo`/`&&`/redirects promote the whole command to write-class and get it refused):

```
git -C <repo> log --oneline -1 origin/main      # must equal your tip
git -C <repo> status --short                    # must be empty
```
