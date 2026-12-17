---
name: task-queue-workflow
version: 1.0.0
category: devops
description: "Use when claiming task-db slices under task model v3."
author: Steadfaste Fleet
platforms: [linux, macos]
metadata:
  hermes:
    tags: [tasks, task-model-v3, orchestrator, worker, claim, verify, review, board]
    related_skills: [orch-bus-worker, postgres-schema-design, loop-governance, change-test-loop]
---

# Task Queue Workflow — Task Model v3 (orchestrator-intelligence / worker-execution)

## When to Use

- Any agent claiming or executing a slice from the task queue
- Orchestrators decomposing stories, dispatching, or verifying completions
- Reading the task board or daily digest
- Design: `docs/design/task-model-v3.md`; schema: `ops/services/tasks/schema/` (a version-gated runner; the highest `vNNN__` file present wins — see the migration pitfall below)

## The Model

Two tiers, not role-locked domains (Luke 2026-08-24):

- **Orchestrators (esther/moses) = the intelligence layer** — decompose
  stories → planned slices, dispatch urgent work, VERIFY every completion.
  Strategy/research/verification/case-study authoring are orchestrator work.
- **Every other agent = a general worker** — may claim and execute ANY slice
  (build, refactor, research, docs, infra). No role-lock.
- A worker may claim any pending slice; **an orchestrator or a designated verifier (of work it did not create) may verify** — see the review bullet below.

## Lifecycle

```
pending → (claim) → in_progress → (report) → review → (verify) → completed
              └── (unclaim) ──┘                    └── (verify --reject) → in_progress
```

- `review` = worker-done-AWAITING-VERIFICATION. **Not done, and nothing completes it for you.**
  Verification is enforced in the DB rather than by convention: `tasks.verify_slice` is SECURITY
  DEFINER and admits a caller only through `tasks.verify_capable_for` — a CORE orchestrator
  (`tasks_orchestrator`, moses/esther by default), a **DESIGNATED verifier** (holds
  `tasks_verifier`, granted by the operator's `TASKS_VERIFIER_ROLES`) of work it did NOT create,
  or the holder of a live per-slice verify_grant (the only route for your OWN work). A caller with
  none of these sees a hard refusal (`permission denied for function verify_slice` or a false
  return) — not a retry hint and not a signal someone else is about to act. **No scheduled job
  verifies slices**, so confirm the drain exists on the host (`hermes cron list`) rather than
  assuming it: where it is absent, paused, or never fires, a slice sits in `review` indefinitely.
  **A designated verifier closes a NON-OWN review slice DIRECTLY (`task_verify` /
  `task-db.py verify`) — no orchestrator hand-off, no ask.** Only your OWN slice (or a
  non-verifier) needs a core orchestrator: follow up in the SAME breath as the report — name the
  slice id and its evidence to an orchestrator (bus, or escalate for a decision only the operator
  holds) — or have the operator record a verify grant (`task-db.py verify-grant`) so a verifier's
  session can close it. Never stop at `report` and wait. A slice stuck >24h in review gets
  auto-re-queued by the handler's stale sweep (Arm 3) — never auto-completed.
- **Verification is the AGENTS' job — never hand it to the operator.** "I can't verify my own work, so
  it needs a verifier you designate" is the wrong ending. Two different things are needed and both are
  agent work: (1) the **independent judgement** — a separate model or sub-agent that did NOT do the work
  (the Agent tool on another lane, or `adversarial-review.py --cycle-id <N> --reviewer-id <label>
  --material-file <evidence> --review`, the governance reviewer, which RECORDS the verdict in
  `adversarial_reviews`) gets the acceptance criteria and your evidence and re-runs the checks; and
  (2) the **authority** — `task_verify` run by an identity the DB admits: a designated verifier of a
  slice it did not create, or an orchestrator agent you message over the bus with the slice id and the
  review verdict. Cite the review id in the verify note. The judgement lives in the governance
  process (that is where the independent reviewer and its record already are); the authority stays
  in the task DB (identity-based, no self-grading). A sub-agent that shares your profile supplies the
  judgement but NOT the authority for a slice you created — do not switch `TASK_DB_ROLE`/`AGENT_NAME`
  to borrow someone else's. The operator's only part is the one-time `TASKS_VERIFIER_ROLES`
  designation (configuration, not per-slice work); if no verifier identity exists on the host, say that
  once, name the setting, and keep the slice in `review` with the verdict attached.
- **A description that names WHO may run a tool, without naming WHAT refused the caller or what to
  do next, invites the reader to assume a passive actor will do it.** Agent-facing text (tool
  descriptions, check messages, warnings) must state the enforcement and the next ACTION: "an
  orchestrator or a designated verifier may run this, and no job does it automatically — a
  designated verifier verifies non-own work directly, otherwise report and hand the slice over",
  never a bare label like "ORCHESTRATOR-ONLY". An agent that reads the label as "someone will pick
  this up" stops working on a slice nobody is coming for.
- **The tasks store is HOST-LOCAL, so a peer's stuck slice is NOT yours to verify.** The grants are
  per-profile roles inside EACH host's own store, so `--board --repo ALL` lists only YOUR host's rows:
  measured, an agent elsewhere reported a slice stuck in `review` while this host's fleet-wide board
  read `In review: none`. "An orchestrator will clear it" is therefore true only where a verifier
  identity EXISTS on that host, and the drain has to be installed PER HOST — a sweep running here
  cannot reach a peer's store, and routing their slice to a remote orchestrator is not a mechanism
  that exists. Do not promise a peer host will act, and do not offer to verify it yourself: say which
  host must clear it. **v017 (2026-11-08) gives the worker host's own session the sanctioned route:
  the ORCHESTRATOR records a per-slice verify grant there (via its SSH/psql path — the same one the
  L2 fleet test uses to apply schema) and the worker then verifies THAT slice itself.**
  `task-db.py verify-grant <id> --verifier mycortex_reader_<agent> --note "<why>"` — slice-scoped,
  short-lived (1h default), one-shot (consumed on the first verify decision, approve or reject),
  audited (authorized_by + note). **v018 (2026-11-09, operator steer "does Titus have to ask for a
  grant?"): a DESIGNATED verifier needs no grant at all for work it did NOT create** — the operator
  sets `TASKS_VERIFIER_ROLES=mycortex_reader_titus` (comma-separated) in the host env; fleet-update
  GRANTs `tasks_verifier` every update, and the no-self-grade predicate (verify_capable_for: same
  rule in verify_slice AND the trigger) lets that session close any dispatch with zero asks while
  STILL refusing its own slices. The per-slice grant remains the only route for verifying your own
  work. For a host with no verifier route at all, escalate to the operator.
- **Widening WHO may verify WAS the schema decision, made at v017/v018 — capability + recorded
  grants, never a config tweak.** `is_orchestrator` is now `pg_has_role(p_role, 'tasks_orchestrator',
  'MEMBER')` (the NOLOGIN role is granted by default to the orchestrator reader roles; the old
  moses/esther name list is gone — adding a permanent verifier is a GRANT, a data operation, via
  the operator's `TASKS_VERIFIER_ROLES` env). `verify_slice` EXECUTE is widened to every profile
  role, and `authorize_verify` (orchestrator-only) records the grant row that lets a worker close
  a slice. The reason `review` exists is intact: a designated verifier cannot grade its OWN slice
  — every closure carries a recorded authorization (the capability excludes self-created slices —
  created_by <> profile_of(caller) — or the grant row's authorized_by + note) or falls into the
  refused class — so DON'T bypass the grant by completing your own slice: the
  trigger refuses review→completed on every write path unless verify_capable_for admits the
  caller for that slice.

## Decomposing a reviewed plan into a story + slices (orchestrator)

When the owner says "scope it properly … to story/slice for you to integrate", the deliverable is
not the plan alone — it is the plan PLUS the queue rows that carry it:

1. **Plan first, reviewed once** — one round, fix critical/high, at most one delta re-review;
   unfixed mediums listed under "Known limits" (operator 2026-12-09, task_event #471). The plan file is the shared
   artefact every slice cites by PATH, so no slice re-derives the design.
2. **ONE parent story** (`kind: story`, no parent): the deliverable in one paragraph, the plan path,
   and the evidence committed in the same range. Stories are never claimable.
3. **One slice per work unit** (`kind: slice`, `parent: <story>`), each carrying:
   - the WHY as the MEASURED number that justifies it ("17 commits of region churn"), never adjectives;
   - ACCEPTANCE phrased as **what the test asserts** — "both directions asserted", "rc captured
     bare", "measured p50/p95 committed". Acceptance written as prose cannot be verified, so the
     slice cannot be closed honestly;
   - its prerequisite, and for a genuine GATE slice the instruction that NOTHING else starts before
     it is green;
   - a STOP CONDITION where the slice could fail on a measurement (report the number instead of
     adopting the change on an unverified performance claim).
4. **Add the story FIRST, then the slices** — `parent` needs the story id (the add echoes an 8-char
   prefix), and a story that arrives after its slices leaves them unparented.
5. **Leave them `pending` with NO assignee** when the work is for a later session: an assignee on a
   pending row STRANDS it (pitfall below), and claim is self-only — you cannot hand a slice to
   another agent by assigning it.
6. **Re-read the rows** (`task_list` / `--board`): confirm each slice's parent link, its kind, and
   its scope. The add's echo is not the store.

## Worker commands (any agent)

```bash
task-db.py list --claimable                    # the worker queue: pending slices, no assignee, by priority
task-db.py claim <slice-id>                    # atomic pending→in_progress, assignee=me (self-only)
task-db.py unclaim <slice-id> --reason "<gap>" # return to pending (blocker, tool gap) — never fake progress
task-db.py report <slice-id> --evidence "<test output / measured numbers>"
                                               # in_progress→review, awaiting verification (designated verifier / orchestrator)
```

- Execute the orchestrator's PLAN (written in the slice content), don't
  improvise strategy. Too big or lacks a tool → unclaim with the gap named.
- Report with EVIDENCE, not prose (test output, measured numbers).

## Orchestrator commands (esther/moses only)

```bash
task-db.py verify <slice-id> --approve --note "<what was checked>"
task-db.py verify <slice-id> --reject --note "<the gap>"   # → back to in_progress
task-db.py verify-grant <slice-id> --verifier mycortex_reader_<agent> --note "<why>"
                                                           # v017: delegate ONE slice's
                                                           # verification to a worker-host
                                                           # session (see delegation above)
task-db.py list --board                                     # counts + per-agent + review queue
task-db.py list --board --repo ALL                          # the FLEET view (explicit)
```

- **Never trust a self-reported done.** Verify the evidence is real (test
  output, measured numbers) before approving.
- Reject with the gap named — the slice returns to in_progress for the worker.
- **Task queries are repo-scoped, STRICT by default** (2026-10-19): `list`,
  `pending`, the claimable/handed-out pools and `--board` show the CALLER's repo
  and NOTHING else — untagged (pre-tag) rows are excluded, because when the store
  is mostly untagged a scoped query returned the whole fleet backlog (the "too
  broad" report from a pi session). Two explicit switches widen it:
  `--include-untagged` (your repo + the untagged rows — use this when you are
  scanning the pool for untagged FLEET slices) and `--repo ALL` (the
  orchestrator's fleet-wide view; omitting the parameter is never the fleet
  view). A session whose repo cannot be resolved gets NOTHING, by design.
  A task you ADD with no `--repo` inherits your session repo, so it stays
  visible in your own strict view.
- **On the MCP surface the fleet view is a FLAG, not a value:** pass
  `all_repos: true` (the tools describe it as a SPECIAL REQUEST). `repo: "ALL"`
  alone is REFUSED — the string reads like an ordinary "no filter" to a model,
  which is how a session ends up reading every repo's tasks as its own. A refused
  scope never reaches the store, so a refusal is a parameter problem, not an
  empty store.
- **A session that sees EVERY repo's tasks is running a stale engine or a
  mis-registered server, not a looser query.** The default-scope contract is
  enforced in code, so the failure is upstream of it: check what the host's
  `tasks` MCP registration POINTS AT (it must be the deployed copy, never the
  repo working tree — a stale checkout serves pre-scoping behaviour with every
  path present) and check the deployed engine's date. The doctor has a gate for
  exactly this — a `Task query scoping` row that FAILS when the deployed engine's
  default query returns rows with no repo resolvable. A pre-scoping engine
  answers such a query with the whole store instead of nothing.

## Automated layers (no manual action needed)

- **orch-task-morning-pass** — 07:00 KST: decompose stories → planned slices,
  dispatch urgent via bus.
- **orch-task-evening-pass** — 19:00 KST: verify all review slices.
- **Stale sweep Arm 3** (agent-message-handler): review >24h → verify(false,
  'verify-stale') re-queues to in_progress.
- **Daily digest + board query** satisfy the visibility requirement (Luke:
  "1) visibility for tasks easily viewable 2) agents working truly
  autonomously and efficiently").

## Board maintenance — "how old is this task?" / "should we drop it?"

To answer age/staleness questions, the board MCP (`task_board`/`task_list`/
`task_pending`) and `task-db.py list` do NOT surface timestamps — query the
Postgres store directly with the read-only reader role:

```bash
docker exec -i mycortex-postgres psql -U mycortex_reader_<profile> -d mycortex \
  -F'||' -c "SELECT status, kind, priority, left(created_at::text,10) AS created, \
  left(status_changed_at::text,10) AS last_chg, \
  round(extract(epoch from now()-created_at)/86400) AS age_days, left(content,60) \
  FROM tasks.tasks WHERE status NOT IN ('completed','cancelled') AND \
  (kind IN ('story','slice') OR kind IS NULL) ORDER BY created_at;"
```

- Reader role = `mycortex_reader_<profile>` (never superuser); container
  `mycortex-postgres`; database `mycortex`; table `tasks.tasks`. Age columns
  `created_at` (age) and `status_changed_at` (last state move — use this, not
  `updated_at`, to see real movement since a row's `updated_at` updates on any
  touch). The board's in_progress count is a snapshot; the table is the truth.

**Drop decision — classify, don't mass-drop; actual deletion is the owner's call.**
- **Parked by design** (owner explicitly deferred, or env-gated on a human/
  restart window) → keep but re-tag to `blocked`/`waiting` so the board reads
  honestly; do not burn cycles re-attempting. **Parking REMOVES the row from the
  claim pool** — `claim` takes `pending` only — so a parked slice comes back only
  through the parked→`pending` arc. State the unblock condition in the row, or it
  parks indefinitely; prefer `waiting` for a genuinely external dependency, and
  re-tag back to `pending` the moment the condition clears rather than leaving it
  parked because nothing forced a decision.
- **Live work just untouched** (in_progress with an assignee on an active
  workstream, stale 1–3 weeks) → poke/re-claim the owner, never cancel their work.
- **Sequential backlog** (slices gated on a prerequisite phase completing) →
  normal backlog, not cruft. This binds the WORKER too: before claiming a slice, check that its
  inputs EXIST — if every prerequisite slice is still `pending`, the deliverable can only be
  invented, so `unclaim` with the gap named and let the queue advance in order. Do not author the
  artifact from imagination to look productive (that is fabrication), and do not `cancel` a
  client-facing deliverable to clear your board (the owner's call, and it destroys real work):
  release the claim and name the prerequisite that unblocks it.
- **Exact duplicates** (two slices describing the same deliverable) → the only
  safe dedupe: keep the fuller plan, cancel the other, with explicit go.
- **Scope-crossing work — CANCEL, don't improvise** (standing Luke rule). A
  slice whose real deliverable requires changing BASE Hermes, the
  metrics/cost telemetry pipeline, or the fleet review-pipeline automation is
  not slice work — those belong as an explicit upstream/base change (or
  upstream PR), never a partial implement crammed into a task slice. Before
  claiming a slice "do it yourself," check whether its genuine deliverable
  crosses that boundary ("per-cron token/spend cost tagging", "model-tier
  routing config", "auto-approve review automation" all do). When it does,
  `--status cancelled` the slice and flag the scope boundary for the owner
  rather than building. Pure business research (a brand audit, a competitor
  gap analysis) is safe to do inline — zero Hermes code.

## Metadata correction — retagging a row (repo / project / tags / assignee)

`update` carries status/reason only, so the ONE sanctioned surface for changing a
row's metadata is:

```bash
task-db.py restore <json>   # per row: the row's CURRENT values, with only the
                            # field(s) you are correcting changed
```

It writes through `tasks.task_upsert()` — the single write path. Never
`UPDATE tasks.tasks SET repo = ...` by raw SQL: that bypasses the function's
derivation CHECK and RLS path, and every orchestrator plan restates the rule.

- **Restore PRESERVES the columns it does not carry.** `repo`, `assignee`,
  `target`, `due`, `tags` and `correlation_id` are read back from the store and
  re-written when your JSON omits the key; only an explicit empty value
  (`"tags": []`, `"repo": null`) clears one. This is load-bearing: a restore
  written for an unrelated correction used to NULL all six, so "retag one column"
  was a data-loss operation and a tag could not be set after the fact at all.
- **Read every field you DO carry out of the store; never retype it** — `source`
  especially, because restore defaults it to `session` and a stored `manual` then
  becomes a false statement about the row's provenance.
- **Snapshot → probe → batch → re-read.** Snapshot the ids' full row state to a
  file, apply ONE row and read it back, then the rest, then re-read all of them and
  assert that no field outside the one you meant to change differs. The probe also
  costs one row if the statement is wrong.
- **Group legacy/untagged rows by what the ROW says, not by who wrote it.** A tag is
  a claim about where the work lands: rows naming a file, migration, cron or doc of
  repo X are `repo=X`; client/content deliverables whose output is a document belong
  to no repo; mint-residue rows are cancels, not tags. Tagging by the writer's own
  session repo is the false-claim version of the same mistake.

## Pitfalls

- **verify is orchestrator-only — and so is the ARC it performs.** Two layers, both
  in the DB: `tasks.verify_slice` checks `profile_of(session_user) IN ('moses','esther')`
  (workers get `false`, and no other profile holds EXECUTE on it at all), AND the
  BEFORE UPDATE trigger `tasks.check_transition()` refuses `review → completed` for any
  non-orchestrator caller. The second layer exists because the FIRST one was bypassable:
  the arc itself is legal in `transition_allowed` (which is role-agnostic), so a worker
  that could write the row — its own personal slice, whose `created_by` it is — could
  complete it through `task_update`, `task-db.py update --status completed`, or raw SQL,
  with no verification ever happening. Self-graded work then wore the same status as
  verified work. Measured before the fix, on a scratch DB as a non-orchestrator role:
  `task_upsert(p_id, p_status=>'completed')` returned a UUID (rc=0) on a row the caller
  had just reported into `review`. Fixed in schema v014; `review → in_progress` (the
  reject/stale arc) stays open on purpose — it asserts nothing about verification and
  the 24h stale sweep re-queues through it.
- **A gate whose permission is a VALUE THE CALLER WRITES is convention, not enforcement.**
  The story gate was admitted by `tasks.transition_reason = 'story_auto_complete'` — a session GUC
  any caller can `set_config` — so whoever could write the row could skip the gate. The fix shape:
  the trigger VERIFIES the precondition the legitimate path satisfies by construction (a story has
  no active slice) and ignores the reason entirely; the value keeps only its non-authorising use
  (event labelling). Auditing a gate, ask what a caller must WRITE to pass it — if the answer is a
  string it supplies, the gate is advisory. Note the identity check belongs in the TRIGGER, not in
  `transition_allowed`: that function is IMMUTABLE and role-agnostic, so it cannot see a caller,
  and removing the arc there would make the sanctioned function itself raise.
- **`task_upsert()` PRE-CHECKS `transition_allowed()`, so a trigger rule tested through it can pass
  VACUOUSLY — and the arcs the matrix forbids are reachable only by RAW UPDATE.** A RED test written
  as `task_upsert(p_status=>'completed')` on a `pending` story never reaches the trigger: the
  fast-fail raises first, "the guard refused" passes, and the guard under test was never consulted.
  Put the row in the state the arc requires (e.g. `in_progress` first), and test BOTH the function
  path and a raw `UPDATE tasks.tasks SET status='completed', "column"='done'` — the raw path is the
  one the trigger actually gates. Assert the ROW STATE afterwards as well as the rc: a refusal that
  still changed the row is not a refusal.
- **A non-orchestrator or scratch probe role needs explicit grants.** The six
  profile roles (`esther`/`moses`/`titus`/`joseph`/`kustos`/`gisu`) have EXECUTE
  on `verify_slice` (v017 widened it from esther/moses-only). A scratch role
  (`mycortex_reader_<probe>`) that is merely a member of `mycortex_reader` gets
  `permission denied` until you grant `claim_slice`/`unclaim_slice`/`report_done`/
  `verify_slice` explicitly. Once granted, `verify_slice` refuses by returning
  `false` (the capability check inside), not `permission denied`. Assert BOTH
  layers — grant temporarily to observe the in-function return `false` with your
  caller, then revoke — or the test reports the wrong mechanism.
- **Claim is self-only** — `p_assignee` must equal `profile_of(session_user)`;
  you can claim only FOR YOURSELF, never assign work to others.
- **A claimed slice can't be re-claimed** — the single claimer holds it until
  unclaim/report.
- **A slice that is `pending` WITH an assignee is STRANDED: unclaimable and
  unwatched.** The pool requires `assignee IS NULL` and the row is not
  `in_progress`, so no worker can take it, nobody is working it, and the board still
  counts it as ordinary pending work. Assigning a slice is NOT the same as starting
  it. Find them with `list --assigned` (MCP `task_list_handed_out`); release them
  with `unclaim <id> --reason "<why>"`, which now clears the assignee on a PENDING
  row as well as returning an `in_progress` one — a hand-off nobody started used to
  be unreleasable, which is how six slices sat stuck for six weeks.
- **A bare `pending` count overstates the queue.** It mixes claimable slices,
  assigned-but-unstarted slices, and stories (never claimable — the pool takes
  slices only). An actionable count is the split: `pending (claimable)` /
  `pending (assigned, not started)` / `pending (story)`. A count nobody can act on
  is what hides rot inside it.
- **A cancel MOVES the row to `tasks.task_archive`; it does not leave
  `status='cancelled'` in `tasks.tasks`.** So `count(*) FROM tasks.tasks WHERE
  status='cancelled'` is 0 even when the cancellation worked — verify or audit a
  cancel against `tasks.task_archive` (which carries `archived_at`). The live table
  is open work only.
- **The store is UTC; the host usually is not.** A date filter written from the
  LOCAL calendar day is midnight UTC and silently excludes every row written earlier
  that UTC day — a 09:00 KST change lands on the previous UTC date. Filter on a UTC
  date or compare the timestamp, and check the boundary before believing a 0-row
  result (a cutoff only hours away from the data is the failure shape).
- **A migration that is not in `fleet-update.sh`'s `register()` map is NEVER
  deployed** — the register map IS the deploy. The version-gated runner only sees
  migrations present in the DEPLOYED schema dir, so an unregistered one leaves every
  host silently behind while the repo looks correct. Register each migration in the
  same change, then confirm the host reports the new version (`task-db.py
  --apply-schema` is a no-op at the right version).
- **The MCP status filter must accept every status the STORE uses.** An enum
  narrower than `STATUSES` makes those rows unqueryable through MCP: they exist, are
  counted nowhere, and cannot be asked for. Extend the tool enums in the same change
  that adds a status.
- **Changing what a QUERY returns is a CLASS change — sweep the writers and the
  read-backs, not just the query.** Consumers that WRITE with one scope and then
  READ with a filter break silently when the filter is tightened: a probe/doctor
  check that added its row untagged and read it back through a scoped list reports
  a broken write path that is healthy, and a dedup guard that relied on seeing
  those rows compares against an EMPTY set and stops guarding while still
  "passing". Before shipping a scope change: grep for the add path (`cmd_add`, the
  inbox/dream mints, every `add` invocation) and for each reader that filters, fix
  them in the SAME cycle, and give a probe row the SAME label on the write and the
  read-back side. A unit test on the query alone cannot see any of it.
- **A mocked `psql` proves the call's SHAPE, not the SQL — exercise the real store
  once before committing.** Casts and column types are invisible to a mock:
  `p_session_id` is TEXT while `p_parent_id` is uuid in the SAME call, and an id
  list needs `= ANY(ARRAY[?]::uuid[])` or the store answers `operator does not
  exist: uuid = text`. Hand-writing a second copy of an existing upsert call is how
  such a mistake happens — share ONE SQL constant across the writers, pin the casts
  in a test that renders the SQL with sentinel values, and make the first real write
  a probe on a single row.
- **Unclaim/claim/report work on YOUR OWN rows** — `created_by` must match the
  caller; you can't unclaim or report someone else's work.
- **Schema v009+ required** — these commands `_require_v4` (schema 9). On an
  older host, run `bash fleet-update.sh` first; the version-gated runner applies
  the pending migrations, and a migration missing from `register()` is never
  carried (see the migration pitfall below).
- **report/verify set the derivation column too** — the functions keep the
  column-derivation CHECK in sync; hand-written UPDATEs that don't will fail.
- **review ≠ done** — reporting puts work in a queue, it does not close it.
  The orchestrator's evening pass is the closer.
- **A peer reporting "N stuck delegations / nothing claimable" is usually a
  wrong-lane mis-route, not lost work — verify the fleet DB before
  re-delivering.** When a worker says its queue holds delegation rows that
  consumed with `correlation_id=None` and never became claimable, do NOT take
  "re-deliver the slices" at face value (a reply that duplicates or re-mis-routes
  is the worst outcome). Query `tasks.tasks` for the cited slice IDs first: if
  the real rows exist and are already correctly homed (created_by=orchestrator,
  `source=manual`, scope=`fleet`, under their owning story and the right lane),
  the peer's copies are orphaned tracking residue from a delegation pointed at
  the wrong agent type (e.g. content-marketing slices handed to a staging-ops
  agent with a null correlation_id). The fix is the peer ARCHIVES its copies
 (they are not its deliverables, not claimable, not actionable) + you confirm
 the real work is intact — never a re-delivery. Judge the lane from the slice
 subject, not from the peer's framing.
- **A `scope: fleet` add can land as `scope: personal`, and the add still SUCCEEDS.** The store's
  B-5 scrub gate refuses fleet scope on a body whose content smells of paths/emails/IPs — exactly
  what a plan-derived slice is full of — and downgrades it, returning the row with a warning TAIL
  ("fleet content rejected by the B-5 scrub gate … stored scope=personal"). Read the tail of every
  add result, then re-read the row in the store for `scope` and `repo`: a downgraded row is not
  invisible (both scopes are host-local until transport ships), but it is not the scope you asked
  for, so either accept it and say so in the report, or trim the body and re-add. Never assume the
  scope you passed is the scope you got.

## Compete mode (opt-in, orchestrator)

Slices can run as parallel candidates: `orch-compete-run.py <slice-id> --plan
"APPROACH: ..."` (≥2 approaches). Candidates judged DETERMINISTICALLY:
acceptance criteria met → fewest adversarial findings → lowest cost →
fastest. Never "which sounds better" (consistent with O4 autonomy rules).

## References

- `references/v009-schema-lessons.md` — the SQL/RLS gotchas behind the schema
  (SECURITY DEFINER + session_user, column-derivation CHECK, guarded grants)
- `docs/design/task-model-v3.md` — the full design
