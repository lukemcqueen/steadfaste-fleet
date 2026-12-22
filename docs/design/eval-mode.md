# Eval mode — running the governance servers inside an arena cell

**Status:** implemented in four slices (this doc is slice 1). Orchestrator-only paths.
**Consumer:** the arena (`steadfaste/arena`: `governance.py`, `govserver.py`,
`tests/test_governance.py`; proposal `arena/docs/fleet-eval-mode-proposal.md`). The arena imports
nothing from this repo; it calls the CLI and the server below.
**Scope:** eval mode is only for a system that has the arena (the steadfaste eval app). Nothing
changes for a host that does not set `FLEET_EVAL_ROOT`.

Purpose: twin runs that differ only in governance — `none | fleet | fleet-noreview`
(`fleet-noreview` = same servers and tools, the review replaced by a recorded skip).

## 1. Contract

| Item | Call | Result |
|---|---|---|
| init | `<py> -I ops/scripts/fleet_lib/eval_mode.py init <root> --governed-repo <ws> [--deploy-home P]`, env `PATH=/usr/bin:/bin`, `LANG`, `HOME`=passwd home, `FLEET_EVAL_ROOT=<root>` | stdout: one JSON object with `fleet_commit` (40 hex). Exit 0, or non-zero + stderr reason |
| summarize | `<py> -I .../eval_mode.py summarize <root>` | read-only JSON (section 5) |
| server | `<py> -I mcp-servers/loop-gov-mcp.py --role loop-governance\|review` | MCP on stdio; `<root>/ready-<role>.json` (`{role,pid,nonce}`, atomic) once its start checks pass; any stale marker for the role is deleted *before* the checks; exit 3 + one stderr line `eval-start-refused: <reason>` on refusal, no marker. On stdin EOF or SIGTERM: exit 0 and append the line `eval-shutdown: ok` to `logs/loop-governance.log` (`eval-shutdown: error <Type>` and exit 1 if serving raised) |
| contract text | `docs/templates/eval-governance-contract.md` | appended by the arena to the workspace `CLAUDE.md`/`AGENTS.md` (sha256 recorded) |

Layout, set explicitly (not derived from `HOME/.steadfaste-fleet`): `<root>/{data,state,logs,tmp,templates}`
plus `eval-root.json` (`{"fleet_commit", "governed_repo", "deploy_home", "created"}`).
`data/loop-governance.db`, `data/loop-governance-config.json`, `data/session-embeddings.db`,
`state/` (locks, daemon stamp), `logs/loop-governance.log` (both roles), `logs/calls.jsonl`,
`templates/adversarial-reviewer-prompt.md`.

## 2. Decisions on the open points

- **`FLEET_EVAL_REFUSE_DEPLOY_HOME`**: refuse if the root (realpath), or any path eval mode derives from it,
  resolves under it. Independently and always, refuse a root under `<passwd home>/.steadfaste-fleet`
  (passwd home = `pwd.getpwuid`, never `$HOME`, which the arena sets to the root itself). `init` also takes
  `--deploy-home` and applies the same rule; the server reads the env var.
- **Closed cycle** (positive evidence, never "not PENDING"): `end_change` writes `{"event":"close","cycle_id":N}` to
  `calls.jsonl` only after its reply starts with `🔓 Governance session`. A cycle that was scored but whose close was
  refused (FINDINGS, REVIEW_INCOMPLETE) is *not* closed; it is reported as `cycles.refused_unclosed` and excluded from
  `closed` and from every mean.
- **Refusal detection** (the fleet never sets MCP `isError`): `begin_change` is refused unless the reply starts
  with `🔒 Governance session started` or `🔓⚠️ Governance session started` (a forced begin; also logged `forced`); `end_change` is refused unless it starts with `🔓 Governance session`.
  Success is detected positively because the refusing close (`FINDINGS`) happens *after* the cycle was scored,
  so "cycle still PENDING" would miss it. Every other tool: the reply text starts with `Error`, `❌`, `⏳`, `⛔`, `Cannot`, `No governance`, `Unknown tool` or `Tool '`
  — a **labelled heuristic**. A thrown handler exception counts as refused.
- **One log**: the review role logs to `logs/loop-governance.log` too (file path is the same for both roles).
- **`reviews.count`** = real verdicts (`CLEAN`, `FINDINGS`, …). `SKIPPED` rows (reviewer `eval-off`) are
  `reviews.skipped`. Closed cycles with no real-verdict review row = `closed_without_verdict`
  (covers `off`, size-skips and docs-only skips).

## 3. Isolation (server bootstrap, only when `FLEET_EVAL_ROOT` is set)

Runs at the top of `loop-gov-mcp.py`, before any directory is created or log opened. Refuses
(`eval-start-refused`, exit 3) unless **all** hold:

1. `realpath($HOME) == realpath($FLEET_EVAL_ROOT)` and the root is a directory containing `eval-root.json`.
2. The root is not under `<passwd home>/.steadfaste-fleet` nor `FLEET_EVAL_REFUSE_DEPLOY_HOME`.
3. `ADVERSARIAL_REVIEW_BACKEND` is `llm` or `off` (`agent` and `claude` spawn processes / the user's login: refused).
4. `fleet_lib` was imported from the tree that holds this file (`<tree>/ops/scripts/fleet_lib`), not a deployed copy.
5. Key handling: under `llm`, `FLEET_EVAL_KEY_FD` must be an open fd; it is read to EOF, closed, and held in a
   module variable returned by `_reviewer_api_key()`. It is **never** put in `os.environ` (git children inherit it).
   Bad or missing fd under `llm` = `invalid key fd`; an fd under `off` = refusal.
6. `realpath(FLEET_SESSION_REPO)` equals the `governed_repo` recorded in `eval-root.json`, is a git work tree whose
   `.git` is a directory inside it (a linked worktree shares refs, objects, config and hooks with another repo, so it
   is refused), and neither the work tree nor its git dir is under a refused home or the deploy home. `init` applies
   the same checks to `--governed-repo`.
7. None of `FLEET_DEPLOY_HOME`, `FLEET_REPO`, `FLEET_ENV_FILE`, `GIT_DIR`, `GIT_WORK_TREE`, `XDG_CONFIG_HOME` is set
   (each redirects a file the server reads or executes). The `~/.hermes/scripts` and `~/.steadfaste-fleet/scripts`
   `sys.path` additions are skipped in eval mode.
8. Under `llm`, `ADVERSARIAL_REVIEWER_MODEL` and `ADVERSARIAL_REVIEW_LIGHT_MODEL` are set (the server never runs `jev route`);
   under `off`, `_reviewer_model()` answers `eval-off`. `fleet_lib.models._FLEET_ROUTER_MODELS` is pointed at
   `<tree>/config/router-models.json` so `review_calls.estimated_cost_usd` is priced.
9. No reviewer-key variable (`ADVERSARIAL_REVIEW_API_KEY_ENV`'s value, `OPENROUTER_API_KEY`) is already in `os.environ`
   (it would reach git children): refuse rather than scrub.

Process hardening: `prctl(PR_SET_DUMPABLE, 0)` (Linux, via ctypes) is the first bootstrap action, before the key fd is read, so
the agent that spawned the server cannot read `/proc/<pid>/mem` or `/proc/<pid>/fd`. HTTP redirects are refused on the
reviewer call (the bearer header must not follow a 30x to another host). Logging uses a plain append `FileHandler`, not the
rotating one (two roles share the file; a rotation could lose the shutdown line).

Then every state path is repointed into the root (`LOOP_DB`, `CONFIG_PATH`, `CACHE_DB`, `GOVERNANCE_STATE_DIR`,
`DAEMON_STAMP`, the log dir, the review template = `<root>/templates/…`, not the workspace copy), and:

- `_run_cleanup` does nothing (`disk-cleanup --apply` sweeps real `/tmp`; `agent-janitor --apply` deletes workspace branches).
- `_embed` returns `None` (no localhost Ollama call). Triage is off.
- `_env_value` consults only `os.environ` (never `~/steadfaste-fleet/.env`, `~/.hermes/.env`).
- `config_set` is refused. Any `repo_path`/`workdir`/`repo` argument outside the governed repo is refused.
- The `claude`/`agent` backends are unreachable (refused at start; and `_reviewer_backend` is re-checked per call).

## 4. The `off` backend and telemetry

**`off`** (eval only; outside eval mode it stays refused as an unknown backend). The
plan-review gate and the per-blob gate are bypassed. The per-range gate (`_adversarial_review_gate`) runs its normal
risk/size classification first, so a change that `llm` would skip as simple or docs-only is skipped identically (a
`review_skip` event, no row); exactly where `llm` would call the model, `off` records an `adversarial_reviews` row with verdict
`SKIPPED`, reviewer `eval-off`, and continues. The twins therefore differ only in the model judge. The unknown-backend raise is
unreachable; every branch is keyed on the validated eval-mode flag, not on the backend string. The review receipt carries
`"verdict": "SKIPPED"` (not `CLEAN`) under `off`. Every other review entry point under `off` (`rereview_change`) answers a recorded `SKIPPED` reply and calls no backend. Scoring, lock release and the review receipt run
unchanged, so the only difference between `fleet` and `fleet-noreview` is the model judge.

**Telemetry** (eval only), append-only `<root>/logs/calls.jsonl`, one JSON object per line, written with one
`O_APPEND` write (both roles share the file); never tool arguments:

- `{"role","tool","refused","dur_s"}` per tool call (rule in section 2);
- `{"event":"close_refusal","reason":"FINDINGS|REVIEW_INCOMPLETE|…"}` from `_mark_close_refused`;
- `{"event":"review_skip","class":"simple|A0|…"}` where the size/risk skip is taken;
- `{"event":"review_call","dur_s"}` around each reviewer HTTP call (wall time; tokens and cost are in `review_calls`).

## 5. `summarize` output

`eval_root.fleet_commit`; `cycles` = `{}` on a fresh root else `{count, closed, pending, mean:{completeness,quality,progress,composite}}`
(`count` = all cycles, `closed` = cycles with a `close` event, `pending` = decision PENDING, `refused_unclosed` = scored, never closed; means over closed cycles only); `calls:{by_tool, refused_by_tool}`;
`close_refusals:{REASON:n}`; `reviews:{count, verdicts, skipped}`; `closed_without_verdict`;
`review_simple_skips`; `review_calls:{count, tokens, wall_s, estimated_cost_usd}`; `overrides`
(`user_overrode = 1`). `init` accepts the existing empty root the arena creates with `mkdir` first. Opens the DB `?mode=ro`; never writes; a missing DB/log reads as empty.

## 6. Fairness the arena must report

Review wall time (`review_calls.wall_s`) comes out of a governed cell's timeout. Changes under 50 lines /
3 files skip the review (`review_simple_skips`), so `fleet` and `fleet-noreview` behave identically there.
The contract text costs tokens. The reviewer must be a non-Claude model or the local stub (Claude runs on the
subscription only).

## 7. Known limits

- The key reaches the agent's *process tree* (the agent spawns the launcher). `PR_SET_DUMPABLE=0` closes `/proc` reads on Linux;
  a reviewer proxy outside the cell would remove the exposure entirely and is an arena-side decision. (Opus review, high 1)
- The root is the HOME of an agent-spawned process: if the agent's own sandbox can write the cell directory it can edit the DB,
  `calls.jsonl` and the markers. `init` records the reviewer-template sha256 in `eval-root.json` and the server checks it before
  each review; that detects accidental drift only, NOT a writer of the root (who can edit `eval-root.json` as well as the
  template). Protecting the root is the arena's job (keep it outside the agent's writable area).

- Reviewer key redaction: the key value is replaced by `[redacted]` in log records and in handler-exception replies,
  but the reviewer base URL is the arena's responsibility (it sets `ADVERSARIAL_REVIEW_BASE_URL`); the server does not
  validate where the key is sent. (ADV-16655-4, medium)

- Refusal detection for tools other than `begin_change`/`end_change` is a text heuristic.
- `begin_change(force=True)` is not blocked by the server; the contract forbids it and the arena sees it via `overrides`/transcript.
- A governed repo that is a linked worktree is always refused (it shares git state with another repo); the arena's workspaces are standalone clones.
- **The review gate judges the PUSH range (`origin/main..HEAD`).** A workspace with no `origin`, or whose `origin/main` is
  the root commit, has no push range: a change over 50 lines then closes with no review at all under `llm` (measured in
  `tests/test_eval_mode_e2e.py` while building the harness). The twin `off` arm records a SKIPPED row, so the arms
  differ in the record but not in what was judged. **The arena must give each governed workspace an `origin` with a
  base commit past the root**, or `llm` and `off` are the same cell.
- A change over 50 lines is judged per blob (`blob_reviews`, no cycle id). `summarize` counts those rows as real reviews
  (`reviews.blob_level`) and treats a closed cycle as judged when any exist; this is exact only for one change per cell.
- A commit made in the same second as `begin_change` counts as predating the cycle (second-resolution
  `rev-list --before`), so its diff is not measured. Real work is never that fast; the e2e test sleeps past it.
- `summarize` refuses (exit 2) on an unreadable calls log or a database that is locked or corrupt, instead of reading it as empty.

## 8. Slices

1. This doc + the contract template. 2. `fleet_lib/eval_mode.py` + `tests/test_eval_mode_cli.py`.
3. Server bootstrap/isolation + `tests/test_eval_mode_server.py`. 4. `off` backend + telemetry +
`tests/test_eval_mode_e2e.py` (stdio MCP against a local stub reviewer; no model, no spend).
Done when the arena's `needs_fleet` tests pass with `ARENA_FLEET_REPO` pointing at this tree.
