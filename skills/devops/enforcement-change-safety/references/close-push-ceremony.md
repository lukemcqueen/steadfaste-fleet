# Close → Commit → Push Ceremony (governed repo)

How the cycle-close gate, the review receipt, and concurrent pipeline commits
interact when shipping an enforcement change. Read BEFORE scoring/closing a
cycle that has unpushed commits or a dirty working tree.

## The close gate scans the whole push range's blobs — including files you will NOT commit

`end_change` demands a review verdict for EVERY blob whose content differs in
the push range — that includes pipeline-managed skill files sitting modified
in the working tree that you never intend to commit (skill-drift pipeline
touches them). The close refuses with "N blob(s) not covered by a review
verdict" listing those files.

- **Just retry `end_change`.** Verdicts are keyed by blob CONTENT and the
  close continues from what is already judged (per-close budget ~15 blobs /
  240s), so 2-3 retries clear a backlog of a handful of pipeline files.
- **Do NOT stage/commit the pipeline files to satisfy the gate** — they are
  not yours and committing them breaks the change boundary. The gate judges
  them; it does not require them in your commit.
- Do not read `~/.hermes/plugins/governance-enforcer/` — the end_change
  refusal message IS the procedure.

## A commit after the cycle close voids the receipt — close AFTER the commit

The review receipt is bound to the tip it reviewed. If you score/close the
cycle and THEN commit, the push gate refuses: "this range touches an
always-review path and carries no clean review receipt", naming the new tip.

- The ceremony that works: **commit first, then close a cycle whose range
  covers the commit** (open a dedicated `commit-push` cycle after the
  implementation cycle closed), then the close writes a receipt for the exact
  tip and the push authorizes without a lock-carrier cycle.
- Expected receipt path: `~/.steadfaste-fleet/state/.reviewed-steadfaste-fleet-<tip>.json`
  (or any receipt whose reviewed_blobs cover every changed file).

## A pipeline commit can land mid-cycle and sweep your doc edits into ITS commit

An auto-reconcile pipeline commit (e.g. "auto: reconcile skill-drift strands")
can land on top of your work mid-cycle and include your skill doc-sync edits
in ITS commit — your edits are preserved in HEAD but attributed to the
pipeline commit, and the working tree no longer shows them as modified.

- Before `git add`, check `git status --porcelain` against your intended file
  list. If a file you edited no longer appears, it already landed via the
  pipeline commit — do not re-stage it and do not claim it in your commit
  message's file list.
- Verify what a background commit actually contains with
  `git show <sha> --stat` before trusting that your edits are intact.

## The push is a LONE command

Even with a clean receipt, the push gate refuses any compound shape
(`ls ... && git push`, pipes, redirects). Check the receipt with a separate
read-only call first, then issue `git push origin main` alone.

## Verification gates before an enforcement push

- `fleet-dogfood.sh --force` (pull → deploy → doctor → verify) is MANDATORY
  before pushing enforcement/deploy changes; the doctor's FAILs block pushes.
- The pre-push doctor + mandatory-dogfood gates fire for orchestrators AND
  for any full-committer capability that can modify the files the gates
  verify (an orch-only gate would let the new grant ship unverified).
- After the push: confirm origin/main == HEAD and grep the DEPLOYED hook
  (`~/.steadfaste-fleet/hooks/<hook>`) for the new symbol — a deployed symlink
  pointing at `scripts/` carries the change only after dogfood deployed it.
