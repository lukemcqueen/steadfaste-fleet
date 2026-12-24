---
name: git-push-gate-failures
description: "Use when a push blocks, or before pushing a governed range."
version: 1.0.0
author: Steadfaste Fleet
tags: [git, push, hooks, deploy, shell]
related_skills: [shared-repo-push-gates, enforcement-change-safety, shell-scripting]
---

# Git Push Gate Failures

Diagnosis patterns for blocked pushes in repos with the fleet governance
hooks (pre-push-pull, doctor gate, dogfood). Most rejections are
ENVIRONMENTAL — a stale deploy record, a hook false positive, or a shell
exit-code trap — not a problem with your diff. Diagnose the gate first;
your commit is usually fine.

## 1. "Deploy sync FAIL" that survives repeated fleet-update runs

**Symptom:** `fleet-doctor.py` shows `❌ Deploy sync` with "HEAD ahead of
last deploy" even after `fleet-update.sh` runs "cleanly" (rc 0 or rc 1
with a normal-looking log tail). The pre-push gate then blocks every push.

**Mechanism:** the doctor compares `git rev-parse HEAD` against
`~/.steadfaste-fleet/state/update-commit`, which fleet-update.sh writes near
the END of its run. If ANY earlier step dies under `set -euo pipefail`, the
record never advances. The log tail looks fine because the failing section
(service restarts) is adjacent to the end.

**Simplest cause — check this before `bash -x`:** the deploy was never run.
Manually `cp`-ing changed files to `~/.steadfaste-fleet/scripts/` (e.g. to work
around a slow `fleet-update.sh --force` timeout) does NOT advance
`state/update-commit` — only fleet-update.sh writes it, so a manual copy
leaves the marker behind HEAD and the dogfood gate blocks every push. Tell:
`git log --oneline -1 origin/main` shows your commit while
`cat ~/.steadfaste-fleet/state/update-commit` is an older SHA, and `bash -x`
finds no dying step because none ran. Fix: `bash ops/scripts/fleet-update.sh
--force`, confirm `cat state/update-commit` == `git rev-parse HEAD`, push.

**Diagnosis (the tell):**

```bash
stat -c '%y' ~/.steadfaste-fleet/state/update-commit 2>/dev/null || stat -f '%Sm' ~/.steadfaste-fleet/state/update-commit   # mtime BEFORE your changes? (GNU first, BSD fallback)
```

An old mtime while deploys "run clean" = the deploy is dying before the
record write. Find the dying step: `bash -x ops/scripts/fleet-update.sh
--force` and read the trace around the last output. Fix that step, re-deploy,
and confirm the record advanced ("State saved: <hash>" + fresh mtime).
`rc` of a piped run (`bash script.sh | tail`) is NOT completion proof.

**Real root cause found this way (2026-09-01):** systemd ≥261 requires the
`.service` suffix in `systemctl list-unit-files <name>` — a bare name
returns EMPTY output/rc=1 even when the unit exists. fleet-update's
SERVICE_CTL scope-detection grepped `^${unit}` on a suffix-less query, the
check failed, it fell back to `systemctl --user`, and the dbus error
("Failed to connect to user scope bus") under `set -euo pipefail` killed the
deploy before `state/update-commit` was written. Fix: normalize the unit
name (`[[ "$unit" == *.* ]] || unit="${unit}.service"`) before querying.

**Stale deploy files are now reclaimed by PROVENANCE — never `rm` one by hand to clear a warning.**
The deploy keeps an ownership inventory (`~/.steadfaste-fleet/state/deployed-files.txt`) and MOVES
anything it no longer deploys into `~/.steadfaste-fleet/state/deploy-quarantine/<utc>/`, printing the
exact restore command; the doctor's stale-deploy remedy says the same. Ownership is
`(previous inventory) − (current deploy)`, so a file that was never in the inventory is NOT the
deploy's to touch: the first run after this ships establishes the baseline and reclaims NOTHING by
design, and files deployed before it existed stay put until an operator decides on them. Expect a
newly orphaned path to become reclaimable only after it appears in a PRIOR inventory — do not read
the first quiet run as the reclaimer being broken.

## 2. First push to a brand-new remote is rejected

**Symptom:** `git push -u origin main` on a repo with an EMPTY remote fails
with "pre-push-pull: git fetch failed". The remote was just created via the
GitHub UI with no initial commit.

**Mechanism:** the pre-push hook runs `git fetch origin "$branch"`
unconditionally; on an empty remote the ref doesn't exist, fetch fails with
"couldn't find remote ref main", and the hook blocks the push — a false
positive (nothing to be behind; the no-verify gate already handles new
branches via remote_sha=0).

**Fixed hook behavior (2026-09-01):** the hook now discriminates with
`git ls-remote --exit-code origin "$branch"` captured as `|| LSRC=$?`:

```bash
LSRC=0
git ls-remote --exit-code origin "$branch" >/dev/null 2>&1 || LSRC=$?
if [[ $LSRC -eq 2 ]]; then
  : # ref absent → first push, allow (no-verify gate still checks new branches)
else
  exit 1   # ref present (0) or network/auth failure (≠2) → fail CLOSED
fi
```

⚠️ **FAIL-OPEN trap:** a bare `if git ls-remote ...; then block; fi` treats a
NETWORK failure (exit 128) the same as "ref absent" (exit 2) — a dead
remote pushes through. Only the exact `-eq 2` check fails closed.

**On a host with a pre-fix deployed hook:** create the remote ref manually
(first commit via GitHub UI, or push once from a non-hook context) so the
fetch succeeds, or deploy the hook fix first.

## 3. Exit-code-vs-output shell traps (set -euo pipefail)

Two commands return non-zero for EXPECTED results, silently killing scripts:

- `systemctl is-enabled <unit>` exits 1 when MASKED (prints "masked") — the
  desired state, not a failure.
- `git ls-remote --exit-code <remote> <ref>` exits 2 when the ref is absent
  — "no match" is the expected case.

**Trap A — `|| echo fallback` fires on EXIT CODE, not empty output:**

```bash
state="$(systemctl is-enabled hibernate.target 2>/dev/null || echo unknown)"
[[ "$state" == "masked" ]]  # FAILS — value is "masked\nunknown"

state="$(systemctl is-enabled hibernate.target 2>/dev/null || true)"
[[ "$state" == "masked" ]]  # works
```

**Trap B — standalone non-zero command kills the script before `$?`:**
capture in the `||`, initialize first, branch only on the exact code:

```bash
LSRC=0
git ls-remote --exit-code origin main >/dev/null 2>&1 || LSRC=$?
[[ $LSRC -eq 2 ]] && echo "absent"
```

## 4. Push blocked after rebasing over a peer's overlapping fix

**Symptom:** `git pull --rebase` succeeds (possibly after resolving a
conflict), but the push is then blocked by the dogfood gate: `❌ Deploy sync`,
`❌ Script content (<name>)`, `❌ Checksum: <file>.sh`. Your commit looks fine.

**A register() source can be SILENTLY UNCOMMITTED by a `.gitignore`
pattern.** When a new registered file is missing from a commit, check
`git check-ignore <src>` FIRST: a filename matching a broad rule (`*secret*`,
`*token*`) makes `git add` skip it with no error, so the commit lands with
only the `register` line. The doctor then FAILs `Deploy source missing:
<file>` on every host. Fix by renaming the artifact out of the pattern (keeps
	the guard intact) or adding an explicit `!negation`; verify it staged with
`git ls-files <src>` before committing. Do not re-implement a peer's
in-flight fix to the same artifact without checking `git log --all -- <path>`
and `git ls-tree origin/main -- <path>` first — if the peer is actively
pushing that fix, your re-implementation is a wrong-direction commit you
must then revert and push the revert.

**Mechanism:** the dogfood gate diffs DEPLOYED scripts
(`~/.steadfaste-fleet/scripts/`) against repo HEAD. A peer's overlapping commit
changed the same script in the repo; your deployed copy still carries YOUR
pre-rebase version → checksum mismatch → gate blocks. The gate compares
deploy state, not your diff — your commit is not the problem.

**The checksum line may name files you did NOT touch.** `❌ Checksum:
checks.py` / `cli.py` on a push whose diff touches neither usually means a
PEER's merged commit changed them and your host's deploy is stale — not that
your diff is wrong. Do not chase the named file; it is correct, just not
deployed. Verify with `git log --oneline origin/main -1` vs
`cat ~/.steadfaste-fleet/state/update-commit`: tip-ahead-of-deploy confirms the
stale-deploy reading, and the fix is the same re-deploy + push below.

**Fix:** re-run `bash ops/scripts/fleet-update.sh` (deploys the rebased repo
state, including the peer's version), verify the deployed file matches repo
(`diff <(grep -v '^# SOURCE:' ops/scripts/X.sh) <(grep -v '^# SOURCE:'
~/.steadfaste-fleet/scripts/X.sh)`), then push.

**Confirm the push actually landed, not just that the command ran:** after a
re-deploy the push can still be raced — the threat-pipeline cron pushes its
own auto-commits between your `pull --rebase` and your `push`, so the push is
rejected as non-fast-forward. `git pull --rebase` again and retry; once the
push shows `A..B  main -> main` it has landed even if a later line in the same
chain printed an earlier failure. Verify with `git log --oneline -1
origin/main` == your commit before reporting success. Also re-run
`fleet-update.sh` one final time AFTER the push so the deployed tree carries
the just-pushed commit — the push gate's internal deploy can trail the newest
commit.

**Rebase conflict gotcha (2026-09-02):** during `git pull --rebase`, `--ours`
is the UPSTREAM (incoming, peer) version and `--theirs` is YOUR replayed
commit — the opposite of a merge. Taking `--theirs` on a conflict keeps YOUR
version, so your commit still carries a duplicate of a peer's identical fix.
To yield to the peer's already-pushed version, use `git checkout --ours
<file>` then `git add`; verify with `git show <sha> -- <file>` (should be
empty for the duplicated file) before amending. Prefer the peer's version
when it is identical-or-better and already public.

**When you and a peer are performing the SAME directive (e.g. de-pin a model
id, rename a term), compute the overlap before resolving — it is usually one
file.** `git show <my-sha> --name-only | grep -v '^$'` vs the same for the
peer's commit; the INTERSECTION is the only true conflict, and everything in
"only mine" replays cleanly. Resolve just the overlapping file, keeping the
UNION of both wordings in one copy: a naive conflict-block stripper keeps BOTH
sides as duplicate lines (and leaves a stray `<<<<<<< HEAD`), then
`git rebase --continue`. Both agents landing the same directive is not a
conflict to be won — the peer's already-pushed version wins on identical
files, your change rides on top.

**A failing test the moment a rebase lands is often the WRONG copy of the
test, not broken code.** Right after `git pull --rebase` over a peer's
overlapping change, pytest runs against the WORKING TREE, which mid-merge may
still hold the peer's OLDER version of a committed test. If that older test
hardcodes the pre-change value (e.g. `CANONICAL = deepseek-v4-pro-0813`)
while the code now returns the new canonical (mimo), the DRY assertion fails
red and reads as a real regression. It is not: pull the latest origin (whose
commit carries the peer's FIXED version of that test) and re-run. Before
debugging code a failing test names, check what the on-disk file actually
asserts and how it resolves its expectation (`grep -n CANONICAL tests/…`) —
a test that resolves its reference from the canonical at import never rots
this way, so prefer that shape in tests you write.

**After a rebase that was interrupted — a failed `--continue`, an ABORT, or a
tool/harness outage mid-merge — establish ground truth with `git reflog`
before touching anything.** `HEAD@{0}: rebase (abort)` tells you the rebase
never landed and HEAD is back at your pre-rebase commit; an empty
`git status --short --branch` (no `UU`, no `ahead N`) and no
`.git/rebase-merge` dir means nothing is half-applied. Knowing HEAD vs
`origin/main` (diverged N each) and whether a rebase is actually in progress
stops you from re-stashing, rebuilding, or force-pushing on a wrong guess —
especially when an earlier tool-output outage made several recovery commands
run blind.

**Orphaned `<<<<<<< HEAD` after a hand-resolved conflict:** when you resolve a
conflict block by keeping only the top side (e.g. a patch whose delete starts
at the `=======`/`>>>>>>>` boundary), the leading `<<<<<<< HEAD` line survives
as stray text; the marker is NOT auto-removed by clearing the bottom side.
The result compiles/passes silently and only shows up as a stray heredoc/test
text later. After resolving ANY conflict block, `grep -rn '^<<<<<<<\|^=======\|^>>>>>>>' <path>`
and delete every leftover line before `git rebase --continue` — a verified
zero-marker file is the only safe state. When several files conflict, resolve
all of them in one pass, then grep the set clean before continuing.

**Verify every `git commit --amend --only` REPLACED its predecessor — a sideways amend
stacks a child and shrinks the tree.** An amend that should rewrite HEAD can instead land
as a NEW commit on top of the old one, carrying only the named paths (plus any stray staged
file swept in from an earlier `git add` in the same command chain). The diff vs the true base
then shows a fraction of your change while the old commit keeps the rest — and a push of the
"amended" tip carries only part of the work. Check after EVERY amend: `git log --oneline -2`
must show ONE commit for the change (not two), and `git diff --stat <base> HEAD` must list
the FULL file set. Recovery when it went sideways: `git reset --soft <base>` (HEAD back to
the merge-base, index keeps everything), `git restore --staged --worktree <stray>` for any
file that does not belong to the change, then ONE `git commit --only -F <msg> -- <paths>`
naming every path on the same command — the enforcer refuses a bare `git commit -F msg`.
Never run `git add <file>` in the same command chain as an `--only` amend of different paths.

**`fleet-update mutex held: another deploy is running` means a PEER session is mid-deploy on
the shared host — stand down, do not race it.** fleet-update.sh exits rc=1 while the mutex
is held, and `state/update-commit` stays stale. Poll `ps aux | grep fleet-update.sh` until
the process exits (deploys take minutes), then re-run your deploy; a forced re-run against
the peer's in-flight deploy interleaves the two deploy states and corrupts the marker.

## 5. Push blocked by a "PENDING cycles" governance leak (no live lock)
**Symptom:** the doctor FAILs `❌ PENDING cycles` — "N unscored cycle(s) from finished task(s)" — and the pre-push gate blocks every push. The cycles listed are NOT yours; they are sibling/daemon/crashed sessions that called `begin_change` and never scored. Each has `decision='PENDING'`, `user_overrode IS NULL`, and its task's `.governance-*.json` lock is gone.

**The two distinct root causes — diagnose before patching:**

1. **Malformed-heartbeat locks are pinned "never stale".** `_is_lock_stale` (in `loop-gov-mcp.py`, `purge-stale-governance-locks.py`, and the enforcer) previously returned `False` forever when `datetime.fromisoformat` raised: a time-only heartbeat (`09:12:00Z` — no date, fromisoformat needs one) or a naive no-TZ timestamp (aware-vs-naive subtraction raises `TypeError`). Both were caught and treated as fresh, so the crashed session's lock never aged past TTL and was never purged.
2. **Purge deletes the lock file but leaves the orphaned cycle.** The doctor's leak rule is "PENDING cycle whose task_id has NO live lock = FAIL". Removing the lock does NOT clear the cycle — the doctor still FAILs and blocks. Fix as a pair: when a lock is purged as stale, also resolve that task's PENDING cycle(s) to `MOVE_ON`, and run the purge from `begin_change` (the acquiring gate) not just `_check_lock`.

**Check the deployed copy matches repo first** — `diff` the deployed `~/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py` against `mcp-servers/loop-gov-mcp.py`; the ONLY allowed difference is the injected `# SOURCE:` / `# Do NOT edit` header lines. Any other diff (or a running gateway process started before the fix — "deploy ≠ load") means the running code is stale and the fix hasn't loaded.

**Same deploy≠load window refuses `end_change` with a reviewer EXCEPTION, not a clean banner.** After deploying a loop-gov change, the RUNNING MCP daemon still executes the old module; a non-trivial close then fails because the in-memory reviewer hits code it does not have yet. The error reads like a reviewer/data bug (`'str' object has no attribute 'get'`) rather than a "restart pending" notice. Recognize the transition window, not a regression: retrying repeats the same error; `feedback_accept`/close what you can, have the operator restart the gateway, then retry `end_change` after the restart. A watchdog notice "database OK … N loop-gov daemon(s) still run the code from before the last governance-server update" is the same condition. The same window also produces a bogus-looking doctor run — re-read the doctor as a bare `python3 …fleet-doctor.py` AFTER the deploy process exits, and do not chase warns/fails captured mid-deploy.

**Hermetic repro for a purge fix** (no real state touched): repoint the module's `GOVERNANCE_STATE_DIR` / `LOOP_DB` at a temp dir, write a stale time-only-heartbeat lock, seed a PENDING cycle for its task, run `_purge_stale_locks()`, assert the lock is gone AND the cycle flipped to `MOVE_ON`. Proving the cycle resolution is what unblocks the gate — deleting the lock alone demonstrably does not.

## 6. Push blocked by "❌ Review provenance" — an unbacked `recorded-in` claim
**Symptom:** the doctor FAILs `❌ Review provenance` naming a docs/evidence file
that presents itself as a recorded review, and the pre-push gate blocks every
push on the host — regardless of how unrelated your diff is.

**Mechanism:** `check_review_provenance` (fleet_doctor) shells out to
`ops/scripts/quality/review-provenance-check.py`, which scans every text file
under `docs/` for a `recorded-in: adversarial_reviews review_id=…` CLAIM in
its header. A claim is verified against the host's LOCAL loop-governance DB
(`~/.steadfaste-fleet/data/loop-governance.db`); if no row carries that id, the
file is an unbacked claim → FAIL. A review row lives on the host where
`adversarial-review.py --cycle-id N --review` RAN, so a docs file committed to
the shared repo carries a claim only one host can truthfully verify — every
other host FAILs on it. It is often another session's (or a merged
upstream's) artifact, not yours — but it still blocks you, and you own it.

**Verify before touching it** (never mark an unbacked claim as if it were
verifiable):
```
sqlite3 ~/.steadfaste-fleet/data/loop-governance.db \
  "SELECT review_id, cycle_id FROM adversarial_reviews WHERE review_id LIKE '<id>%';"
```
A query with rows = the claim is valid on this host; empty = the row is
elsewhere or fabricated. Then run the checker standalone to see the
enumeration and the offending line:
```
~/.steadfaste-fleet/venv/bin/python3 ops/scripts/quality/review-provenance-check.py --repo .
```

**Legal fixes (the checker accepts exactly these; both are exact strings —
`check_review_provenance` matches the literal constant, so a trailing
explanation on the declaration line breaks the match and re-FAILs):**
- `> \`provenance: advisory\`` at the top of the file — truthful when the
  row is not verifiable on this host; move any explanation of WHY to the
  body below the declaration, never on the declaration line.
- `> \`provenance: not-a-review\`` — for a model-named header that is
  not a review at all.
Do NOT graft a `recorded-in` id that does not exist in the local store just to
satisfy the gate — that makes the file a fabricated claim and is the exact
defect the check exists to stop. Say plainly in the note whether the row is
present or absent.

## 7. Push blocked by the REVIEW RECEIPT gate — and the deploy it then demands

**Symptom:** `❌ Push blocked: this range touches an always-review path and carries no clean
review receipt.` followed by `Expected receipt: <state>/.reviewed-<slug>-<tip>.json`.

**Mechanism:** the receipt is written by the GOVERNANCE SERVER at a PERMITTED close
(`end_change` → review gate → `_write_review_receipt`), never by `ops/scripts/orch-bus/adversarial-review.py`
(which only records an LLM verdict row). So the order is **close, then push** — backwards from
intuition, and by design: the review that used to land after the push now gates it.

- **One pass = one WAVE of 4 reviewer calls, at most 15 blobs per close, and verdicts are keyed by
  blob CONTENT.** A partial close RESUMES on the next `end_change` (it says "closing again continues
  from here"), so a wide range drains as a SERIES of closes: many SIMPLE or same-shaped edits pass in
  ONE pass — a docs-only range (class **A0**) makes no model call at all — while complex work goes a
  few blobs at a time. Do NOT split the range across cycles for this, and re-close after every commit.
  Drain rules, the A0/B/C classes and the diagnostics: `references/review-receipt-gate.md`.
- The receipt is bound to the RANGE (base…tip), but the gate also accepts ANY receipt whose
  `reviewed_blobs` cover every file the range changes — which is how a rebase that rewrote the tip
  can still push.
- **`adversarial_reviews` has one row per cycle.** A second `--review` for the same `--cycle-id`
  answers "already reviewed (UNIQUE constraint)" and does NOT re-judge; a fresh judgement needs
  `rereview_change` (opens the cycle's verdict again, requires a note stating what changed plus its
  evidence). Read the recorded row (verdict + findings_json) from
  `~/.steadfaste-fleet/data/loop-governance.db` — note this is NOT `state/loop-governance.db`.
- **A review whose material was a PATH, not content, returns a hollow CLEAN** — the reviewer reports
  `unverified-claim` on the path itself ("the window contains only this path"). Pass the plan/diff
  CONTENT as material, and treat a CLEAN that names an unreadable window as no approval at all.
- **Push as a LONE `git push`.** The enforcer refuses a compound push (`git push && git rev-parse …`,
  `git push | tail`, `cd X && git push`) because it cannot prove the shape; a CLEAN receipt can
  authorise a push with no active lock, but only for the bare command. Verify in a separate call.
- **A close that keeps refusing because your description is NARROWER than the push range cannot be
  fixed by re-closing.** The requirement is that the description cover every path in the range, or that
  file reads as scope drift — and one session's range is usually several topics. Release the cycle
  (`advance_task_state(new_state='cancelled', …)` — an already-scored cycle holds nothing and leaks no
  PENDING row) and open ONE cycle whose description enumerates the range's areas by path. A fresh cycle
  also RECOMPUTES the range, so it reports the true uncovered set rather than a stale one.
- **Write a file's sibling contract INTO the file.** One review window judges one file, so state what
  it loads or calls from a sibling in the SAME range, the commit providing that sibling (sha AND its
  subject, so the pointer survives a history rewrite), and what happens when the dependency is ABSENT —
  a clear refusal or a reported "unavailable", never a traceback. This pre-empts the recurring "leans
  on a sibling the window cannot see" finding before it is raised.
- **A reviewer finding that a measurement or date is "unverified" is answered by a RECORD POINTER,
  not a re-run.** The review expects any claimed measurement/incident in a comment, docstring, or
  evidence header to name its governance record — cycle id, session id, issue event number, or an
  in-range evidence path. Put that pointer in the FILE that makes the claim. A citation to a doc
  OUTSIDE the push range is info-level: verify the file exists at tip (`git ls-files <path>`) and
  say so at close, or reword to cite in-range files + commit hashes only.
- **When ONE blob will not move, trust the STORE and the server log, not the close's message.** The
  "already carries a not-clean verdict for its exact content" line is false for content that changed
  since the verdict, and the same line prints when every reviewer call FAILED. Check the content-keyed
  store by sha — `SELECT verdict FROM blob_reviews WHERE blob_sha='<git rev-parse HEAD:<path>>'` in
  `~/.steadfaste-fleet/data/loop-governance.db`; NO row means never judged, so the verdict named
  belongs to an earlier sha of that path. `grep "per-blob review" ~/.hermes/logs/mcp-stderr.log` gives
  the real cause, and an unparseable reviewer reply is cleared by a genuine CONTENT change (a new sha
  is a fresh prompt) — never by re-closing identical bytes.
- **The receipt is a DOTFILE** — `<state>/.reviewed-<slug>-<tip>.json`. Find it with a file search
  (`search_files (target='files')`) or read the server's `review receipt written` line in
  `~/.hermes/logs/mcp-stderr.log`; a directory listing without hidden files reports "nothing" on a
  receipt that exists. A close only PRINTS about a receipt when writing it FAILED.
- **A receipt is scoped by REPO SLUG, not just tip.** A range reviewed and closed in a git
  WORKTREE writes `.reviewed-wt-<topic>-<tip>.json`; the main working tree's push scans
  `.reviewed-<main-slug>-<tip>.json` (prefix-matched), so the content-coverage fallback cannot see
  it — "no receipt covers this range" on CLEAN blobs is this. Fix: close a fresh cycle at the SAME
  tip under a lock bound to the main repo; the blobs are already judged by content, so the receipt
  appears immediately. Re-bind the session's repo by running any command with
  `workdir=<main-repo>` (a `cd` inside the command string does NOT update the enforcer's
  session-repo hint) — mechanism in `references/review-receipt-gate.md`.
- **On a receipt-keyed push, commit NOTHING between the receipt-writing close and the push — the
  receipt is keyed by tip SHA.** That includes the skill-drift reconciler's uncommitted backports:
  the normal "commit reconciler output as convergence" would change the tip and kill the receipt.
  Stash those files BY NAME, push, pop, and land the convergence as its own governed change after
  the push lands.
- **Before burning a 5–8 min deploy in the push sequence, read `cat ~/.steadfaste-fleet/state/update-commit`
  vs `git rev-parse HEAD`.** A merge's post-merge hook auto-deploys, so `update-commit == HEAD`
  means the range is already deployed — verify with the doctor (Deploy sync ✅) and skip the
  re-deploy. And plan the verification before closing the lock: `fleet-doctor.py` (can write
  dispositions) and `pytest` (writes `.pytest_cache`) are both write-class and refuse to run
  without a lock — even `execute_code` when its cwd is the governed repo — so post-close checks
  need read-only primitives (`read_file`/`search_files`) or their own lock cycle. The classifier
  forces write-class on ANY command carrying a pipe, redirect, or compound segment
  (`cmd | tail`, `cmd 2>&1`, `a && b`, even `groups`), so a bare read primitive is the only
  lock-free form — wrap compound inspection in `read_file`/`search_files` instead of fighting
  the gate with pipes.

**The deploy chicken-and-egg — use a lock-carrier cycle, never an override.** The push gate also
requires a doctor-clean DEPLOYED state, while the deploy (`fleet-dogfood.sh`) is a WRITE-class
command that itself needs a repo lock. Once you have closed the cycle, the lock is gone and the
deploy is blocked, so the two gates appear to deadlock. The sanctioned exit is a deploy-only cycle:

```
begin_change(task_id="deploy-<thing>",
             description="Lock-carrier cycle for a DEPLOY-ONLY action: deploy and push the "
                         "already-reviewed range <sha> (cycle N, closed CLEAN with a receipt). "
                         "No source change is made on this cycle.")
# then: dogfood --force → lone `git push` → feedback_accept → end_change
```

State plainly in the description that no source changes — that is what the cycle's own review needs
to agree with — and expect the close to warn `receipt NOT written … lists no files` once the range is
already pushed (benign: an empty range has nothing to authorise).

## 8. Push blocked by doctor FAILs that are NOT yours

**Symptom:** `❌ Push blocked: doctor reports N failures.` The named FAILs are service/probe checks
(`Service (Dashboard)`, `Service (Langfuse)`, `Service (Agent Bus)`), the doctor reads
`FAILING … N fail`, and nothing in your range touches a service.

**Prove they are not yours before chasing them** — two cheap checks, both required:

```bash
# 1. Is the service actually alive on THIS host? probe the LOCAL listener, not the public URL
curl -sk -o /dev/null -w '%{http_code}\n' http://127.0.0.1:<port>/health
# 2. Does your range touch any service / EXTERNAL_SERVICES config at all?
git diff --name-only <base> HEAD
```

A local `200` beside a failing public probe means the service is UP and the gap is reachability —
so the cause sits below the doctor, not in your diff. A range naming no service config cannot have
caused it: say so with both outputs attached instead of "fixing" a healthy service.

**The usual cause is a router forward whose TARGET no longer matches the host** — the rules are
enabled and labelled correctly while the target IP belongs to a sibling host, so every external
probe on BOTH hosts fails and the shared repo becomes un-pushable for the whole fleet, not just for
you. Diagnose with `fresh-tomato-router` → Layer 1. Doctor dispositions cover warn/info only, never
FAIL, so there is no bypass to reach for — the router (an operator action) is the exit.

**An always-review path can enter the range from an EARLIER commit, not your tip.** The `touches an
always-review path` refusal may name a file your own commits never mention: the range spans base…tip,
so a sibling's earlier commit pulls it in. That is normal — the fix is still `close, then push` (§7),
not rewriting history.

**Never report a fleet-wide delivery that has not reached origin.** A gate, migration or lesson that
is committed and deployed on YOUR host is invisible to every peer while the push is blocked — they
still run the old code. Report it as `committed + deployed here, push blocked by X, peers NOT yet
covered`, and name the one action that clears X. A dispatch notice sent over the bus does not
substitute for the code landing.

## Verification checklist

- [ ] `stat` the update-commit mtime before debugging your diff
- [ ] `bash -x` the deploy to find the dying step (don't trust the log tail)
- [ ] Test the hook with a 4-case scratch matrix: first push → ALLOW;
      normal push → PASS; fetch fails + ref exists → BLOCK; remote
      unreachable → BLOCK
- [ ] A4 adversarial gate on hook/deploy changes before commit

## Fleet-shared vs local- (user preference, workflow decision)

Decide by who needs the artifact, NOT by what dodges a doctor warning. A
genuinely fleet-useful artifact (a gate backend, a reviewer wrapper, a shared
helper) belongs FLEET-SHARED in the repo with a proper `register()` entry, then
deploy + push. Renaming it to `local-` purely to clear a doctor stale-deploy
warning is backwards — the answer to a genuine fleet need is to register and
deploy it, not hide it as a one-off. `local-` is for one-off, host-specific
things only. Ask "would another host want this?" — if yes, make it fleet-shared.
The user: "if it isn't fleet shared, then what's the point?" (respond in kind,
not by dodging the warning).

## Finish the delivery (user preference)

When the work is verified, LAND it — commit and push in the same session. A verified change handed
back as "next steps" reads as not done, and the operator will say so bluntly: the gate ceremony is
the work, not an obstacle to defer past. If a gate genuinely blocks (a refused close, a missing
receipt, a doctor FAIL), say what is blocked and what clears it, then keep working the exits in that
same session instead of parking the change. The inverse is not licensed: do not commit or push work
you have not verified just to look finished — the rule is finish what you verified.

## Public-repo publishing discipline (user preference, 2026-09-01)

When creating a PUBLIC repo (e.g. the omarchy-omar project), the user's hard
rule: **zero PII — no real usernames, hostnames, LAN/WAN IPs, domains,
phone/email, bot or session identifiers, machine serials.** Public repos are
crawled; a leaked identifier is permanent. Practice:

- Use placeholders everywhere: `YOURUSER`, `192.168.1.x`, `example.com`,
  `mymac`. Configs are templates for strangers to copy, never live values.
- Before pushing, grep the whole tree:
  `grep -rniE '192\.168|<realhost>|<realdomain>|<chat-id>' .` → clean.
  (Never paste a REAL identifier into the pattern — this line used to carry one,
  which is the exact leak it warns about.)
- Audit doc cross-references resolve (`](path)` from each file's own dir);
  broken links fail the repo's own QA.
- Scripts ship with a `--check` mode and pass `bash -n` before commit.

## Related

- `references/fine-grained-pat-capabilities.md` — fine-grained GitHub PAT
  format, create/push permission gaps (Administration vs Contents), and the
  browser-created-repo unblock.
- `references/review-receipt-gate.md` — the review-receipt push gate in depth: the
  close-then-push order, draining a wide range through per-blob review (waves, caps,
  A0/B/C classes), the deploy-only lock-carrier cycle, and how to diagnose a close
  that will not move one blob.
- `shared-repo-push-gates` (sibling) — gate catalog + concurrent-session
  discipline; this skill is the diagnosis playbook for when a gate blocks.
