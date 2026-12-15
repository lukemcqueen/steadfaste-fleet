---
name: fleet-deployment-sync
version: 1.0.0
category: devops
description: "Use when pulling latest or running fleet update."
author: Steadfaste Fleet
license: MIT
platforms: [linux, macos]
---
<!-- Backport provenance (deployed -> repo), 2026-11-16: the lessons below were
     authored earlier the SAME DAY in the DEPLOYED copy on this host (a session
     written to the deployed tree, which the repo copy did not share) during the
     model-servability / selector-value work. They are copied into the repo so the
     deploy carries them fleet-wide. Every repo-only line this supersedes was
     checked by phrase match: each is superseded IN PLACE (a corrected acceptance
     recipe and a corrected latency claim), not lost. -->
<!-- Behavioral-claim evidence (2026-11-26, soul-refine close review ADV-15212):
     the hook-order claim (~L110), the abandoned-unmerged-index shape (~L1072) and
     the stale "7"-vs-3 always-skills count (~L1029) are verified by the re-runnable
     ops/scripts/manage/evidence-fleet-deployment-sync-claims.sh; its captured run
     is docs/evidence/fleet-deployment-sync-claims-2026-11-26.txt (ALL CLAIMS HOLD). -->

<!-- renamed from skills/devops/cortex-deployment-sync/SKILL.md in the cortex-to-fleet sweep; content predates the range (commit 353c3d54) -->


# Fleet Deployment Sync

**Class of task:** any "pull latest", "fleet update", "update from repo", or repo→runtime deployment operation on a Steadfaste Fleet machine. Also covers diagnosing why `fleet-update.sh` FAILED on specific files.

## ⚡ THE SANCTIONED INVOCATION (2026-08-04 — supersedes 2026-07-31 guidance)

Since 2026-08-04 the enforcer's `_is_sanctioned_cortex_update_command()` lets
the EXACT deploy invocation through the terminal gate WITHOUT a governance
lock — this is the lock-free self-recovery that breaks the DOGFOOD deadlock:

```bash
bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh            # canonical (bash prefix OK)
~/steadfaste-fleet/ops/scripts/fleet-update.sh                  # also sanctioned (no prefix)
# allowlisted flags ONLY: --dry-run --status --delta --clean-stale
```

Exact match only — no `sudo`, no `-c`, no chaining (`&&`, `;`, `|`, `>`), no
command substitution, no other scripts or flags. Anything else is write-class
and still requires a governance lock.

**⚠️ Deploy ≠ load:** after a run that updated the enforcement chain, the
RUNNING gateway still executes the OLD enforcer module from memory —
`hermes plugins disable/enable` only writes `config.yaml`, it does NOT
hot-reload the process-global PluginManager singleton. The new enforcer
activates ONLY after `hermes gateway restart`, which agents cannot perform
(lifecycle guard). If the sanctioned command still returns `GOVERNANCE LOCK
REQUIRED` right after a deploy, that is a PENDING RESTART, not a code bug —
stop retrying and ask the host operator (Luke) to restart the gateway.

**An agent reporting the deploy as IMPOSSIBLE is usually one of two things — measure both
before accepting the report as a permissions wall.**

- **It wrapped the command.** The rule above is EXACT-match: `cd ~/x && bash …/fleet-update.sh`,
a pipe, a redirect, or a flag outside the allowlist is write-class and IS refused — that
refusal is the rule working, not a missing permission. Have the agent run the bare form
(`… --status` is an allowlisted read that proves the path in one step).
- **It is reading a STALE enforcer's block message.** The gate's wording lives IN the plugin,
so a host running the previous revision hands its sessions the previous revision's text —
including refusals that name no remedy — and a satisfiable refusal then travels up to the
operator as "this needs someone with administrative access". Name the cause on any host with
ONE command: `fleet-doctor.py --quiet` and its `Stale enforcer plugin` row (the enforcer's
recorded content-change epoch against the gateway's start epoch). A byte-identical enforcer
file on disk settles what the host HAS, never what it is ENFORCING; the row clears by itself
once the gateway cycles. Mechanism, and how to check a peer host remotely:
`deploy-load-verification`.

**Banner fail-safe semantics (2026-08-05):** the restart check (`_restart_pending`)
never silently swallows failures. Return codes: `0` = restart pending (loud
banner), `1` = verified clean (silent), `2` = UNVERIFIABLE (banner fires with
a "⚠ COULD NOT VERIFY restart state" note). Any hash/ps/date failure lands in
the safe direction — the banner FIRES with the note, never quietly means "no
restart needed". If a deploy prints the unverifiable banner plus warnings like
`_sha256_of: sha256sum failed` / `gateway process not found` / `date parse
failed`, the check itself is broken (missing tool, wrong ps pattern, weird
date) — investigate those warnings; do not assume the enforcer is current.

**Use `fleet-update.sh` only when the delta engine skips files that should re-deploy** — plain run is the safe default.

## Step 0 — clear governance debt BEFORE the pull (dead locks + orphan PENDING cycles)

A pull-latest can be blocked before git is even involved: `git pull` and
`begin_change` are both write-class, and the doctor FAILs on PENDING cycles — so
leftovers nobody closed stop the whole operation. Clear them first, in this order.

1. `check_lock` → read `locks[]`, not just your own lock. A lock whose owner
   session has ENDED still reads LIVE while its heartbeat is inside its own TTL,
   so "live" is not the same as "someone is working".
2. **Call `check_lock` as few times as you can — the call REFRESHES heartbeats,
   including other sessions' locks.** Each refresh pushes a dead lock's TTL out
   another full window, which is also why `reclaim_dead_locks` then answers "no
   dead locks": its predicate is heartbeat-past-TTL, never owner liveness. Decide
   from the FIRST reading, and do not go hunting for a force/reclaim path.
3. Confirm the owner is really gone before treating a lock as dead — `session_list`
   shows the owner's `ended_at` and a process-tree read shows whether any runner
   exists. That is evidence for your REPORT; the tool's verdict still governs.
4. Score the orphaned cycles by CYCLE ID — `feedback_accept(cycle_id=<id>, ...)`.
   A `task_id=` resolves only to YOUR session's current cycle, so it will not find
   another session's leftover.
5. `end_change(task_id=<t>)` releases a lock **only when its session id matches the
   current governance session**; for another session's leftover it answers
   "No governance session active. Nothing to release." Do not force it, do not
   delete the lock file, do not race it — leave it to expire and report it.
6. Expect the doctor's `Multi-session repo` warn while a dead lock coexists with
   yours. That is a REAL condition that self-clears at TTL, so dispose it
   `--as deferred` naming the dead session — never "fix" it by touching the lock,
   and never report it as cleared.

**A PULL NEVER DEPLOYS — never infer "the host was updated" from one. Run the sanctioned
`fleet-update.sh` as its own explicit step, then VERIFY a deploy actually ran.** The deploy
hook here is `post-merge` — and which pulls run it is decided by the pull SHAPE, not by the
`--rebase` flag. A TRUE rebase (local commits replayed onto origin) does not run it: git runs
`post-rewrite` for a rebase, so `Successfully rebased and updated refs/heads/main` means the
HISTORY moved and nothing deployed. But a strictly-behind host (0 ahead) `git pull --rebase`
fast-forwards — a merge, not a rebase — and the post-merge hook DOES fire: the pull prints
`Updating … Fast-forward` then `━━━ post-merge: auto-deploying to match new HEAD ━━━` and the
deploy completes inline (measured 2026-12-01: 383 files updated, Agent Bus restarted — that
post-merge block IS the run's Deploy-sync evidence; do not deploy twice over it). Read the
pull's own verb: `Fast-forward` → deployed; `Successfully rebased` → not. Measured on this
repo — a true `git pull --rebase origin main` with local commits finished with ONLY the
fetch + `Successfully rebased and updated refs/heads/main` lines in its output, and
`ps -eo pid,etime,args | grep -E 'fleet-update|fleet-dogfood'` was EMPTY afterwards: the pull
triggered no deploy at all, and a 3-line pull log is a COMPLETE pull, not a truncated one.
So do not read a clean rebase as a deploy (it is fast and lands nothing), and do not expect
finishing a conflicted rebase by hand to re-fire anything either.

Verify the deploy RAN rather than assuming it did — cheapest read first: the deploy log
carries a real transcript; `ps` shows a `fleet-update` process while it runs; and the
doctor's `Deploy sync` row agrees with HEAD. `Successfully rebased and updated
refs/heads/main` tells you the HISTORY is right and nothing whatsoever about the HOST.

## The proper sequence (user directive, 2026-07-31)

> "Whenever there's a governance mechanism change you NEED to fleet update as this is the proper path. no shortcuts."

1. `git pull --rebase origin main` — resolve conflicts (see Pitfall 2).
   A refusal (`cannot pull with rebase: You have unstaged changes` / `Your index contains
   uncommitted changes`) says the TREE IS DIRTY — which is a DIFFERENT fault from being
   BEHIND, and the two need opposite responses. Discriminate before acting: `git fetch
   origin` then `git rev-list --left-right --count HEAD...origin/main`. A `0 0` means
   there is nothing to pull and the dirty index is the WHOLE blocker, so a pull fix
   cannot clear it. `--autostash` is only for a genuinely-behind host whose local edits
   are not its own deliverable — when the dirt is reconciler drift, CONVERGE it by
   committing (Pitfall 30) rather than stashing a lesson the fleet still needs, and note
   that committing into a clean tree also unblocks the next pull.
2. **`bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh`** — the sanctioned lock-free invocation (see ⚡ above)
3. Doctor output is embedded in the update; fix every ❌ (score PENDING cycles, verify governance deployed)
4. Re-run step 2 if the doctor reported failures, until it's clean (0 fail)
   **Two FAILs are point-in-time reads that SELF-CLEAR — read their mechanism before looping a re-deploy:**
   - `Bus stuck msgs` (a `<queue>` message in `processing`): PGMQ marks a read message `processing` for the visibility-timeout window; a handler/cron killed mid-read leaves it there until VT expiry re-exposes it to pending. Re-query the queue (`/api/pgmq/queue/inbox_<you>` shows `processing` vs `depth`) rather than re-deploying — it usually transitions to pending on its own and the check PASSes next run.
   - `Orphan-cycle resolution` (a reaper-closed cycle "claims an abandoned task the same session still holds a live lock for"): right after an interrupted turn, the reaped orphan often shares YOUR reacquired lock's session+task (the lock file path reuses the session ID). It is an artifact of your own open lock — close the active cycle and the FAIL clears; do not hand-edit the DB row.
   - `Checksum: <file>` while the file's OWNING cron is mid-apply (measured: `router-models.json` flagged the moment a manually-fired `orch-model-market-scan` wrote it, minutes before the scan's governed apply committed and deployed it): pgrep the owning job before "fixing". If the owning run is alive, the FAIL is TRANSIENT — its governed apply (begin_change → apply → doctor → commit → push → deploy) lands the file and clears the check itself. Do not disposition it (dispositions never cover FAILs) and do not hand-copy the file — racing the apply's own commit+deploy is how you clobber a peer's in-flight work.
5. **Triage the warnings — `0 fail` is the bar for the UPDATE, not a licence to ignore the rest.**
   The doctor prints `N undisposed` and names each warning/info nobody has decided about
   (`🧹 UNDISPOSED`). For each one: fix it, or record the decision in one command —
   `fleet-doctor.py --disposition "<check name>" --as deferred|deliberate --owner <you> --reason "<why>"`.
   Then say the counts in your report (`454 pass · 12 warn · 7 info · 3 undisposed`), not just
   "warnings are pre-existing".
   - **"Pre-existing" is not a disposition.** The tool decides what counts as known: a check with a
     live disposition prints its owner and date, and a disposition EXPIRES (30 days) after which
     the check is STALE and undisposed again. Deferring is fine; forgetting is not.
   - **"Fix even pre-existing warn" means root-cause the deferred item, not re-defer it.** When the
     operator says fix the warnings, every item with a live disposition is IN SCOPE — a deferral is
     a triage decision, not a verdict that nothing is wrong. Re-open deferred WARNs with fresh eyes:
     a warning that has sat deferred for weeks can still hide a real, fixable defect (measured: the
     `loop-gov daemon` check deferred 2026-10-21 turned out to be a corrupt JSON stamp file from a
     non-atomic concurrent writer — agent-fixable, not a restart-pending artifact; see
     `references/doctor-warning-remedies.md`). Only re-defer when the investigation actually shows
     the cause is environmental or operator-gated.
   - This is deliberately NOT a gate — nothing blocks on it, and no warning becomes a FAIL. What it
     removes is the free, silent wave-through: an undisposed warning is now visible to the operator
     in the tool's own output, and "not part of the update cycle" is only sayable about a check
     that is already recorded.
   - Counterexamples that stay untouched: warnings about missing OPTIONAL infrastructure (no GPU,
     no external key), and warnings whose expected state is not the desired state. Those are
     `--as deliberate` with the reason, not a fix.
   - **Copy the check NAME exactly as printed on the `· <name>` line of the UNDISPOSED block — the
     disposition is refused with `no check named '<X>'` when you paraphrase it.** The summary-line
     prose, the `fix:` command, and the warning text are NOT the check name. Measured twice in one
     update: `--disposition "CLAUDE.md reconcile"` (real name `CLAUDE.md (dev repos)`) and
     `--disposition "nightly-handoff.py"` (real name `Stale deploy: scripts/nightly-handoff.py`) each
     refused. Read the exact name from the UNDISPOSED list and paste it; check the name of an
     already-disposed item from the doctor's own line (it prints `[deferred (owner, since date)]`).
   - **A check that repeats per ITEM is disposed ONCE by its shared name — never by weaving the
     item's detail text (or part of it) into the name.** `Cron bridge ownership` prints a line per
     stray timer, each with a different `UNDECLARED TIMER: <name> …` detail, but the posted name is
     identical (`Cron bridge ownership`) on every line. Crafting `"Cron bridge ownership: <timer> …"`
     from the detail is refused (`no check named …`) and burning a call per timer is wasted — one
     `--disposition "Cron bridge ownership"` records the whole repeated check. Same shape as a
     `Stale deploy: scripts/<old>.py` check that prints once per orphan: dispose by the exact shared
     name printed, not by the per-item tail.
   - **The UNDISPOSED text block TRUNCATES at ~12 entries (`… and N more`) — and `--json` carries NO
     disposition state, so neither view alone lists the full undisposed set.** Each json check object
     has only `name/status/detail/fix` — the `[deferred (owner, since date)]` marker lives ONLY in
     the text view — so the json grep lists every WARN/INFO candidate but cannot tell which of them
     are already decided. The reliable enumeration is ITERATIVE: `--json` names the candidates (dump
     `fleet-doctor.py --json > <file>` and `grep -B1 -e '"status": "WARN"' -e '"status": "INFO"'
     <file>` — name precedes status in each object; keep the two `-e` flags separate, a quoted
     `"WARN|INFO"` alternation is write-class), dispose the visible ones, re-run `--quiet` and read
     the next `UNDISPOSED` block, repeat until `0 undisposed`. Batch by CLASS (cron extras vs stale
     deploys vs skill drift vs harness), not one at a time.
   - **`--disposition` is SLOW — each call re-inits the doctor's MCP layers, ~15s each, so a `for`
     loop over 10+ in one foreground terminal call crosses the 180s timeout mid-loop.** Chunk the
     loop to ~8 per call (each `--disposition` prints `N undisposed` remaining as it goes), or run
     the whole loop backgrounded with `notify=true`. A timed-out loop still records the items it did
     process — re-run `--quiet`, dispose what remains, do not re-dispose what already landed.
   - **`fleet-doctor.py --json` is NOT pure JSON — the doctor prints `[mcp-server] DEBUG:` lines to
     stdout BEFORE the `{`.** A programmatic `json.load` of the raw file fails with
     `Expecting value: line 1 column 2`; skip lines until the first line that starts with `{`, then
     parse from there. The grep recipe above is immune to the prefix, which is another reason to
     prefer it over parsing.
   - **`Repo sync` as the LAST undisposed item right after your OWN deploy is not a warning to
     disposition — a peer pushed during the deploy.** Re-pull once (`git pull --rebase origin main`) AND run the sanctioned deploy
     again — the pull alone lands nothing (a rebase runs no post-merge hook), so this is one pull
     plus one deploy; on a busy stream it repeats until the peers pause. Deferring it hides a genuine behind-origin state (Pitfall 12) and the next deploy
     re-flags it anyway.
   - **A warning a freshly-installed optional layer created is a deliberate artifact of that install,
     not a defect to "fix" by removing the file.** If the installer is the one that placed the file
     (e.g. a kit's own tool copied into `~/.steadfaste-fleet/scripts/` but absent from the deploy map,
     flagged `Stale deploy: …`), deleting it undoes what the operator asked to install — record
     `--as deliberate` naming the installer as the owner, and leave the file. Same for the kit's
     upstream `AGENTS.md` efficiency warning: that file is editorially owned upstream and pinned, so
     it is deliberate, never rewritten on the host.
6. Verify clean state

**Do NOT push** during pull-latest. Local pipeline auto-commits stay local (see Pitfall 3).

**A pull-latest `end_change` that warns `Review receipt NOT written — lock has no repo identity`
is benign — do not loop begin_change→end_change to "fix" it.** The receipt binds a review to a
push range; pull-latest never pushes, so nothing is refused. The warning only matters before an
actual push of an always-review range — then re-run begin_change once with the repo known (or set
FLEET_SESSION_REPO), close again, then push.

## Re-deploy only when your commit touched a DEPLOY-MAPPED path — decide from the doctor, not reflexively

Your own commits move `HEAD` past the deployed revision, and a deploy costs 5–8
minutes, so classify the commit before spending one. A single fresh doctor run
answers it: read `Deploy sync`, `Repo clean`, and the `Checksum: <file>` rows.

- **A deploy-mapped path — anything the register map copies (`skills/`,
  `ops/scripts/`, `hooks/`, the plugin, the cron manifest) — needs the second
  deploy.** Commit the change FIRST, deploy LAST, then verify. Symptoms of skipping
  it: `Deploy sync` ⚠/❌, `Checksum: <file> — MD5 mismatch … Run: fleet-update.sh to
  resync`, or a `Skill drift` entry naming the file you just edited. Landing the
  deploy clears all three at once (measured: a committed `SKILL.md` edit left all
  three sour, and one re-deploy returned `Skill drift ✅` and `Deploy sync ✅`).
- **A docs- or evidence-only commit does NOT disturb deploy sync.** After committing
  a `docs/evidence/*.txt` file, a fresh doctor still read `Deploy sync ✅` and
  `Repo clean ✅` — nothing under `docs/` is registered, so there is nothing to
  resync. Confirm with one fresh doctor run rather than burning a deploy; re-deploy
  only if a check actually flags.
- Either way the post-deploy verification still applies (immutable flags via
  `lsattr`, plugin enabled, doctor `Overall:` with 0 fail) — the rule is about the
  ORDER, not about skipping the check.

## Invoke the deploy so it survives the terminal timeout — background + log redirect

A foreground `bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh | tail -60`
can be KILLED by the terminal tool's foreground timeout (300s) mid-deploy: a real
fleet-update run lasts roughly 5–8 minutes (cron registration + several doctor
passes), so it crosses the cap long before finishing. The process dies, the `| tail`
swallows whatever the deploy had printed, and the state — did it finish? are the
enforcement files re-locked? — is ambiguous. That is not a deploy bug and a clean
re-run resolves it, but you lose the whole run.

Run it as a **background** process with `notify=true`, redirect the FULL output to
scratch, and append a real rc so you can read the verdict from the log. Bind the
stamp to a shell variable ONCE — never write the timestamp twice:

```bash
# background=true, notify=true
stamp=$(date +%s)
bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh \
  > ~/.hermes/cache/scratch/fleet-update-$stamp.log 2>&1
echo "EXIT=$?" >> ~/.hermes/cache/scratch/fleet-update-$stamp.log
```

- **Two separate `$(date +%s)` expansions name TWO different files** — one for the
  `>`, one for the `>>` — so `EXIT=$?` lands in a log WITHOUT the transcript (the
  verdict and the run are split across files, and you must grep every
  `fleet-update-*.log` — several stale from prior runs — to reconstruct which
  exit code belongs to which run). Bind `<stamp>` to one variable so the redirect
  and the append name the same file. A fixed literal name (`fleet-update-fleet.log`)
  is the same trap from the other side: a second run clobbers the verdict of the first
  (see Pitfall 25). Verify the verdict file actually contains the deploy transcript
  before trusting its `EXIT=` line.
- The redirect plus `echo "EXIT=$?"` captures the transcript AND the exit code;
  never judge the run from a `tail` of a pipe that already truncated it.
- Poll with `ps -p <pid>` / `tail` on the log; do not start a second run while the
  mutex is held (Pitfall 13) — wait for the background one.
- After it finishes, verify rather than assume: `lsattr` confirms the `i` flag is
  re-applied on the enforcement files, `git rev-parse HEAD` == `origin/main` for
  Deploy sync, and the doctor's `Overall:` line names the real verdict (0 fail =
  clean; warnings listed are pre-existing, not this deploy's failures). A deploy
  killed by the timeout re-locks when it dies (fail-safe), but confirm by reading
  `lsattr`, not by assuming.
- **The deploy log is NOT guaranteed to carry a doctor `Overall:` summary — `EXIT=0`
  only proves the deploy script completed its copy/relock steps, not that the doctor
  sweep ran.** Do not grep the log for `Overall:` and conclude it is absent/broken;
  run `fleet-doctor.py --quiet` (from the repo cwd, Pitfall 29) yourself as the
  explicit final verification and read ITS `Overall:` line + warning count.

## Pitfall 1: Governance files are immutable — fleet-update is the ONLY deploy path

Deployed governance files carry `chattr +i` (Linux) / `chflags uchg` (macOS):
- `~/.hermes/plugins/governance-enforcer/__init__.py`
- `~/.steadfaste-fleet/scripts/hermes-plugin-lock`
- `~/.steadfaste-fleet/hooks/post-merge`
- `~/.steadfaste-fleet/scripts/{pre-commit-score,pre-push-pull,post-commit-audit,post-push-audit}`

Manual `chmod`/`cp` fails with `Operation not permitted` — the `i` flag survives `chmod`. `fleet-update.sh` handles the full **unlock → copy → re-lock** cycle via `sudo hermes-plugin-lock` (requires a NOPASSWD sudoers rule for `/usr/local/sbin/hermes-plugin-lock`).

**Detect:**
```bash
# fleet-update prints "FAILED: <path>" per immutable filelsattr ~/.hermes/plugins/governance-enforcer/__init__.py   # ----i---------e-------  ← immutable
sudo -n hermes-plugin-lock unlock                          # clears the flags
bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh          # deploy — the ONE sanctioned form
# verify: diff deployed vs repo = empty, plugin enabled, immutable re-applied
```

## Pitfall 8: The dogfood deadlock — run fleet-update FIRST, then begin_change

When the repo's enforcer is newer than the deployed one (Moses pushed), `begin_change` fails with **DOGFOOD REQUIRED** — and the DOGFOOD gate refuses to create a governance lock (it returns BEFORE lock creation). Under the fail-closed terminal policy, every command except the sanctioned one is write-class → blocked without a lock. **Fixed 2026-08-04:** the enforcer's `_is_sanctioned_cortex_update_command()` allows the EXACT deploy command through without a governance lock, so the designed order is:

1. `bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh` (sanctioned lock-free — deploys the new enforcer)
2. THEN `begin_change()` (dogfood gate now passes, repo == deployed)

Do NOT try to `cp` the enforcer file manually (blocked + violates the immutable-deploy rule), do NOT loop retrying `sudo hermes-plugin-lock` forms (write-class, needs a lock — the sanctioned exception covers only the exact fleet-update.sh invocation). Symptom on 2026-07-31: 8+ failed attempts across `bash`, `cp`, `python3 -c` before the fix landed; since 2026-08-04 the bare sanctioned command runs clean.

**⚠️ Deploy ≠ load:** after deploying, the RUNNING gateway keeps the OLD enforcer in memory until `hermes gateway restart` (agent-blocked — the host operator runs it). If the sanctioned command still returns GOVERNANCE LOCK REQUIRED after a deploy, that is a pending restart, not a code bug — do not loop; ask the operator.

## Pitfall 9: `git pull --rebase` replayed commits get logged as `--no-verify` → push blocked

**Symptom (2026-07-31):** You commit (pre-commit hook passes), then `git pull --rebase origin main` (per Rule 14), then `git push` is blocked with:

```
❌  Push blocked: commit <sha> was made with --no-verify
    Re-do the commit through the pre-commit hook.
```

Your commits were NEVER made with `--no-verify`. The rebase **replays** commits without running pre-commit; the post-commit-audit hook sees the missing `.pre-commit-ran` sentinel and logs each replayed commit into `~/.steadfaste-fleet/state/no-verify-log.json`. The pre-push gate then blocks any push whose range contains a logged hash.

**Fix (sanctioned — the hook's own advice):** re-do the commits through the pre-commit hook:

```bash
git reset --soft HEAD~N          # N = your rebased commits; changes stay staged
git reset                        # unstage
git add <files> && git commit -m "<same message>"   # pre-commit runs → sentinel written → NOT logged
# repeat per logical commit, then:
git push origin main
```

Do NOT edit no-verify-log.json (audit tampering). Do NOT `git push --no-verify`. The recommit path is clean: pre-commit writes the sentinel, post-commit consumes it, nothing is logged.

**Prevention:** check for a no-verify log entry right after any rebase: `tail -3 ~/.steadfaste-fleet/state/no-verify-log.json` — if your commit hashes appear with fresh timestamps, recommit before pushing.

**Related:** the agent-fixer crons commit with `--no-verify` (logged 2026-07-30 as `fix: remove trailing backtick…`), which is how corrupted skill edits keep reaching the repo.

## Pitfall 11: never write a literal gateway-lifecycle command into an EXECUTABLE script

The terminal tool's gateway lifecycle guard (`lifecycle_guard.py`) scans the command
string AND the content of any shell script that command runs (`bash <script>`).
Matching is token-aware: a verb split as `re""start` or backslash-escaped is
reassembled before matching, so **literal-splitting buys nothing** — it is obsolete.
The record: `skills/devops/enforcement-change-safety/references/guard-content-scan-false-positive-2026-08-24.md`.

What trips it is an EXECUTABLE script mentioning the lifecycle verb: a banner/echo in
`fleet-update.sh` (or anything run as `bash <script>`) blocks **every** invocation of
that script — including the sanctioned lock-free deploy command — with
"Blocked: command or referenced script cannot restart or stop the gateway".
Hit 2026-08-05 (Esther): a "loud restart warning" banner did this; the guard blocked
even `bash -n` on the file.

**Fix pattern — make the literal unnecessary; never obfuscate it.** The guard's own
block message already prints the exact command for the operator, so a script never
needs to reproduce it:

```bash
# No literal, no split — name the remedy instead of printing the command:
warn "enforcement updated — the RUNNING gateway still holds the old module; the host operator must restart it"
```

**Documentation is NOT the same case.** A Markdown doc cannot execute anything, so the
guard's concern does not apply: this file, `AGENTS.md` and `docs/design/*.md` state the
command plainly (`hermes gateway restart`) and commit, push and read cleanly. Do not mangle prose to
satisfy a scanner that was never going to fire on it.

Verify before shipping ANY script that mentions the gateway restart verb:

```bash
# Must print NONE (code + comments):
grep -n -iE "hermes[[:space:]]+gateway[[:space:]]+(restart|stop)" <script>
# Then run the script through the terminal once — the guard is the judge.
```

Also check `install-gateway-cron-timeout.sh`-style scripts that warn about restart
requirements — the same rule applies. The regex branches: a gateway restart/stop verb,
`launchctl ... hermes-gateway`, `systemctl ... hermes-gateway`,
`pkill ... hermes ... gateway`.

## Pitfall 13: A peer's deploy holds the mutex — stand down, don't fight it

`fleet-update.sh` guards itself with a mutex and prints
`fleet-update mutex held: another deploy is running (~/.steadfaste-fleet/state/fleet-update.lock)`
then exits non-zero, followed by `relock ran on a FAILED exit (rc=1) — enforcement files
re-secured` (the fail-safe doing its job, not a second fault). The lock FILE's mtime is useless
evidence — it can be days old while a live holder exists. Read the process tree instead:

```bash
ps -eo pid,ppid,lstart,args | grep -E 'fleet-update|fleet-dogfood' | grep -v grep
```

**An EMPTY process tree does NOT prove a peer holds it — it proves VERSION SKEW.**
`fcntl.flock` self-releases on process exit, so a persistent "held" with no holder in
`ps`/`pgrep` is a CALLER bug, not a stale lock: the deployed mutex helper and the repo
script disagree on the inner-run env var (`FLEET_UPDATE_INNER` vs `CORTEX_UPDATE_INNER` (STALE — pre-rename spelling))
after the CORTEX_*→FLEET_* rename, so the guard's own child re-enters the mutex and
contends with its parent. Probe the lock as free (open + `flock(LOCK_EX|LOCK_NB)` →
`ACQUIRED`) and grep the two `UPDATE_INNER` names before assuming a peer — see Pitfall 30.

A `fleet-dogfood.sh --force` parent means a peer session is running pull → deploy → doctor →
verify on the SAME tree: it deploys exactly what you would, so wait for it and read its log
(its scratch dir, e.g. `~/.hermes/cache/scratch/<tag>/dogfood*.txt`) rather than queueing your own
run.

- **One deploy per host — and do not QUEUE a fresh deploy right after a commit while a prior
  run is still draining.** Firing `fleet-update.sh` again right after each commit (a common reflex
  in a multi-commit fix session) bounces every run after the first off the mutex: the log reads
  `fleet-update mutex held: another deploy is running` then
  `relock ran on a FAILED exit (rc=1) — enforcement files re-secured`, and `EXIT=1` leans on the
  relock line as if it were a second fault. That runner did nothing (the mutex is held, not a
  FAIL) and the trailing `relock … re-secured` is the fail-safe doing its job — re-securing
  enforcement is a GOOD outcome, not a failure marker to chase. Wait for the background run's
  notification or poll `ps` until `fleet-update` procs == 0 AND read the doctor's own
  `Overall:` line before firing the next; a clean exit-0 run that actually copied the files you
  committed supersedes the bounced ones.
- **Never kill it, retry in a loop, or route around the mutex:
  interleaved unlock/relock cycles are how enforcement files end up WRITABLE.**
- **Verify the peer's deploy instead of re-running yours** — doctor reads `Deploy sync — deployed
  commit matches HEAD`. Your own source edits then show as
  `Checksum: <file> — MD5 mismatch … Run: fleet-update.sh to resync`: those FAILs are the pending
  resync for YOUR uncommitted work, not a defect you introduced.
- **Do not commit into a tree a peer is mid-cycle in.** Its close window is `base..HEAD`, so your
  commit lands in its review range as scope drift; commit once it has landed.

## Pitfall 30: "mutex held" / "Operation not permitted" with no holder is VERSION SKEW, not a peer or a stuck flag

A deploy that reports `fleet-update mutex held` but shows NO holder (`ps`/`pgrep` empty,
lock freshly flockable) — or that fails `cp: ... Operation not permitted` on an enforcement
file its own unlock step just "cleared" — is almost always the DEPLOYED helper disagreeing
with the REPO script after the CORTEX_* → FLEET_* rename, not a real concurrent deploy and
not a genuinely stuck `uchg`.

The deploy script prefers the DEPLOYED helper copies when it resolves them. When the repo
moved ahead (a dogfood/skew state), the deployed helper is stale and the pair disagrees on
a name, in two distinct shapes:

- **Env-var name (`FLEET_UPDATE_INNER` vs `CORTEX_UPDATE_INNER` (STALE — pre-rename spelling)).** The repo script's mutex
  block checks `${FLEET_UPDATE_INNER}`; a stale deployed `fleet-update-mutex.py` sets
  `CORTEX_UPDATE_INNER` (STALE — pre-rename spelling) in its child's env. The guard acquires the flock, spawns its child
  with the OLD name, the child (new script) re-enters the mutex and contends with its parent
  → `mutex held` instantly, on a fresh lock, no external holder.
  **Fix:** sync the deployed helper to the repo copy (`cp <repo>/ops/scripts/lib/fleet-update-mutex.py
  <deploy>/scripts/lib/fleet-update-mutex.py`), re-run.
- **Sanctioned token (`--fleet-update` vs `--cortex-update`).** The enforcer step calls the
  BARE `hermes-plugin-lock unlock --fleet-update`; PATH resolves a stale system
  `/usr/local/bin/hermes-plugin-lock` that still accepts only `--cortex-update`, so the
  unlock is REFUSED (audit-logged), the `uchg` flag never clears, and `cp` fails
  `Operation not permitted` even though perms look right. The top-of-deploy unlock "worked"
  only because it used the newer deployed helper by absolute path — the step's use of the
  bare name is the divergence.
  **Fix:** replace the system helper once (`sudo chflags nouchg
  /usr/local/bin/hermes-plugin-lock && sudo cp <repo>/ops/install/deploy/nginx/hermes-plugin-lock
  /usr/local/bin/hermes-plugin-lock && sudo chmod 755 ...`), re-run; self-update then keeps
  it current via the sudoers NOPASSWD entry.

**Diagnose before concluding a stuck lock or immutable flag:** the lock is an advisory
`fcntl.flock` — probe it directly (any python-capable route; the lock file is host live-state,
editable with no repo lock): open + `flock(LOCK_EX|LOCK_NB)` → `ACQUIRED` proves false
contention. Then `grep -n 'UPDATE_INNER'` on `ops/scripts/fleet-update.sh` AND the deployed
`scripts/lib/fleet-update-mutex.py`, and `grep -nE 'fleet-update|cortex-update'` on the repo
helper AND `/usr/local/bin/hermes-plugin-lock` — a name mismatch on either pair IS the root
cause.

**Root-cause the code, not the instance:** the enforcer and system-script steps must call the
deployed helper by ABSOLUTE path (`${FLEET_DEPLOY_HOME}/scripts/hermes-plugin-lock`), which the
deploy keeps current, instead of the bare name that PATH can resolve to a stale system copy;
and the mutex-helper preference should favor the repo copy under dogfood.

## Pitfall 19: A `git pull --rebase --autostash` that hits the terminal timeout may have FINISHED — and can leave a conflicted autostash

The foreground terminal tool kills a command at its timeout (180s) and returns exit
124, but the pull itself may already have completed — a timed-out pull is not
necessarily a failed one.

**A pull whose output is PIPE-SWALLOWED can hang silently on a swallowed prompt —
run pulls without a pipe and with `GIT_TERMINAL_PROMPT=0`.** `git pull --rebase 2>&1 |
tail -3` prints nothing for minutes when git is blocked on an interactive prompt
(a credential prompt, an autostash-pop conflict awaiting input) — the pipe hides the
prompt AND the answer channel, so the process never advances and `tail` never flushes.
Kill it and re-run UNPIPED with `GIT_TERMINAL_PROMPT=0` (fail fast instead of asking);
the pull then either completes or prints the real blocker immediately. Expect the
first hung run to have ALREADY completed the fetch+rebase before stalling, so the
re-run often answers "Already up to date." Also expect one `stash@{N}: autostash`
entry PER autostash pull on a dirty tree ("Autostash exists; creating a new stash
entry") — drop the stale ones and resolve the regenerable artifact to HEAD's version
(`git checkout HEAD -- <pipeline-generated-file>`), never pop a stash that conflicts
with the committed truth. Do NOT explain a slow pull as "the post-merge deploy is still
draining": a rebase-based pull runs no deploy hook at all (see the rebase note above), so a
pull that hangs is hanging in the REBASE — a big range, a conflict, a held lock — and the
deploy is a separate step you have not reached yet.
Before re-pulling or diagnosing: `git log --oneline -1` (did HEAD advance to
origin/main?), `git status -sb` (in sync?), `ps -eo pid,etime,args | grep
fleet-update` (is the deploy still running?). If HEAD == origin/main and the deploy
finished (doctor Deploy sync ✅, changed deploy-map files byte-identical), the pull
is DONE — a re-pull is harmless but pointless, and the run already deployed.

**A foreground timeout does not only kill the command — it can WEDGE the whole
foreground terminal backend.** After a ~120s `git pull` timed out, EVERY
subsequent foreground command (`date`, `echo ok`, `ps`, `git status`) returned exit
130 "Command interrupted", even bare read primitives that needed no lock and no
script. This is not the command at fault and is not Pitfall 19's "check with a
working terminal" situation — the terminal itself is not taking calls. Recover by
switching the MECHANISM, once:

1. Run the next probe with `terminal(background=true)` — a background
   `echo probe; git status --porcelain` returned clean even while every foreground
   call was 130. Poll it with `process_manage(action='poll')`. That one background
   success unblocked the session.
2. Meanwhile, if the pull's verdict matters and you cannot rely on the terminal,
   verify state READ-ONLY and WITHOUT a terminal: `read_file` on
   `.git/refs/heads/main` and `.git/FETCH_HEAD` (does HEAD==origin? the pull
   fast-forwards both), `read_file` on `~/.steadfaste-fleet/state/update-commit`
   and `state/last-update.json` (did the post-merge deploy complete?) — the deploy
   writes `"before": <sha>, "after": <sha>` and the state files pin the sha
   exactly. This session those reads proved the 120s-timed-out pull had already
   fast-forwarded AND deployed; the "timeout" was only the hook still draining, and
   the wedged terminal was the only real anomaly.
3. Only if the background probe ALSO refuses should you treat the session's
   terminal as genuinely dead. A single `background=true` success means the
   foreground backend was wedged and is now recoverable — subsequent foreground
   commands returned clean.

**The real trap is the autostash.** A timed-out `--autostash` pull can leave BOTH a
stale `stash@{0}: autostash` AND a `UU <path>` unmerged entry, which then surface on
the NEXT commit as "Your local changes are stashed, however applying them resulted in
conflicts" while the commit itself still succeeds. Recovery: resolve the UU to the
committed truth (`git checkout HEAD -- <path>`), verify the committed blob carries
the content you intended (`git show HEAD:<path> | grep <marker>`), then drop the
superseded stash (`git stash drop`) — never `git stash pop` a stash that conflicts
with the commit you just made, and never `reset --hard` over work you cannot account
for.

**The variant that looks like data loss: the autostash is DROPPED, not left conflicted.**
A timed-out pull can fast-forward the branch, drop the stash entry, and leave your
uncommitted edits with NO `stash@{0}` and NO `UU` — `git stash list` empty, working tree
clean, edits seemingly gone. They are not lost: the autostash commit is a dangling object.
Recover before rebuilding:

```bash
git fsck --lost-found | grep 'dangling commit'    # one of these is your autostash
# identify it by the reflog subject / parent — it reads "On main: autostash",
# parent = your PRE-pull HEAD:
git show --stat <dangling-sha> | head            # confirm it carries YOUR files
# re-apply onto the present HEAD (3way tolerates unrelated origin changes):
git diff <pre-pull-sha> <dangling-sha> -- <your-files> > /tmp/recover.patch
git apply --3way /tmp/recover.patch              # or git apply --check first
# verify the exact markers are back on disk, then commit normally; drop the stale
# refs/stash if a leftover stash entry names the same sha.
```

A `git apply --3way` that errors `No valid patches in input` means the blob objects for
three-way aren't reachable — fall back to a plain `git diff | git apply` (no 3way) from a
clear base. Always verify with `grep <marker>` that the recovered edits are actually on
disk before re-committing; a dangling commit picked by the WRONG `--lost-found` hit is work
you did not mean to restore, so confirm the file list matches your change, not just that a
commit exists.

## Pitfall 2: `blocked_ips.add` conflicts on every pull

`ops/install/deploy/nginx/blocked_ips.add` is auto-generated by the threat-pipeline cron on BOTH local and origin, so it conflicts on nearly every `git pull`. The file is machine-generated — always take theirs:

```bash
git checkout --theirs ops/install/deploy/nginx/blocked_ips.add
git add ops/install/deploy/nginx/blocked_ips.add
GIT_EDITOR="true" git rebase --continue
```

## Pitfall 3: Local branch runs ahead of origin with pipeline auto-commits

After pulls, local `main` typically carries `auto: block N suspect IPs [pipeline]` commits ahead of origin. This is normal — the threat-pipeline pushes its own commits. During "pull latest" do NOT push them. The doctor's `⚠️ Repo sync` warning reflects this; it's benign.

## Pitfall 26: A RENAME leaves the old deployed files behind as `Stale deploy` orphans

When a CLI/script is renamed, the deploy map gains a `register()` for the NEW name
and drops the old one — but `fleet-update.sh` only deploys what is registered; it
does NOT remove a previously-deployed file whose `register()` line is gone unless the
`clean_stale_deploys()` pass recognises it. The result is the doctor reporting both
the new tool ✅ AND `⚠️  Stale deploy: scripts/<old-name>.py`, permanently, on every
doctor run. Nothing is broken — the new tool works — but the warning is real and the
file is dead weight that confuses the next reader into thinking the old tool exists.

**Measured case (2026-11-06):** the `hc` CLI was renamed to `fleet` in commit
`aa2de1ee` on 2026-11-06 (`ops/scripts/hc/hc.py` → `ops/scripts/fleet/fleet.py`). The deploy map
registered `ops/scripts/fleet/fleet.py` + `harness.py` (and a `bin/hc`
transition-compat ALIAS until 2026-11-12, when the alias was removed — migration
complete), so `scripts/fleet.py` + `scripts/fleet-harness.py` deployed
correctly. But the OLD `scripts/hc.py` and `scripts/hc-harness.py` (dated 2026-11-06) stayed on disk forever, flagged `⚠️  Stale deploy: scripts/hc.py` / `scripts/hc-harness.py`.

**Diagnose it — distinguish a true rename-orphan from a still-live file:**

```bash
# 1. Is the file still produced by the repo? (SOURCE header names its repo path)
head -3 ~/.steadfaste-fleet/scripts/<old>.py       # a SOURCE: header with a GONE repo path = orphan

# 2. Is its repo source still tracked at that path?
git -C ~/steadfaste-fleet ls-files 'ops/scripts/<old>/<old>.py'   # empty = the source moved/vanished

# 3. Is the OLD name still registered anywhere in the deploy map?
grep -c '<old>\.py' ~/steadfaste-fleet/ops/scripts/fleet-update.sh   # 0 = not registered = orphan

# 4. Does anything LIVE still call the old name, or exec it?
#    Match the BASENAME with ANY extension — a sweep renames .sh installers and
#    extension-less tools beside .py modules, and a '<old>\.py'-only grep reports
#    "no references" for the non-.py orphans (a false safe). Exclude the stale
#    file's own path from the results; the remaining hits are docs/comments/self-refs.
grep -rlnE '<old>([._-]|$)' ~/.steadfaste-fleet/scripts/ ~/.hermes/skills/ ~/steadfaste-fleet/skills/ \
  | grep -vE "/<old>(\.[a-z]+)?$"   # after excluding the stale file itself: docs/comments only => safe
```

**A transition-compat ALIAS was kept during migration, then REMOVED when done (2026-11-12).**
In the `hc`→`fleet` case `scripts/hc` (no `.py`) was a small bash alias that
`exec`s `scripts/fleet`; it was REGISTERED (`register "ops/scripts/fleet/bin/hc"`)
so old invocations kept working while hosts migrated. The migration is complete —
the alias and its register line are deleted, and a leftover `scripts/hc` on a host
is a straggler to remove (see the straggler checklist in `fleet-local-dir-rename.md`),
not an alias to keep. The orphans were the `.py` files the alias did not use.

**Remove it** (the doctor's own `Remove: rm …` line is the sanctioned action):

```bash
rm -f ~/.steadfaste-fleet/scripts/<old>.py ~/.steadfaste-fleet/scripts/<old>-harness.py
python3 ~/steadfaste-fleet/ops/scripts/manage/fleet-doctor.py --quiet | grep 'Stale deploy'  # must be empty
```

**A RETIRED script is the same class as a renamed one** — when the repo DELETES a tool
(an upstream `chore(...): retire …` commit), the deployed copy becomes a `Stale deploy`
orphan flagged on the next doctor run, and the same triple check applies (SOURCE header
points at a gone repo path → source not tracked → not in the deploy map → no live callers)
before `rm`. Remove it, exactly like a rename-orphan — do NOT `--disposition` it: a retired
tool's old copy is genuinely dead, and dispositioning it hides the debt. A pull that brought
the retire commit in flags it on the same deploy; clear it in that cycle.

Do NOT `--disposition "Stale deploy: …"` a rename-orphan — a disposition is for a
file that legitimately stays (installed by a kit, host-owned); a renamed tool's old
copy is genuinely dead and dispositioning it just hides the debt. **Fix the sweep, not
the instance:** if you renamed one script, grep the deploy map for sibling renames in
the same sweep (`git log --oneline --diff-filter=R -20`), because each rename leaves
its own orphan.

## Pitfall 28: A rename sweep needs TWO deploys — the post-merge hook runs the OLD updater

A pull whose range is a big rename/migration sweep (e.g. the cortex→fleet sweep)
leaves the host half-resynced after the first deploy: the post-merge hook fires the
PRE-PULL deployed updater, which copies files using the old deploy map, so the new names
land but the host-side sweep steps (cron manifest renames, stale systemd unit removal,
MCP re-wiring, plugin content/checksum) never run. The doctor then FAILs exactly on that
cluster — `Crons missing`, `Cron manifest drift (<old-name>*)`, `Systemd stale units`,
`Plugin content`, `MCP wiring (agent-bus)`, `Checksum: Governance plugin …` — each
carrying `REQUIRED: Run: fleet-update.sh to resync`.

The doctor's own remedy is the answer: run the sanctioned
`bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh` a SECOND time. The second run
executes the freshly-deployed updater (new deploy map) and completes the sweep in one
pass. Do not hand-fix the deploy-map items first — re-run and let the fresh updater clear
cron-manifest drift, plugin content, checksum, and deploy-sync in one pass. But the
second run does NOT fix every fail: **live host references to a renamed runner survive
any number of deploys and must be repaired directly** (measured: after the cortex→fleet
sweep, `Systemd stale units` + `MCP wiring (agent-bus)` were still failing after run
two).

- `Systemd stale units` — every `fleet-bridge-*.service` ExecStart'd the renamed
  `fleet-bus-bridge-run.py`, so each bridge tick failed instantly. The bridge
  generator (`fleet-bus-bridge-generate.py`) cannot regenerate these by design:
  migrated bridge-owned jobs are REMOVED from jobs.json, and the generator only emits
  units for jobs still listed there. Patch the live unit files, reload, reset-failed:
  `sed -i 's|fleet-bus-bridge-run\.py|fleet-bus-bridge-run.py|g' ~/.config/systemd/user/fleet-bridge-*.service`
  … then `systemctl --user daemon-reload && systemctl --user reset-failed`. Also fix
  any `--script` arg renamed beside the runner (e.g. `fleet-bus-failover-watchdog.py`
  → `fleet-bus-failover-watchdog.py`). Verify 0 failed units with
  `systemctl --user list-units --state=failed`.
- `MCP wiring (<server>)` — `~/.hermes/config.yaml` still names the old runner path
  for each MCP server whose script was renamed. Re-register the failing one:
  `hermes mcp remove <s> && hermes mcp add <s> --command <venv-python> --args <new-mcp-script>`.

**`hermes mcp add` is INTERACTIVE — a cancelled enable prompt rolls the whole add
back.** After tool discovery it asks `Enable all N tools? [Y/n/select]`; answered
non-interactively it is refused and the server does NOT land in config (verified:
absent from `hermes mcp list` after a cancelled run). Drive the prompt from a PTY
(`terminal(background=true, pty=true)` + `process_manage(action='submit', data='Y')`),
then confirm with `hermes mcp list`. Newly added tools appear only in a NEW session or
after `/reload-mcp`.

A deploy log whose only sour line is
`consolidate-env.sh FAILED: … is a symlink to <old-path>/.env … refusing to touch` is a
transition-window artifact, not a deploy bug: the check fails CLOSED to protect a
host-owned config pointer, and the trailing `relock ran on a FAILED exit (rc=1)` is the
fail-safe re-securing enforcement, not a second fault. The `.env` symlink still resolves
through the transition link; leave it alone and let the doctor's `Overall:` line be the
arbiter.

## Pitfall 32: A REAL-FILE `.env` at the deploy root breaks consolidate-env — the sanctioned shape is a symlink to the repo canonical

`fleet-update.sh`'s consolidate-env step FAILS CLOSED when `~/.steadfaste-fleet/.env` is a
REAL FILE, printing `<deploy>/.env is a real file (not a symlink) — refuse to replace unowned data`
and exiting 1 (the trailing `relock ran on a FAILED exit (rc=1)` is the fail-safe
re-securing enforcement, not a second fault). The sanctioned shape is
`~/.steadfaste-fleet/.env -> ~/steadfaste-fleet/.env` (deployed → repo canonical). The
real-file shape appears when a session writes the DEPLOYED copy in place — easy to do,
because the model/reviewer env knobs (`ADVERSARIAL_REVIEW_BACKEND`, `CLAUDE_REVIEWER_MODEL`,
…) live in `.env` and "edit both `.env` files" is the reflexive pattern. Edits belong in
the REPO canonical only; the deployed copy must stay a pointer.

**Fix — convert, don't recreate (GATED on content match):**

```bash
# Run as a FUNCTION so the failure path can `return` without killing the
# caller's shell. Only fires on the real-file shape it documents.
convert_env_to_symlink() {   # run from the repo root; fail-closed on divergence
  local deploy_env="$HOME/.steadfaste-fleet/.env" repo_env="$HOME/steadfaste-fleet/.env"
  [[ -f "$deploy_env" && ! -L "$deploy_env" ]] || { echo "not a real-file .env (already a symlink or absent)"; return 0; }
  # Gate the conversion: only when the deployed copy is a strict duplicate of the
  # repo canonical may it be replaced by a pointer. If they differ, the deployed
  # copy carries edits that would be LOST — merge them into the repo canonical
  # FIRST, then re-run this function.
  if cmp -s "$deploy_env" "$repo_env"; then
    echo IDENTICAL                                # content matches — safe to relink
    sha256sum "$deploy_env" "$repo_env"           # record for the report
    # Chain every step: the backup is the recovery point, so a failed cp must
    # STOP before rm/ln — never delete the only copy of divergent data.
    cp -a "$deploy_env" "$deploy_env.bak-$(date +%Y%m%d%H%M%S)" || { echo "BACKUP FAILED — aborting conversion"; return 1; }
    rm "$deploy_env" || { echo "RM FAILED — aborting conversion"; return 1; }
    ln -s "$repo_env" "$deploy_env" || { echo "LINK FAILED — deploy .env missing, restore from backup"; return 1; }
    # then re-run the sanctioned deploy; the consolidate-env guard passes
  else
    echo "DIFFERENT — merge deployed-only keys into the repo canonical first. Key names only (never print .env values):"
    diff <(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z0-9_]+)=.*/\2/p' "$deploy_env" | sort -u) \
         <(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z0-9_]+)=.*/\2/p' "$repo_env" | sort -u) || true
    return 1   # never relink over a diverged deployed copy
  fi
}
```

The conversion's backup adds to `Env backup sprawl` — settle it with the doctor's own
instruction: keep ONE recovery point and delete the rest, but PROVE nothing is lost first.
For each copy list its KEY NAMES only and diff against the live `.env`
(`sed -nE 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z0-9_]+)=.*/\2/p' <file> | sort -u`
— the pattern also catches `export KEY=...` and indented lines, so a
deployed-only key in those shapes is not silently invisible), then confirm any key unique to a
copy has no live reader (`grep -rn <KEY>` across the repo — a key that is commented out in
the live file has no reader). Record the survivors' sha256, keep the newest, delete the rest.

## Pitfall 12: A host BEHIND origin is silent, and the drift audit certifies it clean

The opposite direction is NOT benign and nothing shouts about it. A host tens of
commits behind `origin/main` looks healthy: its deployed tree matches its own stale
repo, so `agent-deploy-drift-audit.py` prints nothing. **The audit compares DEPLOYED vs
the LOCAL repo — it has no view of origin**, so a stale-but-consistent host passes as
clean. The doctor's `Repo sync` ⚠️ is the only warning, and a warning is not an alert.
Never read a silent drift audit as "this host is current".

**Measure it (report-only, changes nothing):**

```bash
python3 ~/steadfaste-fleet/ops/scripts/manage/git-main-sync.sh --check   # branch + behind/ahead
# or, equivalently:  git fetch origin && git rev-list --count HEAD..origin/main
```

The `git fetch …` equivalent is NOT lock-free — `fetch` mutates `.git/FETCH_HEAD`, so the
enforcer refuses the compound outside a governance lock (measured 2026-12-01:
`git fetch origin && git rev-list --left-right --count HEAD...origin/main` → GOVERNANCE LOCK
REQUIRED). Run the behind/ahead count after `begin_change` inside the update cycle, or use
`git-main-sync.sh --check` as the sanctioned read.

**Check the AUTOMATIC UPDATER before blaming the repo.** Hosts pull on a schedule, not
continuously, so a paused job stops all pulls and deploys with no error anywhere:
`~/.hermes/cron/jobs.json` → the managed `agent-hermes-update` job (`install-crons.sh`
creates it ENABLED, `23 22 * * *`) carrying `"enabled": false, "state": "paused"`.
A paused cron still counts as "Crons registered" ✅ in the doctor, so read the job's
state, not the checklist. When the updater is paused, a host is only as current as the
last UPDATE_REQUEST dispatched to it — so after a run of pushes the whole fleet drifts.

**Remediation depends on the ahead count** — classify first:

- `behind > 0, ahead == 0` → fast-forward. `fleet exec <agent> git-main-sync.sh`; its
  post-merge hook re-runs `fleet-update.sh`, so the stale DEPLOYED tree is repaired in
  the same pass (verified: 53 behind → `0 behind, 0 ahead`, drift audit 31 items → exit 0).
- `ahead > 0` → DIVERGENT: a pull is a merge, and the local commits may be someone's
  work in progress. Do not pull reflexively; escalate with the exact commands.

**Fix the gap, don't just clear the host:** either re-enable the scheduled updater or
make a post-push fleet dispatch mandatory AND add a behind-origin signal to the drift
audit — otherwise the audit keeps certifying stale hosts as clean.

## Pitfall 4: fleet-update cleans stale governance locks

`fleet-update.sh` runs a stale-lock cleanup at the end — it removes `.governance-*.json` locks whose heartbeat exceeded TTL (>1h) plus legacy v1 locks (no `session_id`). A **fresh** session-scoped v2 lock survives a deploy (macOS: before 2026-08-10 the GNU-only `date -d` + `|| echo 0` fallback deleted EVERY lock on every deploy; now portable python3 + fail-safe skip). If your lock is gone after a deploy:
1. Re-acquire: `begin_change()`
2. Score all PENDING cycles: `cycle_query` → `feedback_accept`
3. `end_change()`

Otherwise the doctor FAILs on "PENDING cycles". Note the lock file path reuses the same session ID; the DB cycle is the source of truth.

## Pitfall 5: Don't over-fix — follow the repo

Doctor warnings that are NOT failures: `SOUL.md reverse drift` (agent profile differs from template — expected), `Skill drift` (a deployed skill carries content the repo lacks) is a STRANDED LESSON, not a warning to wave through: `fleet-update.sh` ends by telling you to copy those changes back and ships no tool to do it, and until they land the fleet never gets the lesson. Resolve it — see "When the update reports stranded deployed-only skills" below. When the user says "DO NOT UPDATE SOURCE", accept warnings as-is and leave repo files untouched. Only ❌ failures (PENDING cycles, missing governance deploy, hook drift) require action.

## Pitfall 6: Stash before pull if you hold uncommitted orchestrator-only edits

Non-orchestrators cannot commit to `ops/install/` etc. (pre-commit hook blocks). If you made such an edit, stash it before pulling, and let the orchestrator land the upstream fix:
```bash
git stash push -m "desc" -- <path>
git pull --rebase origin main
# check if upstream fixed it; if so drop the stash: git stash drop
```

**When one change spans committable AND orchestrator-only paths, commit the subset by pathspec — never the whole change.** The pre-commit deny-list is finer-grained than the broad `docs/orchestrator-only-paths.txt` prefixes imply: on a worker host `tests/`, `mcp-servers/`, `docs/`, `skills/`, and `ops/scripts/manage/` CAN be committed, while `ops/scripts/install/` and `ops/scripts/orch-bus/` are blocked (measured: the same session committed a test file and an MCP server file but the pre-commit hook refused `install-orch-crons.sh` and `adversarial-review.py` with "Send a bus message to Moses/Esther"). Do NOT revert the whole change because one path is blocked:
1. `git add` the committable files; `git commit --only -F <msg> -- <committable paths>` (pathspec-scoped — a bare amend or bare commit is refused).
2. Save the blocked files' diffs: `git diff -- <blocked paths> > ~/.hermes/cache/scratch/orchestrator-<name>.diff`, then `git checkout -- <blocked paths>` so the tree stays clean.
3. Message the orchestrator naming the diff paths + why (include the CI-failure urgency if a committed test asserts the OLD canonical — see llm-cost-optimization's "test that asserts the CANONICAL by LITERAL" pitfall).
4. `git push` the committable subset now; do not wait for the orchestrator.

**After a `git pull --rebase`, a commit you made locally can be DROPPED as "patch contents already upstream"** — a peer (or a peer's rebase) landed the identical change while you worked, so your local commit is redundant, not lost. The rebase prints `dropping <sha> <subject> -- patch contents already upstream` and leaves HEAD == origin/main with a clean tree. Verify with `git rev-parse --short HEAD origin/main` (equal) and `git status --short` (empty), then do NOT re-commit and do NOT push — there is nothing of yours left to ship. If the message appears but HEAD != origin, a merge/rebase is still in flight or a different commit is involved; check `git log --oneline -6` before concluding.

## Pitfall 7: Analytics-endpoint config bugs look like perf problems

A non-empty-but-bogus telemetry host (e.g. `POSTHOG_HOST: "http://127.0.0.1:1"` in a compose env block) still initializes the analytics client; each flush + retry throws a network error, and the retry storm pins the container at 100%+ CPU — amplifying even minor request-validation errors into sustained burn. Symptom: `docker stats` shows a web container at ~102% CPU with `PostHogFetchNetworkError` flooding logs.

**Fix:** empty string, not a bogus host (`POSTHOG_HOST: ""`) — the client is never initialized. Then recreate containers; `docker compose restart` does NOT re-read env vars. This was the root cause of a full-core Langfuse web spin on 2026-07-31; see the reference trace.

## Pitfall 10: Terminal guard blocks `python3 -c` with large paths — use execute_code / script files

The terminal tool's gateway-lifecycle guard (`~/.hermes/hermes-agent/cron/lifecycle_guard.py`)
hard-blocks commands that look like they restart the gateway. Its tokenizer
splits multi-line commands on newlines before parsing quotes, so a
`python3 -c "..."` payload with embedded newlines has interior lines parsed as
standalone shell segments — a path literal inside the payload (e.g.
`sqlite3.connect('/home/user/.steadfaste-fleet/data/loop-governance.db')`) becomes
a "referenced script". Reading a >1MB file (loop-governance.db is ~33MB)
fails closed as "unsafe", and the whole command is blocked with a bogus
**"Blocked: command or referenced script cannot restart or stop the gateway"**
error — even though no gateway command was involved.

**Symptom:** plain sqlite/read-only `python3 -c` queries of
`~/.steadfaste-fleet/data/*.db` (or any >1MB file) get blocked with the
gateway-restart error.

**Workaround (do NOT patch hermes-agent — user rule; upstream AGENTS.md also
rejects "plugins that touch core files"):**
1. **Preferred:** run the query via the `execute_code` tool (runs Python
   directly, no shell-string parsing — guard never sees it), or
2. Run it from a script file: `python3 /tmp/query.py` instead of
   `python3 -c`/heredoc — the guard only trips on the inline form with
   embedded paths.

This is a known upstream false positive; if it ever gets fixed upstream it
will land via `hermes update`, not a local patch.

## When the update reports stranded deployed-only skills

`fleet-update.sh` ends with **"Copy the deployed changes to the repo source first,
then commit"** for every file the drift detector calls STRANDED: a deployed skill
whose content appears in neither the repo working tree nor any committed revision — a
lesson written on this host that the deploy's guardrail refuses to overwrite. The
update prints the instruction and ships no tool for it, so the reconciliation is the
next step of the same job.

**The deploy may have ALREADY auto-committed the backport — check `git log` and `git status`
before hand-running the reconcile.** When the deploy's own reconcile step lands (measured:
a drift-resolution deploy left a fresh `auto: reconcile skill-drift strands (skills=1)
[pipeline]` commit under the session's FLEET-Session tag, with the repo tree CLEAN and
the doctor's `Skill drift` row back to ✅ — record: commit 053c0ae1, 2026-12-08
10:00:03+0900, `FLEET-Session: 20261204_183857_4e5f4fdb`), re-running `reconcile-stranded-skills.py` is a
no-op on an already-converged tree — and committing again would duplicate the landing.
The correct action is: read the auto-commit's diff (`git show --stat`), verify the
backport carried the expected content AND the expected file (the parity capture rides the
same commit), confirm repo == deployed byte-identical, then push the auto-commit as the
cycle's deliverable. Only when `git log` shows NO such commit should you run the manual
reconcile steps below.

```bash
python3 ops/scripts/manage/check-skill-drift-parity.py        # detector: stranded list + verdict
python3 ops/scripts/manage/reconcile-stranded-skills.py       # report by default
python3 ops/scripts/manage/reconcile-stranded-skills.py --apply   # copies the SAFE class only
```

1. **Detector** — exit FAIL with a stranded list means work to do; it also writes
   `docs/evidence/skill-drift-parity.txt`.
2. **Reconcile tool (report first)** — diffs each deployed copy against its repo
   counterpart and splits them: a PURE SUPERSET (nothing dropped) is safe to apply; a
   copy that also DROPS lines is printed with those lines and never applied silently.
3. **Decide by CONTENT, never mtime.** Read every dropped line. A drop that is a
   fragment of a sentence the same section rewrites in place is superseded; a drop of a
   whole lesson means the deployed copy LOST it — keep the repo side and merge the
   additions by hand.
4. `--apply`, then commit by pathspec, deploy, and re-run the detector: it should read
   `0 stranded / … in sync / Verdict: PASS`.
5. Exit codes are a three-way outcome, not a boolean: `0` nothing stranded · `1` work
   left (review or missing) · `3` **could not verify** — the detector itself failed to
   run, so never read it as a clean tree.

**A deployed→repo superset backport needs NO second deploy — commit the applied
copy and push only.** After `--apply`, repo == deployed (the content came FROM the
deployed tree), so another `fleet-update.sh` re-copies identical bytes and is a
5–8 min no-op. In step 4's "then commit by pathspec, deploy", the deploy is only
needed when you CREATED content in the repo that the deployed tree lacks. For the
superset class, verify byte-identical both sides (`sha256sum` — the SKILL.md is
headerless, so `diff` alone is enough), then commit + push; a doctor `Deploy sync
✅`/`Skill drift ✅` confirms the committed copy already matches the deployed one.

**Pushing a `skills/` backport trips the adversarial push gate — settle it BEFORE
`git push`, not after.** The pre-push gate blocks any push whose range touches
`skills/` until `adversarial-verifier` is loaded AND the gate has run on the
changed file. Do both up front so the push is not refused after a clean commit:

```bash
skill_view(name='adversarial-verifier')
# then, with the fleet venv python:
$PY ~/.steadfaste-fleet/scripts/adversarial-verify.py \
    --file skills/<cat>/<name>/SKILL.md --level A2 --gate
# a SKILL.md is markdown — expect 0 findings, GATE_PASSED, rc=0
```

**The adversarial gate also fires at COMMIT time on a `skills/`/`ops/scripts/` path
touching a reconciler backport — load the verifier and run the gate BEFORE the
commit, not only before the push.** The enforcer blocks `git commit` of those paths
with `ADVERSARIAL VERIFICATION REQUIRED` until the skill is loaded and the gate has
run on the changed file. A backport commit therefore needs the same two-step the
push does; a SKILL.md is markdown, so expect GATE_PASSED / 0 findings on the first
run.

**Commit the reconciler backport with the pathspec form directly — do not `git add`
then bare-`git commit`.** This repo's shared-index guard refuses a bare `git commit`
(`BARE COMMIT REFUSED — it would commit whatever is staged`) because several agents
share one index; the pathspec form stages only your files:

```bash
git commit -m "<msg>" -- skills/<cat>/<name>/SKILL.md docs/evidence/skill-drift-parity.txt
```

**"Needs no prior `git add`" is only true for TRACKED files.** The pathspec form
refuses a NEW (untracked) path with `pathspec '<path>' did not match any file(s)
known to git` — a never-committed reference file must be `git add`ed FIRST, then the
same pathspec commit works (measured 2026-12-01: the three never-committed
reference backports failed the bare pathspec commit until staged). If you already
`git add`ed EVERYTHING, `git reset` first to unstage before the pathspec commit.

**Recover it inside the cycle you are already in — but only if that cycle's task
description NAMES the paths.** The doctor's own remedy line calls the recovery "its OWN
governed change, not part of the update cycle", while this section's opening instruction
is that it is "the next step of the same job". They reconcile on the DESCRIPTION, not on
the cycle boundary: a close gate reads the range's file list against the task
description, so a backport committed under a description that never mentions `skills/`
reads as scope drift, while the same commit under a description that already says
"commit any reconciler drift the update surfaces" is in scope. So either widen the
description when you open the pull-latest cycle, or land the backport in a second cycle
whose description names it. Do not defer it either way: a pure superset backport is
safe, lossless and cheap, and deferring a drift you could have fixed is
documenting-and-passing.

**The drift-parity artifact goes STALE between deploys — `--check` answering "STALE
artifact - regenerate" is the normal state, not a failure.** The committed
`docs/evidence/skill-drift-parity.txt` capture routinely disagrees with the live tree (the
lesson pipeline rewrites deployed copies continuously), so the doctor's "Skill drift" WARN can
list skills the committed capture never shows. Regenerate the capture (`check-skill-drift-parity.py`
WITHOUT `--check`) to get the live truth, read the stranded list from THAT, and commit the
regenerated capture as its own evidence commit so the doctor's `Repo clean` warn clears and the
"Skill drift" check stops reading stale numbers.

**`reconcile-stranded-skills.py` has NO `--dry-run` flag — the bare run IS the report.**
Passing `--dry-run` errors out with "unrecognized arguments"; run it with no flag to see the
report, then `--apply`.

**The detector's verdict can say FAIL while the reconciler says nothing stranded — read both.**
`check-skill-drift-parity.py` FAILs on the "absent from repo" class (129 never-committed +
4 dropped-from-repo deployed reference files) even when every stranded-in-place skill is resolved;
`reconcile-stranded-skills.py` prints "Nothing stranded: repo and deployed trees agree" off that
same state. The doctor's own content-based Skill drift check is the arbiter — confirm per-skill
with a plain `diff` (headerless), not by either tool's summary line.

**Never `git checkout --` a deployed-only skill file to silence the warning** — the
DEPLOYED side is the one carrying the newer lesson, and discarding it destroys the
only copy. Two of the usual stranded files are ALWAYS-SECTION skills, and that is the
mechanism behind a session's skill credit going stale mid-work: the enforcer compares
CONTENT hashes and says so in the block (`the proof is STALE — the CONTENT of these
skills changed since you loaded them`), so a deploy that installs a different copy of
an always-section skill invalidates credit already earned. Clearing the drift removes
the cause instead of re-loading around it.

**The deployed side is usually the NEWER one — establish the DIRECTION first.** For a "deployed
copy is newer than repo source" drift, the deployed file carries the lesson the repo lacks, and
the tool's `would drop N line(s)` counts REPO-only lines: the side at risk if you take the
deployed copy. Decide per file by CONTENT and by PHRASE, not by line:

- **Take the deployed copy** where every repo-only line is a superseded wording of content still
  present in the deployed file — grep the deployed copy for the line's distinctive PHRASE; a
  reflowed or condensed paragraph drops lines while losing nothing.
- **Hand-merge** only where the deployed copy genuinely LACKS the content (the phrase appears
  nowhere in it): re-add those lines before copying it back. One lesson per drifted file is the
  usual size of this class.
- **Never merge a STALE repo-only line back** — a claim the newer copy deliberately dropped
  (a renamed config key, a superseded default) is a correction, not a loss.

A whole-line similarity ratio is not a decision procedure: reflowed paragraphs score low while
losing nothing, and shared vocabulary scores high while losing a lesson. Commit the reconciled
skills by pathspec and re-run the detector: `0 stranded / … in sync / Verdict: PASS`.

Recipes, tool pitfalls, and the re-runnable BEFORE reproduction:
`references/stranded-skill-reconciliation.md`.

## The deploy's own steps: REPORT, don't mask — and RUN what you register

Rules for anything a deploy adds beyond copying files:

- **Registering is not executing.** The register map COPIES a script into
  `~/.steadfaste-fleet/scripts/`; it does not run it. A capability whose install step nobody invokes
  ships as dead weight and its absence is silent: the host looks deployed while the feature (a
  harness integration, a client registration, an index or hook install) never got wired, and the
  only way to notice is to read the registry and spot the gap. Either the deploy RUNS the
  installer or nothing does — gate it on the subject's PRESENCE (a config dir, an installed tool),
  keep it idempotent, print the outcome, and let a doctor check catch the "present but unwired"
  state. A host without the subject is not a fault; a host WITH it that comes out of a deploy
  unwired is.
- **A step that edits the USER's own config must be idempotent and REPORTED, never a silent
  rewrite.** Registration helpers preserve every other key and re-run safely; the deploy prints
  what it did. Where a repair would change a choice the operator made, print the exact fix command
  and leave the choice alone — rewriting another system's config is a change nobody asked for.
- **The doctor's exit code IS the deploy's verdict: 2 = failures, 1 = warnings only, 0 = clean.**
  Invoking it as `doctor … || true` discards exactly the signal a post-update regression produces.
  Capture `${PIPESTATUS[0]}` (not `$?` after a pipe), fail the deploy on 2, REPORT 1 — warnings are
  the normal state of a working host, so aborting on them makes the deploy unusable — and say which
  one it was. The same applies to any check the deploy shells out to: an exit code read as
  decoration is a check nobody has.

## Pitfall 20: A deploy-migration FAIL is not a doctor FAIL, and never auto-adopt a host-owned path

A deploy can print `✗ these DB schema migrations FAILED: • agent-visible skills not published`
and exit **1** while the doctor independently reads `Overall: WARNING (N pass · 0 fail)` with
Deploy sync ✅. These are two different verdicts: the enforcement/critical sync completed and
was re-secured (fail-safe), so the HOST is healthy; the failed migration is a separate item, not
a reason to loop re-deploys. Read the doctor's OWN `Overall:` line for whether the host is
actually failing before diagnosing a broken deploy.

Same shape for a NON-fatal install step that fails loudly on a missing identity env while its
artifact already exists (measured: `install-profile-reader-role.sh` resolves the profile from
`HERMES_PROFILE`/`AGENT_NAME` env only — deliberately never scans files — the deploy subprocess
exports neither, and the `mycortex_reader_moses` role is already present). Verify the doctor
reads clean AND the artifact exists, then note the step's env gap and move on: a step that
fails loud while its outcome is already true is a cosmetic deploy-context gap, not a broken
host — it only becomes a fix-worthy bug when the doctor FAILs on the missing artifact.

When a migration wants a path another installed system already owns — a peer
`publish-agent-skills.py` making `~/.agents/skills` a symlink to the fleet defaults while the
host's omarchy desktop agent reads its own skills there — the tool REFUSES by design (a foreign
tree at the target) and needs `--adopt-published`, which RENAMES the existing tree away. That
flag displaces a live subsystem: it is an OPERATOR decision, never run it yourself. Report the
conflict with the two owners named and leave the choice to the operator; the deploy keeps
reporting the migration as not-published until then, which is the correct fail-closed state, not
an error to clear.

**When the operator DOES approve adoption, prove it is lossless BEFORE running it.** The
foreign system's content is often already reachable through the target tree — on a host where
omarchy's skills were already symlinked inside the fleet defaults (`~/.steadfaste-fleet/skills/omarchy`
→ `/usr/share/omarchy/...`), adopting the publish pointer loses nothing because the pointer
covers the foreign skills too. Verify in this order, then run `publish-agent-skills.py --adopt-published`:
1. Confirm the foreign skills are ALREADY inside the target tree (symlink or copy) — then the
   renamed-away tree is a pure duplicate.
2. Confirm the foreign system's consumers read ABSOLUTE source paths, not the published path
   (omarchy's crash-watch reads `/usr/share/omarchy/...` directly) — so the pointer change
   cannot break them.
3. Confirm the foreign system's migrations that created the real dir are already marked APPLIED
   (`~/.local/state/omarchy/migrations/`), so they will not re-run and re-occupy the path.
4. After publishing, verify the foreign skills resolve THROUGH the pointer
   (`ls <published>/<foreign-skill>/SKILL.md`) and that the old tree exists as
   `<path>.pre-publish-<stamp>` (preserved by rename, never deleted). The tool's `--check` then
   reads `in sync` and the deploy's migration step stops failing.

## Pitfall 21: A deploy killed by a gateway/MCP reload exits 143 (SIGTERM) and is NOT complete

The background deploy (run under `notify=true`) can receive a SIGTERM when the MCP
servers reload or the gateway restarts mid-run. The log shows `UPDATE_EXIT=143` (128+15)
after the cron-summary block — and the fail-safe re-locks the enforcement files, so
`lsattr` reads as if it were clean. 143 is not a normal verdict: the deploy reached the
cron-summary stage but the doctor/verification passes never completed. Re-run the
sanctioned `bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh` and read the doctor's OWN
`Overall:` line (504 pass · 8 warn · 0 fail) plus `UPDATE_EXIT=0` before calling it done.
A SIGTERM'd run's "crons up to date" summary is not a clean deploy.

## Pitfall 22: After a deploy, the enforcer can add a NEW always-required skill — load the NEW name, not the "same 7"

A deploy that updates the enforcer plugin (or `skills.yaml always:`) can add a new
required always-skill. The write-gate then blocks with "0/7 always-section skills loaded"
and lists that new skill — which is NOT among the seven you already loaded. Re-loading
the seven you have does nothing and burns turns (measured: `prove-before-create` was added;
the block insisted all seven were unloaded even though they had all been loaded). Read the
block's required list, cross-check it against `~/.steadfaste-fleet/state/skills-credit/<session>/*.json`
(which records the skills you have loaded), and load exactly the name present in the list but
absent from your credit — the marker only appears once THAT one lands.

**But the block can list EVERY always-skill ✅ and still refuse the write** — after a deploy or
an MCP/gateway reload, the per-session marker can be gone even though each skill is in the credit
journal and shows checked. Then "load only the blanks" cannot help: there are no blanks. The fix
is to re-load ALL of the always-skills in one batch regardless of the checkmarks — a single real
`skill_view` call per skill re-registers it (content-unchanged, costless), and the marker appears
once the full set has been re-loaded in that session. Do not keep guessing at a name the list never
names; batch re-load everything and retry the write.

## Pitfall 31: Fleet updates require TWO governance gates when run without the sanctioned command

When performing a fleet update that must go through governance (not the sanctioned
`bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh`), the update process requires
satisfying two separate governance gates before the operation will succeed:

1. **Gate 1 (Skills gate) — 0/3 always-section skills loaded**
   - Load all 3 always-skills: `skill_view(name='execute-right')`, `skill_view(name='task-orient')`,
     and `skill_view(name='verify-and-ship')`
   - This gate is independent and can be satisfied by a single `skill_view` call for each
     of the required skills

2. **Gate 2 (Lock gate) — GOVERNANCE LOCK REQUIRED**
   - Call `mcp__loop_governance__begin_change(task_id="<task>", description="<what this does>")`
   - This gate is also independent and must be satisfied before any write operation

**The proper sequence when NOT using the sanctioned deploy command:**

1. Load all 3 always-section skills: `skill_view(name='execute-right')`, `skill_view(name='task-orient')`,
   and `skill_view(name='verify-and-ship')`
2. Acquire governance lock: `mcp__loop_governance__begin_change(task_id="fleet-update", description="Operator-requested fleet update")`
3. Perform the fleet update operation
4. Close the change cycle appropriately

**BATCH the skill loads; do NOT batch the lock.** Load all three always-skills in ONE
batched turn of `skill_view` calls — that is what the fleet runbook prescribes
(`docs/runbooks/agent-fleet-update.md`: "one batched turn of `skill_view` calls"), and
loaded proofs persist for the session. `begin_change` is the one that must be its own
separate call, because it CREATES state (the lock + a PENDING cycle) that the earlier
loads do not. The two gates are INDEPENDENT, so clearing one does not clear the other —
but independence is not serialisation: satisfying gate 1 in one turn and gate 2 in the
next is the normal, expected order, not a workaround.

**The block message's count is not the manifest's count.** Gate 1's refusal can read
"all 7 always-section skills" while `skills.yaml`'s `always:` section lists THREE — the 7 is
stale wording from before the route→execute→verify consolidation. Read the required names
from the block (or from `skills.yaml`) and load those; do not go hunting for a seventh skill
that does not exist. The same stale count can appear as "0/7" even after you have loaded
every required skill, which is the signal to re-load the whole set in one batch rather than
to keep guessing at a missing name.

This pitfall stems from the enforcement system that checks both skill loading validity
and lock acquisition before allowing write operations, which is critical to understand
when performing fleet operations outside of the sanctioned deploy flow.

## Pitfall 23: `git log --oneline -N` can hide a replayed commit — verify ancestry, not the visible log

After a `git pull --rebase` that replays your local commit onto a fast-moving origin,
`git log --oneline -3` (or -6) may not show your commit near the top even though it IS in
the branch — a later merge or the replayed commit sitting lower in the listing hides it.
Before concluding your work was dropped: `git merge-base --is-ancestor <local-sha> HEAD`
(exit 0 = preserved) and `git branch --contains <local-sha>`. Never trust top-N log order
alone for "my commit is gone".

## Pitfall 24: The generated `docs/evidence/skill-drift-parity.txt` conflicts on standard pulls — take theirs like blocked_ips.add

The drift-parity capture is machine-generated and regenerated by the detector on both
sides, so a plain `git pull --rebase` often stops on a content conflict in it. It is a
regenerable evidence artifact — take theirs, exactly as Pitfall 2 does for `blocked_ips.add`,
never hand-merge two captures of the same drift:

```bash
git checkout --theirs docs/evidence/skill-drift-parity.txt
git add docs/evidence/skill-drift-parity.txt
GIT_EDITOR="true" git rebase --continue
```

**During a REBASE the sides are INVERTED — `--theirs` is the commit being REPLAYED
(your host's capture) and `--ours` is the upstream you are rebasing ONTO.** So the recipe
above takes YOUR side, not origin's. That is the intended outcome (the capture describes
THIS host's drift, and the deploy regenerates it anyway), but read the conflict hunk
before choosing and say which side you took. What is forbidden either way is a
HAND-MERGE: two snapshots of the same drift merged by hand fabricate a state neither
host produced. And read both sides before discarding one — a side listing an
`absent from repo` class the other does not is reporting real fleet debt, so carry that
observation into your report instead of silently dropping it.

**The shape that is NOT a rebase: an ABANDONED unmerged index.** A SCHEDULED pull (the
skill-drift reconciler timer, a sync cron) that conflicts on this file and whose process
then ends leaves `UU docs/evidence/skill-drift-parity.txt` with NO `.git/MERGE_HEAD`, NO
`rebase-merge/`, NO `rebase-apply/` and NO `stash@{0}`. Nothing is in flight, so there is
nothing for `rebase --continue` to continue — and because an unmerged index blocks EVERY
commit on the host, the next governed change dies at its commit with no hint that a cron
left the mess. Discriminate before picking a remedy; only this shape is the abandoned one:

```bash
for d in .git/MERGE_HEAD .git/rebase-merge .git/rebase-apply .git/CHERRY_PICK_HEAD; do
  [ -e "$d" ] && echo "PRESENT: $d" || echo "absent : $d"
done
```

Then resolve to the UPSTREAM side — `git checkout origin/main -- <path>` — rather than
`git checkout HEAD -- <path>`. The abandoned pull was trying to move onto origin, so taking
the current `HEAD` version restores the side that just conflicted and the next pull hits the
same hunk again; taking origin's resolves to what the pull was bringing in. This is a
DELIBERATE exception to the `--theirs`-during-rebase recipe above, which only holds while a
rebase is actually in flight. Afterwards confirm `git status --short` shows no `UU` on the
path AND that your own unstaged work survived — resolving an index in a shared tree must
never sweep up a peer's or a cron's edits along with the conflict.

**A pull refused by an UNSTAGED regenerable capture: stash, pull, then DROP the stash — the
deploy regenerates the file, so popping reintroduces the stale counts (or a conflict).**
`cannot pull with rebase: You have unstaged changes` on `docs/evidence/skill-drift-parity.txt`
(measured 2026-12-01): `git stash push -m "pre-pull skill-drift-parity" --
docs/evidence/skill-drift-parity.txt`, pull (a fast-forward's post-merge deploy regenerates
the capture with fresh counts), then `git stash drop` — never `git stash pop`, which restores
the pre-pull snapshot over the newer one. Then commit the regenerated capture as its own
evidence commit (pathspec form) so the tree is clean for the next pull.

## Pitfall 25: A BACKGROUND `git pull` does not inherit the terminal session's workdir — cd into the repo or it dies with exit 128

The background form of `terminal` starts the command in the SESSION cwd
(`$HOME`), not the repo — a background `git pull --rebase origin main` with no
`cd`/`workdir` prints `fatal: not a git repository` and `PULL_EXIT=128`, and the
log carries NO post-merge deploy output (so you cannot tell whether it deployed).
This costs a turn (re-pull) and leaves the deploy unverified. Always bind the
cwd explicitly in the background command: `cd ~/steadfaste-fleet && git pull
--rebase origin main > <stamp>.log 2>&1`. Verify the log carries the `Successfully
rebased` line, not just `PULL_EXIT=0` — an exit-0 run that never entered the repo did
nothing. Do NOT look for a deploy transcript here: a rebase pull runs no deploy hook, so
a short log is a COMPLETE pull.

**Never point two runs at the SAME log file with `>`** — a foreground pull
AND a background pull both redirecting to `<stamp>.log` clobber each other: the
second `>` truncates the first's deploy transcript, so you lose the one Lord of
the deploy verdict you were trying to read. Use a distinct stamp per run
(`<stamp>-a.log`, `<stamp>-b.log`) and read the run you actually want.

## Verifying that a deploy LANDED — compare the BODY, not the raw file

A plain `diff`/`md5sum` between repo source and the deployed copy is ALWAYS non-empty for the
files the deploy wraps: it prepends a provenance header (`# SOURCE: <repo path>`, a do-not-edit
line, and a rewritten interpreter line) before copying. So a checksum mismatch on its own proves
NOTHING either way, and the doctor's `Checksum: <file> — MD5 mismatch … Run: fleet-update.sh to
resync` line cannot be told from a real pending resync by eye. Compare the body, after stripping
the header:

```bash
# strip the deployed header (its own line count) and the repo shebang, then diff
diff <(tail -n +2 <repo-source>) <(tail -n +5 <deployed-copy>) && echo IDENTICAL
```

Also establish WHAT the mismatch belongs to before acting on it: a mismatch is expected while your
change is committed-but-not-yet-deployed, and `grep -c` for a distinctive line from your commit in
the deployed copy is the cheap positive proof that it DID land.

**Headerless files are compared by plain `diff`, never by the header-strip offsets.** The
`tail -n +2` / `tail -n +5` recipe above applies ONLY to files the deploy wraps with a SOURCE
header. A `SKILL.md` (or any file copied verbatim) carries NO header, so applying the offset
trick to it reports a FALSE `DIFFERS` (the frontmatter lines show as "deleted") and sends you
chasing drift that does not exist. For headerless files the check is a bare `diff -q` / `cmp -s`
repo-vs-deployed; confirm the deployed file's first lines look like the repo's (no `# SOURCE:`
line) before choosing which comparison to run.

**A failing deploy log or background completion notice can be STALE — re-verify before re-fixing.**
Deploy/doctor output from a run that started BEFORE a later successful update still reports the old
state (notably the deploy-sync + checksum pair, which is ONE staleness counted twice, not two
problems). Order the evidence by when each run STARTED, not when its notification arrived, and
re-read the CURRENT state before treating any reported failure as live. A notification is an event
log, not a status.

## Verification

- Body-compare repo source vs deployed copy (above) — the wrapped files differ by their header, so
  a raw `diff` is never the right check
- `hermes plugins list | grep governance` → enabled
- `lsattr` shows `i` re-applied after deploy
- Doctor: no ❌ (warnings OK): `python3 ~/steadfaste-fleet/ops/scripts/manage/fleet-doctor.py --quiet`
- **Deploy ≠ load:** if the new enforcer still blocks writes after a clean deploy, that is a pending gateway restart (host-operator action) — see the ⚠ note above. Do not re-run the update to "fix" it.

### Distinguish "stale module" from "real defect" BEFORE looping on a restart

When a deployed module misbehaves right after an update, "the running process still holds the old
code" is a hypothesis to MEASURE, not an assumption to act on — restarting is approval-gated and
loops waste the turn:

```bash
ps -o pid,lstart,args -C python3 | grep <module>.py   # when the RUNNING server started
ls -la ~/.steadfaste-fleet/<path-to-module>.py           # when the DEPLOYED copy last changed
```

- **Server started AFTER the deployed file's change → the hypothesis is DEAD.** The process already
  runs the new code; do not restart and do not re-deploy. Go find the real defect instead.
- **Server started BEFORE it → it holds the old code.** MCP servers are spawned per PARENT process,
  so killing the child affects every session that parent serves; the parent respawns it on the next
  call (probe with a cheap call before trusting it).
- **A recent mtime is not a content change.** A forced deploy re-copies identical bytes, so a file
  whose mtime is minutes old beside a module your own commits never touched proves nothing — confirm
  with `git log --oneline -1 -- <module>` that nothing actually changed it before building a theory
  on the timestamp.

## Pitfall 29: The doctor is cwd-dependent — run it FROM the fleet repo, and know the dev-repo checks' mechanics

The doctor mixes two kinds of checks: host-level scans (cwd-independent — they walk `$HOME`) and **repo-level checks that read the LOCAL git repo at the process cwd**. Run it from any other repo (e.g. a dev repo you just `cd`'d into) and the repo-level rows report that repo's garbage as the host's state: `Repo branch — on 'HEAD' not 'main'`, `Repo sync — N commit(s) behind`, `Deploy sync — deployed revision does not resolve in this repo`, `Skills manifest: always — Cannot derive required set from template`, `Crons registry — Could not parse install-crons.sh`, `USER.md template not found`. That is a false FAILING — the terminal session's cwd persists across calls, so a `cd ~/some-repo` earlier in the session silently retargets the next doctor run. Always pass `workdir=$HOME/steadfaste-fleet` (or `cd` back) when running the doctor, and before trusting a FAILING report check WHICH repo it was run from. (The deployed script is at `~/.steadfaste-fleet/scripts/fleet-doctor.py`; invoke it with the venv python exactly as fleet-update does.)

**The dev-repo checks are mechanical, so their "fixes" are mechanical — know which measure is which:**

- `AGENTS.md (<repo>)` FAIL is **mtime-based**: it compares the AGENTS.md file mtime against the repo's HEAD commit time and fails when the file is >1 day older than the latest commit. A doc-only commit (CLAUDE.md governance sync) makes HEAD newer than AGENTS.md → the check fails even though the AGENTS.md content is fine. The proportionate fix is `touch ~/<repo>/AGENTS.md` (marks it current; no content change needed for a governance-doc commit). It is NOT a content-completeness check.
- `CLAUDE.md (dev repos)` is **heading-based**: it requires the exact string `## Excellence — Core Value, Every Action` in each dev repo's CLAUDE.md. Source the canonical section from the fleet's `AGENTS.md` (lines ~55-62; it is self-contained by design — keep the two bullets verbatim, adapt only the trailing "supporting detail" pointer to the target repo's own structure). The check reads the heading only, so a project-adapted body under that heading is current.
- After editing dev-repo governance files, the OTHER repos' git hooks apply the same pathspec-commit rule (`git commit --only -m ... -- path`) — the shared-index guard is fleet-wide, not fleet-repo-only.

## Pitfall 30: A cron erroring every night with "fleet-update rc=2" is usually uncommitted reconciler drift — commit, then re-run

`agent-steadfaste-fleet-sync` (and any job whose gate is `doctor-clean`, e.g.
the daily regression gate) errors when the deploy-time doctor exits 2. On a
host where the skill-drift reconciler runs on a schedule, the recurring cause
is NOT a broken script: the reconciler backports deployed-superset lessons
into the repo working tree WITHOUT committing, so the tree carries uncommitted
skill edits at every nightly sync and the doctor FAILs on them. Re-running the
cron without committing just re-fails.

Check `git status --short` FIRST; commit the reconciler output (pathspec-
scoped, as its own governed change), then re-run the cron through the
scheduler so its `last_status` clears. Expect this to recur — the reconciler
re-dirties the tree on its next pass, and committing the backport IS the
designed convergence; once the tree is clean the residual drift is WARN (not
FAIL), so fleet-update exits 0 and the fleet watchdog's `no_errored_crons`
bit clears. A watchdog that re-alerts the same issue every 5 minutes is the
symptom of the STALE errored `last_status`, not a new fault — clear the
underlying error and the loop dies with it.

## Rollback

Deployed governance files are immutable (`chattr +i`); there is no agent-side rollback. If a deploy broke something:
1. `git checkout HEAD~1 -- <path>` in `~/steadfaste-fleet` to revert repo source
2. Commit + push, then re-run `bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh` to redeploy the previous version
3. If the gateway itself misbehaves, escalate to the host operator for a restart

## References

- `references/governance-deploy-session-2026-07-31.md` — full session trace: immutable-file failure, unlock, deploy, lock purge fallout
- `references/doctor-warning-remedies.md` — concrete fixes for the recurring doctor WARN/INFO checks (Skill drift, Cron bridge ownership undeclared timers, PENDING cycles, Provider exclusions declared gaps, Task-id hygiene, CLAUDE.md dev repos, loop-gov daemon, informational deferrals) — see step 5 of the proper sequence

## The 300s cell ceiling — where long work belongs

`execute_code` cells have a **per-cell timeout read from config**, not a hard
wall: Hermes `tools/code_execution_tool.py` defines `DEFAULT_TIMEOUT = 300` with
the comment *"overridable via config.yaml -> code_execution.*"*, and
`config.yaml` ships `code_execution.timeout` explicitly. Raise it for a genuinely
long single shot.

**Why it keeps getting hit here:** one `fleet-dogfood.sh --force` costs roughly
**96-135s** on this host — it runs pull -> deploy -> doctor -> verify, with
several doctor passes — and the pre-push gate runs its own checks on top. Put
tests + deploy + push in the SAME cell and you cross 300s; the cell is killed and
any state it had not committed is left ambiguous. A killed cell is also easy to
misread: the work looks done because the earlier steps printed success.

**Practice:**

- Long, bounded work goes in **`terminal`**: 600s foreground allowance, and it
  auto-backgrounds past that with a completion notification.
- **Split** the steps — tests | deploy | push — instead of one mega-cell.
- **Commit before the long deploy.** The commit survives a killed cell; an
  uncommitted working tree does not. Then the deploy is the last mutating step
  and deploy-sync holds.
- Raising the cap helps a genuinely long single operation; it does not make a
  cell a good container for a multi-stage pipeline.

**Related, easily confused:** there is a *separate* hard-coded 300s in the same
Hermes file — the RPC deadline for a **nested** tool call made from inside a cell
(`RPC timeout: no response for <tool> after 300s`). Raising
`code_execution.timeout` does not lift that one.
