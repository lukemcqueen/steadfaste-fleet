# Recurring doctor WARN/FAIL remedies (triage after deploy/update)

Class: triaging `fleet-doctor.py` WARN/INFO/FAIL checks (step 5 of the proper
deploy sequence). For an undisposed item you are NOT fixing now, record the
decision: `fleet-doctor.py --disposition "<exact check name from the · line>"
--as deferred --owner <you> --reason "<why>"`. Copy the check name verbatim — a
paraphrase is refused (`no check named '<X>'`). Dispositions EXPIRE (30 days).

## loop-gov daemon (⚠ "COULD NOT VERIFY by content" / "running stale code")

The check content-verifies every running `loop-gov-mcp.py` MCP daemon against the
file on disk, via a per-pid startup stamp. Two states:

- **"COULD NOT VERIFY by content — pid N … wrote no startup stamp"**: the daemon
  wrote no verifiable stamp. Root cause (fixed durably): `_write_daemon_stamp`
  wrote ONE `{pid, sha256}` object, so the later of two session-spawned daemons
  (a `--role loop-governance` + a `--role review`) overwrote the earlier and the
  sibling could never be content-verified. The durable fix is a per-pid stamp
  MAP — merge on write, migrate a legacy single-pid object on read — so every
  daemon is stamped and verified.
- **"running stale code — the module LOADED differs"**: the daemon genuinely
  loaded a pre-deploy module -> content mismatch, which is correct, not a false
  positive.

Both states clear only when the daemons RESPAWN — a fresh session or
`hermes gateway restart` (host-operator action; agents are blocked by the
lifecycle guard). Not agent-fixable in the current session: record deferred with
that reason, and do NOT chase a restart loop — it self-heals on the next session
or after the operator restarts.

Corollary: deploying `loop-gov-mcp.py` makes the RUNNING daemon stale until it
respawns, and a close can answer a cycle as PENDING right after it was scored for
the same reason — a retry after a `cycle_query` is the workaround, not the fix.

## Jev decision layer (⚠/FAIL — a pool leads dearer than the running model)

The live `$HERMES_HOME/jev/routing.json` is a PER-HOST runtime artifact that
goes stale vs the committed policy (`config/router-models.json`). The doctor
FAILs (WARNs while routing is off) when a simple/medium pool leads with a model
>1.5x dearer than the host's current model — first-fit wins, so it is real money.

Fix: rebuild from the committed policy `python3
ops/scripts/manage/router-pools.py --write`, then verify the bare run (==
`--check`) prints "no findings" and the doctor reads Jev PASS.

A peer re-routing the config on THEIR host does NOT update YOUR routing.json —
re-apply `--write` after any config change a pull brings in, and re-check.
Do not hand-edit routing.json; the tool exists to prevent pool drift.

A FAIL naming a route-unreachable head (a model 404s on this key) is a
REACHABILITY problem the policy owns (promote a head only after re-probing),
not a routing.json hand-edit.

## Skill drift / parity (⚠)

`skills/devops/*` drift, and the `docs/evidence/skill-drift-parity.txt` capture
going stale, are NOT warnings to dispose — the deployed copy carries the newer
lesson. Reconcile the deployed side back to the repo (pure supersets; hand-merge
by PHRASE, never by line), regenerate the parity capture fresh, commit. See
fleet-deployment-sync's "stranded deployed-only skills" section and
`shared-repo-push-gates` for the full class.

## Cron bridge ownership (ℹ undeclared timer — declare it, don't disable it)

`UNDECLARED TIMER: <name>` means a `fleet-bridge-<name>.timer` unit exists whose
name is in NEITHER `cron-manifest.yaml` NOR `jobs.json`. That is undetermined by
design (stale timer OR manifest gap) and is INFO, never FAIL. The doctor's own fix
says "decide which". A timer that is still WANTED (a documented local wrapper for a
repo-deployed script) is fixed by DECLARING it, not by `systemctl --user disable`:

- The check reads `declared` = the `crons:` names in `ops/install/cron-manifest.yaml`
  only — ANY scope clears the INFO. But the manifest ALSO drives timer generation
  fleet-wide, so the scope must be `opt-in`, not `universal`, for a local-only
  script: `universal` would create a broken timer on every host without the
  underlying service.
- **The natural opt-in marker for a local-only script is the wrapper's own path**
  (`opt_in_marker: scripts/<name>.sh` — resolved against `~/.steadfaste-fleet/`, so it
  exists exactly where the cron is installed and nowhere else). Precedent:
  `local-clickhouse-log-cleanup` (Sunday 03:00 wrapper around the repo-deployed
  `ch-truncate-system-logs.sh`, documented in README-langfuse-clickhouse.md as
  wanted; declared `scope: opt-in`, `opt_in_marker: scripts/local-clickhouse-log-cleanup.sh`).
- **Verify no DOUBLE OWNERSHIP afterwards:** `cron_manifest.py --dry-run` prints
  `OK: all in-scope crons match manifest` and skips the bridge-owned name
  (`skipped-bridge` — the repair never recreates a Hermes row for a name whose
  enabled timer owns it), so the declaration creates exactly one owner.
- **The healthy state is PASS** — `✅ every one of N bridged names has exactly one owner`; it is not an informational finding.

## PENDING cycles (ℹ while you hold the lock — self-clears at end_change)

An `active-task cycle(s) (lock held) — score at end_change` INFO naming YOUR task is
expected mid-session, not a leak: the check splits PENDING cycles by whether a live
`.governance-*.json` lock exists for the task, and a held-lock cycle is the current
task's, reported as INFO. It clears the moment you `feedback_accept` + `end_change`.
A PENDING cycle from a task with NO live lock is a LEAK (FAIL) — score it by CYCLE
ID (`feedback_accept(cycle_id=<id>)`), since `task_id=` resolves only to your own
session's cycle. Cycles >24h old auto-resolve to MOVE_ON in-check, so an abandoned
session's PENDING does not block forever.

## Provider exclusions (⚠ declared gap — a true positive, not a defect to write away)

`declared gap(s) <harness> present on this host: no verified provider-exclusion
knob` means the harness is INSTALLED (its presence artifact exists) and the policy
has no way to enforce or verify the exclusion for it. The doctor's `fix:` text
(`run provider-policy.py --write`) does NOT clear this state: `--write` projects
only onto harnesses WITH a verified mechanism (hermes via `config-cli`), and the
deploy already runs it — re-running changes nothing for the gap harnesses.

The check is DESIGNED to report this forever while the harness is present; the
honest resolutions are only:

1. **Fresh-probe each gap harness's own API (interop rule 7)** — declared gaps
   stay declared until a fresh probe of the harness's OWN surface, never from a
   doc. On this host (probed 2026-12-01, matches 2026-11-24): `~/.claude.json` has
   NO provider/routing keys (only onboarding/telemetry, `mcpServers`, `projects`);
   `~/.pi/agent` has `defaultProvider: openrouter` + a provider-keyed
   `models-store.json` (openrouter, typesafe — a "bedrock" string there is endpoint
   METADATA, not a routing surface) but no ignore/denylist anywhere and only an
   interactive TUI writer. Neither can be excluded, because neither has a knob.
2. **Record `--as deliberate` with the probe evidence as the reason** — this is
   the "expected state is not the desired state" class. Never invent a knob
   (writing to a surface that isn't an exclusion is a fake control), never remove
   the harness to silence the check.

**A deliberate WARN still prints its fix line in REQUIRED ACTIONS** — the footer
lists every non-PASS check's `fix:` verbatim regardless of disposition. Seeing the
`provider-policy.py --write` line after recording deliberate is expected; the
signal that matters is `[deliberate (owner, since date)]` on the check and the
undisposed count, not the footer's echo of the generic fix text.

## `Service (...)` warns right after a deploy are usually TRANSIENT

A `fleet-update.sh` run's embedded doctor can print `⚠ Service (Dashboard)` /
`Service (Langfuse)` / `Service (Agent Bus)` simply because those services are
momentarily down while the deploy restarts them. Do NOT triage or disposition them
off the deploy snapshot: run a FRESH `fleet-doctor.py` and they normally read PASS
again. Only a Service warn that survives a fresh run is a real item to fix or dispose.

## `fleet-doctor.py --json` is not parseable as-is — strip the DEBUG prefix

The dump leads with non-JSON lines (`[mcp-server] DEBUG: Initializing server '…'`), so
`json.load` dies with `Expecting value: line 1 column 2`. Parse from the first brace:

```python
raw = open(f).read()
d = json.loads(raw[raw.index('{'):])   # first '{' starts the real payload
```

Step 5 of the sequence tells you to grep this dump for WARN/INFO — grep the whole file
(the DEBUG lines do not match) but parse from that offset. Remember also that the JSON
renders only the LIVE check's disposition, so an already-disposed check reads
`disposition: null` here; the TEXT renderer, which honours
`~/.steadfaste-fleet/state/doctor-dispositions.json`, is authoritative for the
"N undisposed" count.

## A final doctor run AFTER end_change can be refused as write-class — open a tiny verify cycle

Post-close verification (`cd repo && python3 fleet-doctor.py --quiet | grep …` after
your `end_change`) can hit GOVERNANCE LOCK REQUIRED even though the same compound ran
lock-free minutes earlier (the gate's read-primitive classification is not stable
across calls). Do not fight it or loop variants — open a tiny verify cycle
(`begin_change` → run the doctor → `feedback_accept` → `end_change`). It costs one
cycle, keeps the confirmation in-governance, and the empty change closes cleanly
("nothing to review — HEAD already origin/main").
