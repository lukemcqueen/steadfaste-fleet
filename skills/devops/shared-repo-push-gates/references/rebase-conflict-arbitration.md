# Rebase Conflict Arbitration

A rebase stopped mid-way is a DECISION about which side wins, per file. Decide by
file CLASS, not by which side happens to look bigger. The command sequence that gets
you into and out of the rebase lives in
`references/dogfood-gate-and-post-close-writes.md`.

## Inspect before choosing — never resolve from the conflict markers alone

```
git status --short                     # UU = conflicting, M (staged) = already applied
git diff --stat --ours --theirs -- <path>     # how different are the two sides?
git show HEAD:<path>          | head -20      # the side you are rebasing ONTO
git show <sha-being-replayed>:<path> | head -20   # your side
```

Read the two sides' text before picking. A conflict whose two sides share their whole
header and differ only in a regenerated table is a very different decision from one
where your own logic collides with a peer's.

## Which side wins

| File class | Take | Why |
|---|---|---|
| Generated artifact (`docs/evidence/**` drift/parity/coverage tables, scanned inventories, rendered reports) | **Upstream** (`--ours`, i.e. the branch rebasing onto) | It is the output of the NEWER producer run. Your copy was produced earlier and will be regenerated; keeping it re-introduces staleness the pipeline already fixed. |
| Your own source/docs change | **Yours** (`--theirs`) | It is the work being landed; the upstream side has no equivalent edit. |
| A peer's or pipeline's in-flight work | **Them — and keep it out of your commit** | Landing someone else's uncommitted work under your name is worse than a dirty tree. Give it an explicit pathspec, never a stash. |
| A file both sides edited for the same reason | **Upstream, then re-apply only the part that is still missing** | Two attempts at one job; the upstream one already survived its own review. |
| Anything you cannot classify | **Stop and report** | An unreviewed guess in a shared repo is the expensive outcome, not a slow one. |

During a rebase the two flags are inverted from the merge intuition: `--ours` is the
branch you are rebasing ONTO (upstream), `--theirs` is the commit being replayed
(your work). Getting this backwards silently discards the newer produced artifact.

## Resolving and continuing

```
git checkout --ours  <generated-artifact>     # upstream wins
git add              <generated-artifact>
git -c core.editor=true rebase --continue     # core.editor=true: never block on an editor
```

Expect more than one stop in a long range; each stop is judged independently. If the
rebase is the wrong tool for the situation (identical commits both sides, a landed peer
range), `git rebase --abort` returns you to the pre-rebase state with nothing lost.

## After the rebase completes

1. Confirm the range and the tree: `git log --oneline origin/main..HEAD | wc -l`,
   `git status --short` (empty).
2. Re-run the tests you touched — the rebase preserved content, but the tree now also
   carries the peer's changes; a failure that also fails at the range base is theirs.
3. The rewrite moved the tip, so any receipt/certification keyed to the old SHA range is
   invalidated: re-close over the rewritten range before pushing. Verdicts keyed by blob
   CONTENT still cover unchanged files, so that re-close is cheap.
4. Keep the range list clean: a file edited after the previous close belongs to no closed
   range and will be refused at push until a later cycle covers it.
