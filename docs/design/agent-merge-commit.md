# Agent merge commits under a reviewed receipt — plan

Status: PLAN ONLY. No code in this change. Every "will" below is a proposal for later slices.
Owner decision required: this narrows one refusal of the commit-scope guard for every agent.

## Goal

1. Close an existing hole: a conflict-free merge by an agent creates a commit that never runs
   `pre-commit-score`.
2. Replace the "merge commits are human-only" workaround with a mechanism: an agent may commit
   a merge only when the exact staged result was recorded in a receipt after review, in a
   private worktree, under a live governance lock.
3. Keep every other gate running unchanged, and keep ordinary bare commits refused everywhere,
   worktrees included.

## Current reality (read from the tree at 62c03053c)

- **The guard.** `ops/scripts/pre-commit-score` `_commit_scope_guard` refuses a commit when
  `_commit_scope_verdict` is `bare` (the commit uses the repo's real index) and
  `_commit_scope_actor` is `agent` (process ancestry). Its stated reason (lines 24-34 of that
  file) is one shared index in one shared checkout: a bare commit took 17 files where 8 were
  intended. Record: `docs/evidence/commit-scope-guard-2026-10-22.txt`.
- **A second layer.** `plugins/governance-enforcer/__init__.py` `_check_commit_scope_gate`
  refuses, by command text, a `git commit` with no `--`/`--only` in a Hermes terminal call.
  `git merge --continue` does not match that text and reaches only the hook.
- **The collision.** Git refuses a pathspec commit while a merge is in progress. The installed
  git (2.54.0) carries the strings `cannot do a partial commit during a merge.`, `... during a
  cherry-pick.` and `... during a rebase.` (read with `strings` on the git binary,
  2026-12-24). So no agent-shaped commit can finish a conflicted merge.
- **The workaround.** `skills/devops/shared-repo-push-gates/SKILL.md` ("A MERGE COMMIT is
  HUMAN-ONLY") has the agent prepare the merge and the operator run `git commit --no-edit`.
  The only reason given is the collision. The operator does not review the staged set; the
  hook's gates do the checking.
- **The hole.** `githooks(5)` for this git: `pre-merge-commit` "is invoked by git-merge ...
  after the merge has been carried out successfully", and when a merge has conflicts "this
  hook will not be executed, but the pre-commit hook will". The repo installs `pre-commit`,
  `post-commit`, `pre-push`, `prepare-commit-msg` and `post-merge` scripts and no
  `pre-merge-commit` (`ls ops/scripts`, `ls ops/install/hooks`, and a repo-wide grep for the
  name returns nothing). Consequence: a conflict-free, non-fast-forward `git merge` by an
  agent mints a commit with no commit-scope guard, no secret-leak scan and no adversarial scan
  at commit time. This is read from git's manual and the file listing; it has NOT been
  reproduced on this host. Slice 1 starts by reproducing it in a test.
- **What still backstops the hole today.** The close gate reviews push-range blobs that carry
  no verdict (`blob_reviews` in `loop-governance.db`, `mcp-servers/loop-gov-mcp.py`
  `_blob_verdict_rows`). That covers adversarial review before push. It does not cover the
  commit-time secret-leak scan or the scope guard.
- **Worktrees.** A linked worktree has its own index (`<common>/worktrees/<name>/index`), so
  the sweep the guard exists for cannot cross from the shared checkout into it. The hook
  already resolves this in its `worktree-identity` block (`git rev-parse --git-common-dir`).

## Proposed approach

### A. `pre-merge-commit` hook (closes the hole)

Install a `pre-merge-commit` hook that execs `pre-commit-score`, as git's own sample does.
After it, a clean agent merge is a bare commit like any other and is refused unless part B
allows it. Fast-forward merges create no commit and are unaffected. Humans stay spared by the
existing ancestry rule.

Rollout, because this adds a refusal:

1. Inventory first. Callers that can mint a merge commit today: plain `git pull` in
   `ops/scripts/agent/agent-message-handler.py` and `ops/scripts/agent/commands.py`. Every
   other caller found uses `--rebase` or `--ff-only`. Each plain pull becomes `--ff-only`
   (a diverged deployed clone is a fault to report, not to merge silently).
2. Ship the hook in report mode: it runs the gates, logs would-refuse lines to
   `~/.steadfaste-fleet/logs/pre-merge-commit.log`, exits 0.
3. After 7 days with no unexplained line, flip to enforce. A fleet-doctor check fails while
   the hook is absent or still in report mode past its date, so report mode cannot be left on.

### B. Merge receipt (replaces "human-only" in a private worktree)

**Agent flow.**

1. `begin_change` with `repo_path` = a linked worktree.
2. `git merge --no-commit --no-ff <ref>`; resolve conflicts; `git add`.
3. `fleet merge review --cycle-id <N>` builds the resolution report (below), runs the recorded
   reviewer over it and stores the verdict. On findings: fix the resolution and run it again.
4. `fleet merge record --cycle-id <N>` writes the receipt (below) or refuses.
5. `fleet merge commit` runs `git commit --no-edit`. The hook decides; the wrapper decides
   nothing and exists so neither command-text layer needs a new exception.
6. Close the cycle and push as usual.

A clean merge takes the same flow. The allow branch is expected NOT to open from
`pre-merge-commit` (git appears to run that hook before it writes `MERGE_HEAD`; slice 1
measures it), so a plain auto-committing `git merge` by an agent is refused once the hook
enforces, and its refusal message names this flow.

**Review set.** Computed against the single merge base `B` of `HEAD` (ours, `O`) and
`MERGE_HEAD` (theirs, `T`), with result `R`, per path (absence counts as a value):

- only one side changed (`O == B` or `T == B`), or both changed identically: the expected
  result is the changed side. `R` equal to it is NOT in the set.
- anything else is in the set: both sides changed differently (whatever `R` is, including
  `R == O` or `R == T`), or `R` differs from the expected result.

So taking one side wholesale on a contested path is in the set, and so is every path a
`-s ours` style merge drops, because there `R` differs from the expected result. An empty set
means the result is exactly what a conflict-free three-way merge produces. `record` refuses
(human path) when there is more than one merge base or more than one `MERGE_HEAD`.

**Resolution review (the component that produces the verdict).** `fleet merge review`
writes, for each path in the review set, the diffs `B→O`, `B→T` and the resulting content,
into one report, and passes it to the same recorded reviewer `adversarial-review.py` uses
(shared function, same model resolution, fixed prompt, material below the untrusted-data
marker). The verdict is stored in a new `merge_resolution_reviews` table keyed by
(`cycle_id`, `report_digest`), where `report_digest` is the sha256 of the report bytes. It
reads the staged index, so it works on uncommitted resolutions; it does not depend on
`blob_reviews` or on the close gate. A report over the reviewer's size limit is split by path
into parts, each reviewed and all required to pass; over 40 parts `review` refuses and the
merge takes the human path. Blobs with new content are reviewed a second time, as files, by
the close gate once committed, because they are then in the push range without a verdict.

**Receipt.** One row in a new `merge_receipts` table in `loop-governance.db`:
`worktree_path` (physical), `head_sha`, `merge_heads` (sorted, joined), `index_digest`
(sha256 of `git ls-files -s -z`, which covers path, mode and blob of every entry),
`tree_sha` (`git write-tree`), `cycle_id`, `session_id`, `report_digest`, `review_paths`,
`created_at`. Primary key: (`cycle_id`, `worktree_path`, `head_sha`, `merge_heads`,
`index_digest`), inserted with `INSERT OR IGNORE`, so two concurrent `record` calls for the
same state in the same cycle produce one row, and a different state or a different cycle
produces its own row. sha256 comes from Python `hashlib`
(no `sha256sum`/`shasum` dependency, so macOS and Linux behave alike).

`record` refuses unless all hold:

- `MERGE_HEAD` exists in this worktree's git dir, and no index entry is unmerged.
- The worktree is linked (git dir differs from common dir, physical paths).
- `check_repo_lock` reports a live lock covering this worktree path, and `--cycle-id` is that
  lock's PENDING cycle.
- `record` regenerates the resolution report from the current index and requires a passing
  `merge_resolution_reviews` row for this cycle with exactly that `report_digest`. Any change
  to the resolution after review changes the digest and is refused.
- An empty review set needs no reviewer call and is recorded with the digest of the empty
  report.

**Hook check.** `_commit_scope_guard` gains one allow branch, evaluated only when the verdict
is `bare` and the actor is `agent`. It allows only when ALL hold, and any error or unknown
reads as refuse:

1. `MERGE_HEAD` exists in this worktree's git dir.
2. The worktree is linked.
3. A live lock covers this worktree path (the same `check_repo_lock` predicate via
   `loop-gov.py`, not a re-implementation).
4. A receipt row matches this worktree path, current `HEAD`, current `MERGE_HEAD` set, the
   digest of the index the hook was handed, AND the live lock's PENDING `cycle_id`. A receipt
   from an earlier cycle on the same worktree does not authorise a commit under a new lock.

Binding to `HEAD` makes a receipt single-use without a "consumed" flag: after the commit,
`HEAD` differs. `--amend` needs no new rule: git refuses an amend mid-merge, and after the
merge `MERGE_HEAD` is gone so the branch never opens.

**After the hook: closing the window.** Git re-reads the index after `pre-commit` returns, so
an entry staged in that instant would be committed unchecked. Two guards:

- `fleet merge commit` compares the new commit's tree and parents to the receipt and exits
  non-zero, loudly, on mismatch.
- `pre-push-pull` refuses to push a merge commit when receipts exist for its parent set and
  NONE of them carries the commit's tree. (Record, fix, record again leaves two rows; the
  commit matching either passes.) This one is structural: it does not depend on the wrapper
  having been used. A merge commit with no receipt at all for its parents is not refused at
  push: that is what a human's merge looks like, and a commit object does not say who made it.

### C. What does not change

- Ordinary bare commits stay refused for agents in every checkout, including worktrees.
- The shared main checkout stays human-only for merge commits in this version.
- Every other gate in `pre-commit-score` runs on the merge commit exactly as today.
- The human path in the skill stays valid and documented as the fallback.

### D. Documents changed with the code

- `skills/devops/shared-repo-push-gates/SKILL.md`: the human-only paragraph becomes "receipt
  path in a worktree; human path otherwise".
- `AGENTS.md` and `CLAUDE.md` worktree rule: "a merge that needs a commit" is added as a
  reason to create a worktree.
- `docs/evidence/`: a re-runnable script and output for the hole and for each refusal.

## Proof each slice must carry (known-bad first)

In `pre-commit-score --self-test` and `tests/test_merge_receipt.py`, each built in a temp
repo with a linked worktree and run to completion:

| Case | Expected |
|---|---|
| Clean non-ff agent merge, no `pre-merge-commit` hook | commit created with no gate (pins the hole; must flip in slice 1) |
| Same, hook in enforce mode, no receipt | refused |
| Fast-forward merge | unaffected |
| Conflicted merge in a worktree, from an UNREVIEWED resolution through `review`, `record`, `commit` (reviewer stubbed at the model call only) | allowed; all other gates ran |
| Clean merge via `--no-commit --no-ff`, empty review set, receipt | allowed |
| Contested path resolved by taking one side wholesale | path is in the report; no receipt without a passing review |
| `-s ours` merge that drops the other side | every dropped path is in the report |
| Reviewer returns findings; resolution unchanged | `record` refuses |
| Resolution edited after a passing review | `record` refuses (digest differs) |
| Two merge bases; octopus merge | `record` refuses |
| Receipt from an earlier cycle, new live lock on the same worktree | hook refuses |
| Record, fix, record again, commit, push | push allowed |
| No `MERGE_HEAD` (ordinary bare commit in the same worktree) | refused |
| Main checkout, otherwise valid | refused |
| No live lock; lock on another path; lock expired between record and commit | refused |
| No receipt; receipt for another worktree path | refused |
| `HEAD` moved; `MERGE_HEAD` differs | refused |
| Extra file staged after record; content changed; mode changed | refused |
| Unmerged entry present | `record` refuses |
| DB unreadable or table missing | refused (fail closed) |
| Human ancestry, bare merge commit | allowed as today |
| Tree differs from receipt at push | `pre-push-pull` refuses |
| Two `record` calls at once, same state | one row |

## Threat model, stated plainly

Unchanged from the guard's own: one unix account, so an agent can write the DB, edit the
hook, or launder ancestry. All of that is attributable and not preventable without privilege
separation (`pre-commit-score` lines 72-90). The receipt therefore proves "this exact staged
result was recorded after its resolution report passed review, and has not changed since". It does
not prove which session is committing: the hook can see that a live lock covers the
worktree, not who holds it.

## Known limits

- **Committer identity.** As above; the lock check is presence, not ownership.
- **Uncontested paths are trusted.** A path only one side changed, taken as that side
  changed it, is assumed to have passed the gates on its branch. The hook's per-file scans
  still run on it; the resolution review does not see it.
- **A receipt-less agent merge is invisible at push.** It can only arise by skipping the
  hook, which the bypass detector and the logged no-verify check already cover.
- **Human fallback after an agent recorded a receipt (close review ADV-17654-1).** If an
  agent records a receipt and a human then changes the resolution and commits it by the
  human path in section C, the commit's parents match a receipt but its tree does not, so
  the push rule as written refuses a legitimate human merge. Not designed here. Slice 2
  must settle it before the push rule ships: the proposed remedy is that the commit hook,
  on seeing a human actor commit a merge, marks every receipt for that parent set void,
  and the push rule ignores void receipts. Slice 2 carries a test for this mixed case.
- **Criss-cross and octopus merges** stay human-only.
- **Cherry-pick and rebase conflicts** hit the same git refusal and are out of scope. A test
  pins today's behaviour for each so a later change is deliberate.
- **Main-checkout integrations** of `origin/main` remain human-only until measured demand
  justifies extending the receipt there.
- **`MERGE_HEAD` during `pre-merge-commit`** is expected to be absent (unverified; slice 1
  measures it). Either way the outcome is a refusal that points to the `--no-commit` flow.
- **Report-mode week** leaves the hole open for seven more days. It is open today.

## Slices

1. Test that reproduces the hole; `pre-merge-commit` hook in report mode; plain-pull callers
   to `--ff-only`; doctor check.
2. Review-set computation, `fleet merge review` with `merge_resolution_reviews`,
   `merge_receipts`, `fleet merge record`, `fleet merge commit`, with the record-side refusals
   and the end-to-end test from an unreviewed resolution.
3. Hook allow branch, `pre-push-pull` tree check, self-test cases.
4. Flip `pre-merge-commit` to enforce; skill, `AGENTS.md`, `CLAUDE.md`; evidence script.

Each slice is its own governed cycle with its own plan-review receipt. Slices 1 and 4 only
add refusals. Slice 3 is the only one that loosens anything and is the one to hold for
explicit operator approval.
