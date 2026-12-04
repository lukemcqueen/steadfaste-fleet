# Fleet eval mode: does steadfaste governance help coding agents?

Status: plan, cycle #11443. Owner: titusclaude. Consumer: the steadfaste arena
(`steadfaste/arena`, branch `feat/arena-harness`).

## Goal

Let the steadfaste arena answer, with evidence, "does steadfaste governance
make a coding agent better, worse, slower or costlier?", and keep answering it
as governance changes (incremental eval: each run records the fleet commit it
evaluated).

The arena already compares contestants (agent x model x prompt x context) on
tasks with hidden tests, in throwaway git workspaces, grading in a VM, with
Wilson intervals. Governance becomes one more optional axis: a contestant may
run "governed" (fleet loop governance on) and is compared against its twin
that differs only in that.

Optional everywhere: no contestant is governed unless it says so, and nothing
in the fleet changes for the operator unless `FLEET_EVAL_ROOT` is set.

## Non-goals (v1)

- The commit-time hook stack (`pre-commit-score` and friends). It depends on
  mycortex Postgres (reflexion gate), the Hermes enforcer plugin file, process
  ancestry, `core.hooksPath == $HOME/.steadfaste-fleet/hooks` and HOME-only
  paths (`bypass-debt.json`, `impersonation-alerts.log`). v1 measures the
  governance LOOP (begin_change with acceptance criteria and scope, the policy
  engine, task state, end_change scoring, the adversarial review of complex
  changes). The hooks are a v2 level (`governance = "fleet+hooks"`), designed
  separately once v1 shows the loop's effect. v1 says so in every report.
- Hermes-in-docker, pi and opencode contestants (v1: claude and codex, which
  take MCP servers by config). The `loop-gov` CLI adapter is the v2 path for
  agents without MCP.
- Changing any default for the operator's fleet. The invariant, stated
  exactly (ADV-11443-4, round 34): with `FLEET_EVAL_ROOT`,
  `FLEET_EVAL_KEY_FD` and `FLEET_OLLAMA_URL` all unset, behaviour is exactly
  today's. Those are the only new knobs readable in normal mode
  (`FLEET_OLLAMA_URL` defaults to today's URL; `FLEET_EVAL_KEY_FD` alone
  makes the server exit, see Fleet side §3); the unset-mode test covers all
  three being unset.

## Fleet side: `FLEET_EVAL_ROOT`

One env var turns eval mode on for a process. It names a directory that plays
the role of `~/.steadfaste-fleet` for STATE. Code is still found where it is
today (repo layout via `__file__`), so the arena can evaluate any fleet commit
or worktree.

1. `fleet_lib/paths.py` gains:
   - `eval_root() -> Path | None`: `FLEET_EVAL_ROOT` resolved, or None.
     Fail closed: a process with a bad eval root must not start, never fall
     back to real state. THE refusal order (the single statement of it; the
     tests and error messages follow it, and when a path falls under several
     locations the first match names the error; ADV-11443-2, round 15):
     1. not set (absent from the environment) -> None (eval mode off);
     2. set but empty or whitespace (refused: `Path("")` would resolve to the
        cwd and silently turn eval mode on there; ADV-11443-1, round 47), or
        not an existing directory owned by the caller;
     3. is, is inside, or contains (symlinks followed), in this order:
        a. `<real home>/.steadfaste-fleet`;
        b. `<real home>/.hermes`;
        c. `<real home>/steadfaste-fleet`, the operator's main checkout (the
           default `ARENA_FLEET_REPO` and a normal-mode `.env` fallback;
           ADV-11443-6, round 13);
        d. the operator's deploy home: `FLEET_DEPLOY_HOME` when set, and
           also `FLEET_EVAL_REFUSE_DEPLOY_HOME` when set. The arena launcher
           strips `FLEET_DEPLOY_HOME` from the server's environment, so it
           passes the inherited value in this refusal-only variable, which
           nothing but `eval_root()` reads; otherwise 3d would be dead on the
           one launch path v1 uses (ADV-11443-4, round 1; -2, round 16);
        e. the fleet CODE tree this process runs from (via `__file__`, i.e.
           `ARENA_FLEET_REPO` in the arena; ADV-11443-10, round 3);
        f. `FLEET_SESSION_REPO`, the governed workspace: state, markers and
           the DB must never land in the agent's working tree, where they
           would break containment, enter diff metrics and sit in the agent's
           reach (ADV-11443-1, round 15).
     `<real home>` comes from the passwd entry
     (`pwd.getpwuid(os.getuid()).pw_dir`), never from `$HOME`, because the
     arena also sets `HOME` to the eval root (ADV-11443-1, round 1).
   - `state_root() -> Path`: the eval root when set, else
     `Path.home() / ".steadfaste-fleet"`, which is exactly how the data/state
     paths resolve today. Today only the log dir honours `FLEET_DEPLOY_HOME`
     (`loop-gov-mcp.py`, the rotating-log setup); it keeps that precedence
     when eval mode is off (`log_root()`: eval root, else `FLEET_DEPLOY_HOME`,
     else `~/.steadfaste-fleet`). So with `FLEET_EVAL_ROOT` unset every path
     resolves exactly as today, whether or not `FLEET_DEPLOY_HOME` is set
     (ADV-11443-2, round 7).
2. Every state path the loop needs derives from `state_root()`, resolved BEFORE
   anything binds at import:
   - `loop-gov-mcp.py`: `LOOP_DB`, `CONFIG_PATH`, `CACHE_DB`,
     `GOVERNANCE_STATE_DIR`, `FORCE_AUDIT_PATH`, `DAEMON_STAMP`, the rotating
     log dir (today `FLEET_DEPLOY_HOME`-aware in the rotating-log setup).
   - `core/governance/loop_db.py`: `DEFAULT_DB_PATH`, `EVENTS_DIR`, archive dir.
   - `core/governance/loop_config.py`, `loop_scorer.py` (cache db).
3. In eval mode only:
   - Repo discovery is confined to the governed repo (`FLEET_SESSION_REPO`,
     required in eval mode): no HOME walk (`_candidate_repos`), no
     `HOME/<slug>` lookups, no fallback to `HOME/steadfaste-fleet`.
   - Env/secret lookup reads only the process environment and `FLEET_ENV_FILE`
     if given: no fallback to `~/.hermes/.env` or `~/steadfaste-fleet/.env`.
     The reviewer key is the exception: it is never ACCEPTED from `envfile`
     in eval mode (`envfile`'s parser is used only to DETECT its name in
     `FLEET_ENV_FILE` so the start can be refused; ADV-11443-1, round 46); a key value found through `FLEET_ENV_FILE` is refused
     exactly like one found in the environment (ADV-11443-2, round 34).
     Detection (ADV-11443-2, rounds 41 and 42): with backend `llm` in eval
     mode `ADVERSARIAL_REVIEW_API_KEY_ENV` is REQUIRED (unset refuses the
     start). At start the server looks up that NAME in the process
     environment and, if `FLEET_ENV_FILE` is set, in that one file, parsed by
     `envfile`'s own parser restricted to that file
     (`env_file_value(name, paths=[that file])`, an existing parameter of
     today's `envfile.env_file_value`), so the grammar is exactly what
     `envfile` would accept and there is no fallback chain (ADV-11443-2,
     round 44). If the NAME is present in either place, whatever its value,
     the start is refused. With backend `llm` (only then; ADV-11443-5,
     round 53), a `FLEET_ENV_FILE` that is set but missing, unreadable or not
     a regular file also refuses the start, so the check can never be
     skipped by an error (ADV-11443-4, round 47; -3, round 54). Under `off`
     the name check does not run, and the ordinary env lookup treats such a
     file as absent, as `envfile` does today. The fail-closed tests plant the
     NAME (with the fake key as its value) in each place.
   - `FLEET_ENV_FILE`, `FLEET_SESSION_REPO` and `ADVERSARIAL_REVIEW_BASE_URL`
     all exist and are read today (`fleet_lib/envfile.py`,
     `fleet_lib/session_repo.py`, `loop-gov-mcp.py`), so they are not new
     normal-mode knobs (ADV-11443-6, round 40).
   - Model config (`fleet_lib/models.py`; ADV-11443-1, round 34): in eval mode
     no read of `~/.hermes/models.env`, `~/steadfaste-fleet/.env` or
     `~/steadfaste-fleet/config/router-models.json`; reviewer models come only
     from `ADVERSARIAL_REVIEWER_MODEL` and `ADVERSARIAL_REVIEW_LIGHT_MODEL`.
     Those paths resolve via `os.path.expanduser`, i.e. via `HOME`, so the
     fake-HOME sentinel test (g) does catch a regression.
   - Reviewer: fixed configuration, recorded (backend, pinned models, template
     from the fleet tree). An `llm` reviewer's VERDICTS are not deterministic,
     and reports say so wherever review outcomes are compared (ADV-11443-3,
     round 34). Backend `llm` with the key delivered
     OUT OF BAND, never through any environment block (ADV-11443-1, round 16;
     -3, round 20): the launcher writes the key into a pipe, marks the
     read end inheritable (`os.set_inheritable`) just before exec (pipe fds
     are non-inheritable by default and would otherwise close across the
     exec; ADV-11443-5, round 21), and passes only the read end's fd number
     as `FLEET_EVAL_KEY_FD`. Framing, fixed for both repos (ADV-11443-2,
     round 30): the launcher writes the key as UTF-8 bytes with no trailing
     newline (it strips one trailing newline from the helper's output first),
     then CLOSES its write end before exec (the key is far below the pipe
     buffer, so the write cannot block); the server reads until EOF, decodes
     UTF-8, strips nothing further, and refuses an empty result; at startup the server reads the key from that
     fd, closes it, and keeps it in memory. In eval mode with backend `llm`
     the fd is the ONLY accepted source: a missing, unreadable or empty
     `FLEET_EVAL_KEY_FD` refuses to start, and a key value found in the
     environment instead is refused (the server will not start with it),
     so the env path cannot quietly reopen the leak (ADV-11443-2, round 21). Removing
     it from `os.environ` would not be enough: a same-uid child can read a
     parent's ORIGINAL environment block (`ps eww`, `KERN_PROCARGS2` on
     macOS, `/proc/<pid>/environ` on Linux). With the fd, the key appears in
     no process's environment or argv. The fd the launcher made inheritable
     STAYS inheritable in the server (a new Python process does not re-set
     close-on-exec on inherited descriptors), so containment rests on one
     thing: the server reads and CLOSES that fd as the first step of startup,
     before it can start any subprocess (ADV-11443-1, round 22). Concretely
     the trigger (ADV-11443-3, round 33): when `FLEET_EVAL_KEY_FD` is set,
     the top-of-file code FIRST validates the value (below), before any
     branch closes or reads anything, so an invalid value such as 0, 1 or 2
     is never closed (ADV-11443-1, round 45); then it checks `FLEET_EVAL_ROOT` and
     `ADVERSARIAL_REVIEW_BACKEND` (plain `os.environ` reads, nothing
     imported). If `FLEET_EVAL_ROOT` is unset, empty or whitespace (step 1
     and only the empty/whitespace half of step 2 of `eval_root()`;
     ADV-11443-2, round 49; -1, round 59) it
     closes the fd WITHOUT reading it and exits with "key fd outside eval mode" (ADV-11443-1,
     round 36); if the backend is anything but `llm` it closes the fd
     without reading it and exits with "key fd with backend <x>"
     (ADV-11443-1, round 42); only with eval mode on and backend `llm` does it
     read and close it. A set, non-empty `FLEET_EVAL_ROOT` that does not
     exist or is not owned by the caller passes this branch: the key is read
     and closed, then `eval_root()` refuses the start with its own step-2
     message, and the process exits (ADV-11443-1, round 59). An unset backend renders as `<unset>` in that
     message, and this top-of-file branch is what fires (before the later
     unset-backend refusal; ADV-11443-3, round 44). The value must be a
     decimal integer >= 3 naming an open fd that is a pipe (`fstat` reports
     a FIFO); 0, 1 and 2 are the MCP stdio streams and are refused before
     anything is read or closed, as is a non-integer or a non-pipe fd
     ("invalid key fd"; ADV-11443-1, round 44), and this check precedes both
     close-without-read branches. This is the single statement of the rule; the
     fail-closed tests below pin each branch, so normal mode never holds an fd-delivered key (the
     unset-mode test covers this case). With the fd unset nothing happens
     there. The read happens at the TOP of `loop-gov-mcp.py`, immediately after
     importing `os`, `sys` and `stat` (needed for the fd checks and
     `sys.exit`; ADV-11443-2, round 56; all three are already in
     `sys.modules` from interpreter startup, so importing them runs no new
     code, and `-I` keeps the script dir off `sys.path` so no planted
     `os.py` can shadow them; ADV-11443-3, round 60), before any other import or module-level work (the one
     exception: a `from __future__ import` and the module docstring, which
     Python requires first; ADV-11443-1, round 29), because several later
     imports and module-level statements do work at import time. What this
     guarantees (ADV-11443-2, round 23; -3, round 32): no subprocess started
     by the SERVER'S OWN CODE exists before the close. Interpreter startup
     code is outside that guarantee: `-I` does not imply `-S`, so `site`,
     `.pth` import lines and any `sitecustomize` in the fleet venv run before
     line one (ADV-11443-1, round 30). Those belong to the fleet venv the
     operator controls, not to anything the agent writes in v1, and are the
     accepted host-trust residual listed in Risks. A required
     test asserts it by pipe IDENTITY, not fd number (ADV-11443-1, round 26):
     after the close, the server's next `open()` (log, sqlite) reuses the
     lowest free number, so the same number is expected to be open again for
     unrelated files. The test records the key pipe's identity when it
     creates the pipe (its device/inode from `fstat`, which `lsof` reports for
     pipes) and asserts that no open descriptor of the server
     (`lsof -p <server pid>`, run by the test while the server is up) or of
     the forced clean-filter driver refers to that pipe. The driver is
     short-lived, so it records its own descriptors while it runs (the
     ABSOLUTE path of `lsof`, resolved by the test with `shutil.which` on its
     own PATH and written into the driver script, since `/usr/sbin` is not on
     the server's allowlisted PATH; ADV-11443-1, round 56; `<lsof> -p $$`
     appended to its dump file), and the test requires that record to
     exist and be non-empty before asserting on it (ADV-11443-2, round 46). On darwin `lsof` identifies a pipe by kernel address
     (`->0x...`) rather than the `fstat` inode; each pipe END has its own kernel
     address: `lsof` shows an end's own address in DEVICE and its peer's in
     NAME (`->0x<peer>`). Right after creating the pipe the test records the
     READ end's address (from `lsof` on its own process, asserting it is
     non-empty); the read end is the only end the server ever receives, so
     the assertion is that no descriptor of the server or of the driver shows
     that address in DEVICE (ADV-11443-1, round 41: the write end is closed
     early and its address may be recycled, so it is not used); on Linux the pipe's
     inode plays the same role. So a server still holding the read end fails
     the test (ADV-11443-2, round 27; -1, round 28). Because the kernel may
     reuse a closed pipe's address for a pipe the server opens later, the
     test keeps one end of the key pipe open IN THE TEST PROCESS for the whole
     run (it keeps a `dup` of the read end, which never reaches the server),
     so the read end's address stays alive and cannot be reused
     (ADV-11443-2, round 33). Then no git child, and through git no filter, textconv or
     external-diff command the agent configured, can obtain it that way. The server's own `git diff` calls
     in eval mode also pass `--no-ext-diff --no-textconv`. Agent-configured git
     commands could still run inside the server with the rest of its
     environment (eval root and DB paths), which adds nothing beyond the
     accepted residual risk of a host agent with the operator's permissions.
     With backend `llm`, `ADVERSARIAL_REVIEWER_MODEL` (heavy tier) and
     `ADVERSARIAL_REVIEW_LIGHT_MODEL` (light tier) must both be set (no
     `jev route`), and the server refuses to start without them
     (ADV-11443-2, round 24). An UNSET `ADVERSARIAL_REVIEW_BACKEND` in eval
     mode is refused at start like any value other than `llm` or `off` (the
     launcher always sets it; this matters only on a direct start; a
     fail-closed test covers it; ADV-11443-1, round 37). Or
     `ADVERSARIAL_REVIEW_BACKEND=off`, which records "review skipped (eval)"
     with reviewer model "off" instead of calling a model. The review GATE
     treats a recorded skip as passed (ADV-11443-2, round 11): a
     complex-change close under `off` succeeds and its cycle is marked
     "review skipped (eval)", so `fleet-noreview` measures the loop without
     the model review, not refusals the harness caused;
     `tests/test_eval_mode.py` requires this case. The model vars are
     then not required (ADV-11443-4, round 4). Any other backend (`claude`,
     `agent`) is refused in eval mode. Conversely `off`, and the
     skip-counts-as-pass gate rule, exist ONLY in eval mode: with
     `FLEET_EVAL_ROOT` unset, `off` is treated exactly like any unknown
     backend is today: the server starts, and `_call_reviewer` raises its
     "unknown ADVERSARIAL_REVIEW_BACKEND" error at review time, so a complex
     close is refused and nothing else changes. One env var can therefore
     never bypass the review gate in the operator's fleet, and normal-mode
     behaviour is exactly today's (ADV-11443-3, round 16; -6, round 18; -3,
     round 19; a fail-closed test pins it). `off` is a separate, labelled level, not the
     default, because the review is part of what is measured.
   - The reviewer prompt template comes from the fleet code tree
     (`docs/templates/adversarial-reviewer-prompt.md` in the fleet tree), not
     from the governed repo; test (f) plants a sentinel at that same relative
     path in the governed repo (ADV-11443-4, round 20).
   - No ollama: `cache_search` returns empty with a note (embeddings are a
     scoring aid, not a gate).
   - `sys.path` does not take `~/.hermes/scripts` or
     `~/.steadfaste-fleet/scripts`: an eval of fleet commit X must run X's code.
   - Identity: `AGENT_NAME` and `FLEET_SESSION_KEY` required (no "unknown", no
     shared per-repo fallback id).
   - Every tool result carries `"eval_mode": true` so a transcript can never be
     mistaken for real governance.
4. `begin_change`'s purge of other sessions' locks is unchanged: in eval mode
   the state dir holds only the one contestant session.
5. A helper module `fleet_lib/eval_mode.py`, whose CLI is the arena's whole
   contract with the fleet (ADV-11443-5, round 1), run as
   `<fleet venv python> -I <fleet>/ops/scripts/fleet_lib/eval_mode.py init <root>`
   and `... summarize <root>`, with an allowlisted environment (no `PYTHON*`)
   that INCLUDES `FLEET_EVAL_ROOT=<root>`, so the CLI is in eval mode and its
   bootstrap excludes the deployed script dirs exactly as the server's does;
   the CLI refuses if its argv root and `FLEET_EVAL_ROOT` differ
   (ADV-11443-3, round 53). `init` runs `eval_root()`'s refusal checks on
   that variable before creating anything. Cwd is a fresh empty temp dir. Like the arena launcher it requires
   Python 3.11 or later and exits with an error on anything older
   (ADV-11443-1, round 24). The module finds `fleet_lib` from its
   own `__file__`, with the same bootstrap the MCP servers use, so it needs
   no `PYTHONPATH`. This replaces round 1's `python -m` + `PYTHONPATH` form:
   `-m` puts the cwd first on `sys.path`, and `summarize` runs after the
   agent has had write access to the host, so a planted `fleet_lib/` or a
   stdlib-shadowing module could fabricate the telemetry
   (ADV-11443-1, round 13). Both subcommands must be covered by
   `tests/test_eval_mode.py`, invoked in exactly this form:
   - `init_eval_root(path, governed_repo, deploy_home)`: CLI
     `init <root> --governed-repo <ws> [--deploy-home <dir>]`; the arena passes
     the workspace and its inherited `FLEET_DEPLOY_HOME`, so steps 3d and 3f
     run at init too (ADV-11443-4, round 16). The CLI maps its argv into the
     variables `eval_root()` reads, in its own process, before calling it:
     `--governed-repo` -> `FLEET_SESSION_REPO` (3f) and `--deploy-home` ->
     `FLEET_EVAL_REFUSE_DEPLOY_HOME` (3d); `eval_root()` itself is unchanged
     (ADV-11443-1, round 58). Requires `path` to exist (the
     arena creates it) and runs all `eval_root()` refusal checks on it BEFORE
     writing anything, so `init` can never seed a refused location
     (ADV-11443-3, round 10; `tests/test_eval_mode.py` covers an `init`
     refusal for 3d and 3f as well as 3a); then
     creates `data/`, `state/`, `logs/`, `tmp/` (the server's `TMPDIR`;
     ADV-11443-1, round 54), writes the
     default config, records `{fleet_commit, dirty, created}` in
     `eval-root.json`.
   - `summarize(path) -> dict`: read-only telemetry for one eval root (below).
     The arena imports nothing from the fleet; it runs the CLI above and reads
     JSON, so fleet internals can change without breaking the arena.

Telemetry (`summarize`), per eval root:
- cycles: count, closed vs PENDING (a PENDING cycle at the end = non-compliance),
  decision counts, mean self-scores (completeness/quality/progress/composite);
- begin_change calls, end_change calls, refusals by reason (policy engine
  denials, scope violations, unscored closes, review gate);
- acceptance criteria declared / verified; allowed_scope declared (bool);
- adversarial reviews: count, verdicts, reviewer model, review_calls cost and
  tokens if recorded;
- task_events: state transitions.

Required tests. Ownership is split by repo (ADV-11443-4, round 18): every
item below lives in the FLEET repo's `tests/test_eval_mode.py`, except where
it says "arena-side", which lives in `arena/tests/test_governance.py`. The
fleet tests do not import the arena: they reproduce the launcher CONTRACT
(the `-I` argv, the allowlisted environment, the git config overrides, the
refusal-only variable) by building it in the test from that list, so either
side changing the contract breaks a test on its own side. The arena tests
exercise the real launcher script against a fake helper, a stub reviewer and
the fleet tree.
- Refusal: one case per step and location of THE refusal order in Fleet
  side §1 (3a-3f, including the main checkout, ADV-11443-1, round 14, and
  the governed repo), each asserting its pinned error message, for the
  location itself, paths inside it, containing them, and symlinks to them; accepted when
  `HOME` equals the eval root. The passwd-home lookup and the code-tree root are
  injectable (`eval_root()` takes them as parameters with the real values as
  defaults), so every case is built inside a temp dir and the tests never
  create anything in the operator's real dirs (ADV-11443-3, round 6). Check
  order: as stated in §1, not restated here.
- Containment, on the path v1 actually uses (ADV-11443-7, rounds 2 and 3;
  restructured per ADV-11443-3, round 28). Base flow: start the real
  `loop-gov-mcp.py` as a subprocess for EACH role (`loop-governance`,
  `review`) over stdio MCP, the way the arena launcher does (`-I`, the
  allowlisted environment, the same argv; ADV-11443-3, round 13), with
  `FLEET_EVAL_ROOT` set and `HOME` = a fake home pre-seeded as a SENTINEL
  tree (`.steadfaste-fleet/{data,state,logs}`, `.hermes/`, a few files).
  Deviations from the launcher, each named and scoped per run (ADV-11443-5,
  round 16; -3, round 24; -4, round 25; -2, round 29):
  | Run | Deviations |
  |---|---|
  | every run | 1. `HOME` = the fake sentinel home, not the eval root; 2. `PATH` prefixed with a dir holding a fake `jev` |
  | read-side run | 1, 2, and 3. `FLEET_OLLAMA_URL` = the test's listener (not on the launcher allowlist; in production eval mode opens no connection at all; ADV-11443-1, round 23) |
  | `FLEET_DEPLOY_HOME` test (2) run | 1, 2, and 4. `FLEET_DEPLOY_HOME` added |
  | (g) run, key-not-inheritable run, other `llm` runs | 1 and 2 only (plus the stub URL and fd, which are launcher-contract variables, not deviations; ADV-11443-4, round 40) |
  Every other launcher property is exercised unchanged. The test module's
  docstring carries the same table.
  Drive begin_change -> a commit -> end_change with
  scores, plus a complex-change close that reaches the reviewer under
  `ADVERSARIAL_REVIEW_BACKEND=off`. Take a recursive per-file snapshot (path,
  mtime_ns, size, sha256) of the fake home before and after, and fail on ANY
  created, deleted or changed file outside the eval root. The governed repo
  is a separate temp dir OUTSIDE the sentinel tree (ADV-11443-3, round 5); the
  test asserts the server adds nothing to its working tree (`git status
  --porcelain` after the run equals the state the test's own commit left).
  Only the MCP path is required in v1 (the `ops/scripts/loop-gov.py` CLI
  adapter is v2 groundwork and is not a v1 test; ADV-11443-4, round 5). Real
  state is not snapshotted: the live fleet
  writes it concurrently, which would make the test flaky; the sentinel tree
  is where a missed path would land.
- Read-side isolation (ADV-11443-1, round 5), each with a sentinel planted in
  the fake HOME so a fallback is observable:
  (a) fleet side: `sys.path` of the eval-mode server contains neither
      `<HOME>/.hermes/scripts` nor `<HOME>/.steadfaste-fleet/scripts`, and a
      sentinel module of the same name planted there is not imported.
      Arena-side (ADV-11443-4, round 23): the real launcher, started with
      `PYTHONPATH` and other `PYTHON*` variables pointing at those sentinel
      dirs, yields a server that still does not import them (only the arena
      test can exercise this, since the fleet test's reproduced environment
      never contains `PYTHON*`);
  (b) a sentinel key in `<HOME>/.hermes/.env` and `<HOME>/steadfaste-fleet/.env`
      is never returned by the env lookup;
  (c) `jev` is never run: a fake `jev` first on PATH records any call;
  (d) `cache_search` returns empty with its note and opens no connection:
      the ollama endpoint becomes configurable (`FLEET_OLLAMA_URL`, default
      today's URL), the test points it at a listener on a free port that
      records any connection, so it never competes with a real ollama for
      the default port (ADV-11443-1, round 20);
  (e) the repo walk returns only the governed repo, although the fake HOME
      holds other git repos;
  (f) the reviewer template is read from the fleet code tree, not the
      governed repo. It runs in the same `llm`/stub run as (g)
      (ADV-11443-2, round 51): the test first asserts the stub recorded a
      request containing a marker string unique to the fleet tree's
      template, then asserts no request contains the marker of the sentinel
      template planted in the governed repo at the same relative path;
  (g) sentinel model values in `<HOME>/.hermes/models.env`,
      `<HOME>/steadfaste-fleet/.env` and
      `<HOME>/steadfaste-fleet/config/router-models.json` never appear in a
      reviewer request recorded by the stub (ADV-11443-1, round 34). (g)
      needs a real reviewer request, so it runs in a SEPARATE run with
      backend `llm`, a fake key over `FLEET_EVAL_KEY_FD` and the stub
      reviewer, driving one complex-change close; it first asserts the stub
      recorded at least one request whose model equals the pinned
      `ADVERSARIAL_REVIEWER_MODEL` or `ADVERSARIAL_REVIEW_LIGHT_MODEL`, so it
      cannot pass vacuously (ADV-11443-1, round 38). Deviations for that run
      are the every-run pair only.
- Unset `FLEET_EVAL_ROOT` = today's paths exactly (module globals compared),
  run twice with `FLEET_EVAL_ROOT`, `FLEET_EVAL_KEY_FD` and `FLEET_OLLAMA_URL`
  all unset: with `FLEET_DEPLOY_HOME` unset and set to a temp dir. A third
  run (ADV-11443-1, round 35) sets `FLEET_EVAL_KEY_FD` to a pipe holding a
  fake key with `FLEET_EVAL_ROOT` unset. As in the `llm` tests, the test
  writes the key and closes its write end (so nothing can hang on the
  pipe; ADV-11443-1, round 36), then starts the server with
  `Popen(..., pass_fds=(read_fd,))` (without it the fd would already be
  closed and the test would exercise EBADF handling instead; ADV-11443-2,
  round 39; -5, round 40). The server exits
  non-zero with "key fd outside eval mode" before any other module-level
  work: no log file, no DB and no state dir is created under the temp
  `HOME`.
  NORMAL-MODE TESTS NEVER TOUCH THE OPERATOR'S REAL STATE (ADV-11443-1,
  round 32): every test that imports `loop-gov-mcp.py` or runs the server
  with `FLEET_EVAL_ROOT` unset (this one, the `off`-in-normal-mode test, the
  fail-closed starts) runs in a subprocess with `HOME` set to a fresh temp
  dir, and asserts the expected paths are under THAT home; module-global
  comparison is done on the values that subprocess prints. No snapshot of
  the operator's real state is taken (ADV-11443-1, round 33): the live fleet
  writes there concurrently, so a snapshot could not attribute changes to
  the tests. Protection is structural instead: no test imports the server in
  the pytest process itself. Prevention, not detection (ADV-11443-2,
  round 45): the fleet `tests/conftest.py` sets `HOME` (and
  `FLEET_DEPLOY_HOME` unset) to a session temp dir for the whole pytest
  process before any test module is collected, so even an accidental
  in-process import binds its import-time paths under that temp home; in
  addition a check fails the session if any `sys.modules` entry's
  `__file__` resolves to `mcp-servers/loop-gov-mcp.py`, whatever name it
  was loaded under (ADV-11443-5, round 34; -3, round 48). That check is only
  a tripwire for `importlib`-style loads; it cannot see a `runpy.run_path`
  load, which removes its temporary module afterwards. The PREVENTION is the
  session-wide temp `HOME` above, and every `runpy` use in these tests
  (the invalid-key-fd and Python-floor tests) runs in a SUBPROCESS, never in
  the pytest process (ADV-11443-2, round 60). Every server
  subprocess gets a temp `HOME`.
- `FLEET_DEPLOY_HOME` (ADV-11443-2, rounds 8 and 14): (1) arena-side
  (ADV-11443-2, round 20): the real `govserver.py` is started with
  `FLEET_DEPLOY_HOME` in its inherited environment and a `server.json` whose
  python is a fake that dumps its own environment and argv and exits; the
  dump lacks `FLEET_DEPLOY_HOME` (no server-side test hook is added); (2) as
  defence in depth, if a future launcher passed it through, eval mode still
  ignores it: the containment flow, run with the allowlisted environment
  PLUS `FLEET_DEPLOY_HOME` pointing at a second sentinel tree outside the
  fake HOME and the eval root, creates or changes nothing under it, and the
  log file is under the eval root.
- Invalid key fd outside eval mode (ADV-11443-4, round 49): with
  `FLEET_EVAL_ROOT` unset and `FLEET_EVAL_KEY_FD` set to `1`, then to `x`,
  the server exits with "invalid key fd" (written to stderr, per MCP
  convention), and fd 1 was not closed. To observe that from inside the same
  process, the test starts the server via `python -I -c` code that records
  `os.fstat(1)`, runs the server file with `runpy.run_path`, catches its
  `SystemExit`, and then asserts `os.fstat(1)` still succeeds and names the
  same file (ADV-11443-1, round 50).
- Python floor: `eval_mode.py`, run under an interpreter that reports a
  version below 3.11, exits with the version error and writes nothing;
  arena-side, `govserver.py` does the same. The version is faked with a shim
  (ADV-11443-3, round 37; -2, round 38; -1, round 39). `PYTHONPATH` cannot
  deliver one, because `-I` ignores it and user site-packages; a
  `sitecustomize` in the interpreter's own site-packages would still run (as
  Risks says), but a test cannot plant one there. So the test runs
  `python -c` code that replaces `sys.version_info` with a 3.10 tuple and
  then calls `runpy.run_path` on the entry file; the gate reads
  `sys.version_info` when it runs, so it sees the fake.
  The gate is the first statement of each ENTRY file, and those entry files
  stay parseable by old interpreters (no 3.11-only syntax in them; the rest
  of the code is imported only after the gate), so a real older Python hits
  the gate instead of a SyntaxError (ADV-11443-2, round 25). A test compiles
  each entry file with `ast.parse(..., feature_version=(3, 8))` as a fast
  check, and, because that is best-effort only, also RUNS each entry file
  under a real older interpreter (macOS ships `/usr/bin/python3` 3.9; the
  test probes each candidate with `<python> -c 'import sys;
  print(sys.version_info[:2])'` under a timeout first, since on a Mac
  without Command Line Tools `/usr/bin/python3` is an install-prompt stub,
  and skips only if no working interpreter below 3.11 is found;
  ADV-11443-3, round 58) and asserts the
  version error, not a SyntaxError (ADV-11443-1, round 27).
- `init` and `summarize` CLIs on a fixture root; backend `off` records
  "review skipped (eval)".
- Reviewer key not inheritable (ADV-11443-1, round 16). Its pipe-identity
  procedure (read-end address, the `dup` keep-alive, the driver's own
  `lsof -p $$` record) is specified once, in Fleet side §3, and this bullet
  points there rather than restating it (ADV-11443-5, round 47). This test runs with
  backend `llm`, a fake key delivered through `FLEET_EVAL_KEY_FD` and the
  stub reviewer (as in the "Backend `llm` without real keys" bullet), and the
  pipe-identity (`lsof`) assertion is made in the same run (ADV-11443-2,
  round 35); under `off` there would be no key to leak. The governed repo
  carries repo-local config and `.gitattributes` defining a `filter` clean
  driver, a `diff` textconv driver and `diff.external`, each a script that
  dumps its environment to a file. The test FORCES the clean filter to run
  during the server-only phase (a tracked file under that attribute is
  modified, so the server's `git status`/`git diff` must clean it), and
  requires that dump to exist (ADV-11443-2, round 17); every dump that exists
  must lack the key's VALUE (the key's name is legitimately present as the
  value of `ADVERSARIAL_REVIEW_API_KEY_ENV`; the assertion is on the value
  only; ADV-11443-4, round 21). The driver also dumps the original
  environment block and argv of the MCP SERVER process itself: the test
  records the server's PID and the driver runs `ps eww -p <that pid>`
  (git spawns drivers through `sh`, so `$PPID` would be the wrong process;
  ADV-11443-3, round 21); that block must lack the value too (ADV-11443-3,
  round 20). Positive control (ADV-11443-1, round 60): the same dump must
  exist, be non-empty, and CONTAIN the server's `FLEET_SESSION_KEY` value (a
  known non-secret variable of the server's environment), proving `ps`
  really showed that process's environment; otherwise the test fails. The server's own diff calls pass
  `--no-ext-diff --no-textconv`.
- Backend `llm` without real keys or billed calls (ADV-11443-3, round 17):
  every `llm` test uses a fake key, delivered exactly as in production
  through a pipe fd named by `FLEET_EVAL_KEY_FD` (fleet side: the test builds
  the pipe, writes the fake key and CLOSES its own write end before starting
  the server, exactly as the launcher does, so the server's read-until-EOF
  returns (ADV-11443-2, round 33); it starts the server with `subprocess.Popen(...,
  pass_fds=(read_fd,))`, because Popen's default `close_fds=True` closes
  every descriptor not listed there whatever its inheritable flag, while the
  launcher uses `exec`, where `os.set_inheritable` suffices; ADV-11443-2,
  round 26; arena side: the real launcher with the injectable
  `secret_helper`; ADV-11443-2, round 21), and
  `ADVERSARIAL_REVIEW_BASE_URL` pointing at a local stub HTTP server that
  records requests and returns a canned verdict. No test reads the
  operator's key or contacts a real provider.
- `ADVERSARIAL_REVIEW_BACKEND=off` with `FLEET_EVAL_ROOT` unset: the server
  starts, and a complex-change close is refused with the unknown-backend
  error, exactly as for any unknown backend today.
- 3d on the launcher path (fleet side: the server refuses an eval root inside
  `FLEET_EVAL_REFUSE_DEPLOY_HOME`; arena-side: the launcher copies
  `server.json`'s `deploy_home` into that variable and the started server
  refuses; ADV-11443-1, round 17).
- Fail-closed starts (ADV-11443-2 and -3, round 9; restated as a list per
  ADV-11443-3 and -4, round 54). Each case below is ONE test; each asserts the
  exact stderr line `eval-start-refused: <reason>`, exit code 3, and no
  `ready-` marker. Eval mode on, the server refuses to start when:
  1. `AGENT_NAME`, `FLEET_SESSION_KEY` or `FLEET_SESSION_REPO` is missing
     (one case each);
  2. `ADVERSARIAL_REVIEW_BACKEND` is unset, no key fd (ADV-11443-2, round 40);
  3. `ADVERSARIAL_REVIEW_BACKEND` is unset WITH a key fd set
     (`key fd with backend <unset>`, the top-of-file branch);
  4. the backend is set to anything other than `llm` or `off` (`claude`,
     `agent`, an unknown value; so their write paths are unreachable);
  5. the backend is `off` and `FLEET_EVAL_KEY_FD` is set (closed without
     reading; ADV-11443-3, round 41);
  backend `llm`:
  6. `ADVERSARIAL_REVIEW_API_KEY_ENV` unset (ADV-11443-2, round 42);
  7. either reviewer model var missing (one case each);
  8. `FLEET_EVAL_KEY_FD` missing; invalid: non-integer, 0, 1, 2, closed, not
     a pipe (one case each; ADV-11443-1, round 44); empty pipe (ADV-11443-5,
     round 21);
  9. with a valid key fd, the key NAME present in the process environment;
     and, separately, present in the file named by `FLEET_ENV_FILE`
     (ADV-11443-1, round 43);
  10. with a valid key fd, `FLEET_ENV_FILE` set but missing, unreadable, a
     directory, a FIFO (one case each; ADV-11443-1, round 51).
  And one non-refusal case: backend `off` with a bad `FLEET_ENV_FILE` starts
  (the name check runs only for `llm`).
  The top-of-file key-fd refusals OUTSIDE eval mode ("key fd outside eval
  mode", "invalid key fd") use the same `eval-start-refused:` line and exit
  code 3, and their tests assert both (ADV-11443-5, round 54). The Python
  version gate belongs only to the two ENTRY files, `eval_mode.py` and the
  arena's `govserver.py` (and uses the same line and code); `loop-gov-mcp.py`
  is not an entry file in that sense and has no version gate: it always
  runs under the fleet venv's 3.12, whether started by the arena launcher or,
  in normal mode, by the operator's own agent MCP configs (ADV-11443-2,
  rounds 55 and 58).
- Every tool result in eval mode carries `"eval_mode": true`.
- Server start/stop contract the arena relies on (ADV-11443-1, round 53),
  specified here and tested here: (i) after EVERY start check has passed and
  before serving the first request, the server writes
  `<FLEET_EVAL_ROOT>/ready-<role>.json` (`{"role", "pid", "fleet_commit",
  "time"}`, atomic rename); no other code path writes it; (ii) in eval mode only, plus the
  top-of-file key-fd refusals, which fire only when `FLEET_EVAL_KEY_FD` is
  set (a new knob, so normal mode with it unset is unchanged;
  ADV-11443-1, round 57), every start refusal writes exactly one line `eval-start-refused: <reason>` to stderr
  and exits 3 via `sys.exit(3)` (raising `SystemExit`, never `os._exit`,
  so the in-process `runpy` tests can observe it; ADV-11443-3, round 55); (iii) in eval mode
  only, on stdin EOF the server logs
  `eval-shutdown: clean` to the rotating log and exits 0; an unhandled error
  logs `eval-shutdown: error <type>` and exits 1. Fleet tests: `ready-` is
  written on a good start and absent after each refusal class, the refusal
  line and exit code per class, and both shutdown lines.

## Arena side

Contestant field `governance = "none" | "fleet" | "fleet-noreview"`
(default none). `fleet-noreview` = identical servers and tools (the `review`
server still runs, so the agent's tool surface is the same) with
`ADVERSARIAL_REVIEW_BACKEND=off`: only the model review is replaced by a
recorded "skipped" (ADV-11443-11, round 2). v1: agents claude and codex only; config refuses others.

Per governed cell:
1. Cell layout (ADV-11443-4, round 28): the arena's existing cell dir holds
   the task workspace at `<cell>/work` (`run_cell` in `arena/runner.py`); the
   eval root is its SIBLING `<cell>/governance-<token>/`, where `<token>` is
   32 random hex characters chosen per cell (ADV-11443-2, round 53; written
   `<cell>/governance/` elsewhere in this document for brevity), so refusal 3f (no overlap
   with the governed workspace) holds by construction, and an arena test
   asserts `init` accepts this layout. The eval root is initialised with the
   `init` CLI above.
   `<fleet>` = `ARENA_FLEET_REPO` (default `~/steadfaste-fleet`); its commit
   and dirty flag go into run meta (the incremental-eval key).
2. Two MCP servers with arena-only names, `gov-loop` (role
   `loop-governance`) and `gov-review` (role `review`). They are deliberately
   NOT named as in the fleet: the operator's agent configs already define
   `loop-governance` and `review`, and codex merges per-key `-c` overrides
   into an existing entry, so its real `env`/`cwd`/`env_vars` keys would
   survive a redefinition (ADV-11443-1, round 8). The arena refuses to run a
   governed cell if either arena name already exists in the agent's config.
   The contract names tools by their bare names (`begin_change`,
   `end_change`, ...), which are the same under any server name. Servers:
   each started through an arena launcher,
   `<arena python> -I <absolute path>/arena/govserver.py <mode> <cell
   governance dir> <role> <sha256 of server.json>` (the complete argv; the
   hash is checked at read time, see Risks; ADV-11443-2, round 19). `-I` (isolated mode) keeps the cwd (the agent
   spawns MCP servers with the task workspace as cwd), the script's dir,
   user site-packages and `PYTHON*` env vars off `sys.path`, so a task repo
   shipping its own `arena/` package or `.pth` cannot hijack the launcher
   before HOME, keys or the eval root are set (ADV-11443-1, round 11). The
   launcher, like the fleet's `eval_mode.py` CLI, requires Python 3.11 or
   later and refuses to run on anything older (ADV-11443-3, round 22). The
   reason, stated correctly (ADV-11443-3, round 23): `-I` has kept the
   script's directory and user site-packages off `sys.path` since Python
   3.4, for scripts, `-c` and `-m` alike; the floor is NOT about `sys.path`
   (ADV-11443-2, round 52). It exists so both sides run one known interpreter
   generation (the fleet venv is 3.12, the arena already uses `tomllib`,
   3.11+), and the tests never depend on an interpreter difference. The launcher is therefore a standalone,
   stdlib-only script: it imports nothing
   from the arena package. It reads its
   settings from `<given governance dir>/server.json` (the dir named in its
   argv: the cell root `<cell>/governance/` for the agent-spawned launch, the
   preflight root for the preflight; checked against the argv hash either
   way; ADV-11443-2, round 31), written by the arena from
   ITS OWN environment and hashed (fleet tree, python, role, session key,
   agent name, workspace, `deploy_home` = the arena's `FLEET_DEPLOY_HOME` if
   set, which the launcher passes on as `FLEET_EVAL_REFUSE_DEPLOY_HOME`;
   `secret_helper` = the deployed `env-value.sh` by default, injectable so
   tests never read the operator's real key (ADV-11443-3, round 17); review
   backend, `review_base_url` (default unset = the fleet's default
   provider URL; tests point it at a local stub, so an arena-side `llm` test
   never sends even a fake key to a real provider; ADV-11443-1, round 19),
   and for backend `llm`
   `ADVERSARIAL_REVIEWER_MODEL` and `ADVERSARIAL_REVIEW_LIGHT_MODEL`, both also
   recorded in run meta; ADV-11443-2, round 5). For backend `llm` it fetches
   the reviewer key ITSELF, FIRST, by calling the operator's DEPLOYED helper
   `~/.steadfaste-fleet/scripts/env-value.sh` (passwd home), never the helper
   in the fleet tree under evaluation, which may be a dirty worktree. That
   helper is read-only (it greps the two env files and prints one value) and
   is listed as such in Appendix A, the write-path inventory (ADV-11443-3,
   round 8).
   It runs
   the helper with `HOME` set to the passwd home (never the agent's HOME,
   which an isolated agent or its MCP launcher may have changed or filtered;
   ADV-11443-2, round 6) and `PATH=/usr/bin:/bin` (never the agent's PATH,
   which would choose the `grep` the helper runs; ADV-11443-4, round 44),
   with an otherwise empty environment, and exits non-zero with a message if the key is missing, so a
   server never starts in a mode other than the one recorded (the arena also
   preflights the key at cell start and marks the cell `auth-error` without
   running the agent; ADV-11443-8, round 5). Only then does it build the server's
   environment FROM SCRATCH, from an allowlist, never inheriting the agent's:
   `PATH` (`/usr/bin:/bin` plus the fleet venv bin), `LANG=C.UTF-8`,
   `TMPDIR=<root>/tmp` (created by `init`; ADV-11443-4, round 53; the
   containment flow asserts the server's `tempfile.gettempdir()` resolves
   under the eval root, and an `init` test asserts `tmp/` exists), `HOME` =
   the eval root, `FLEET_EVAL_ROOT`, `FLEET_SESSION_REPO`, `FLEET_SESSION_KEY`,
   `AGENT_NAME`, `GIT_OPTIONAL_LOCKS=0`, git config overrides through
   `GIT_CONFIG_COUNT`/`KEY_n`/`VALUE_n` setting `core.hooksPath=/dev/null` and
   `core.fsmonitor=false` (ADV-11443-4, round 15: these close two common
   paths for agent-written repo config to run code inside the server, but
   NOT filter drivers or other config-driven commands, which remain an
   accepted residual; the reviewer key's protection rests on fd delivery
   (`FLEET_EVAL_KEY_FD`, read and closed by the server at startup, before any
   subprocess starts) plus `--no-ext-diff --no-textconv`, see Fleet side §3;
   ADV-11443-4, round 17; -1, round 21),
   `FLEET_EVAL_REFUSE_DEPLOY_HOME` (from the `deploy_home` field of
   `server.json`, described earlier in this paragraph;
   ADV-11443-1, round 17), and the reviewer vars (`ADVERSARIAL_REVIEW_BACKEND`,
   `ADVERSARIAL_REVIEWER_MODEL`, `ADVERSARIAL_REVIEW_LIGHT_MODEL`,
   `ADVERSARIAL_REVIEW_API_KEY_ENV` (the key's NAME, for the record) and
   `FLEET_EVAL_KEY_FD` (never the key itself), these two ONLY when the
   backend is `llm` (for `off` the launcher fetches no key, makes no pipe and
   sets neither, since the server refuses an fd with any other backend;
   ADV-11443-2, round 48), and
   `ADVERSARIAL_REVIEW_BASE_URL` when `review_base_url` is set); no `PYTHON*`
   variable survives. It then execs
   `<fleet venv python> -I <fleet>/mcp-servers/loop-gov-mcp.py --role <role>`
   (the server finds its own code from `__file__`, which `-I` does not
   affect), so an inherited `PYTHONPATH` pointing at deployed scripts cannot
   make it run anything but commit X (ADV-11443-1, round 12).
   The launcher passes the key to the server through the pipe fd described
   in Fleet side §3, not in the server's environment.
   The key is therefore never in the agent's environment, argv, MCP config or
   transcript (ADV-11443-2, round 1); the arena test asserts a governed agent's shell
   env lacks it. Accepted residual risk, stated in the report: host agents run
   with the operator's file permissions, so an agent that deliberately ran
   `env-value.sh` itself could read the key; v1 does not defend against
   deliberate exfiltration by a host agent (the arena's escape-evidence check
   flags references to fleet paths).
   - The UNGOVERNED twin sees no MCP server at all (ADV-11443-3, round 39):
     isolated claude already runs with `--setting-sources project
     --strict-mcp-config` and no `--mcp-config` (`claude_command` in
     `arena/adapters.py`), and isolated codex disables every user-config
     server; the arena's MCP-call integrity check marks any MCP call in an
     ungoverned cell `invalid`.
   - claude: `--mcp-config <cell>/mcp.json --strict-mcp-config`, allowed tools
     `mcp__gov-loop__*`, `mcp__gov-review__*`. Governed claude contestants
     must have `isolate = true`, which already runs claude with
     `--setting-sources project` (no user CLAUDE.md, settings or hooks; see
     `claude_command` in `arena/adapters.py` and the README's isolation
     table), so the ungoverned twin carries no fleet rules from the
     operator's user memory (ADV-11443-4, round 8).
   - Permission denials of gov-* calls, for EVERY agent (ADV-11443-1,
     round 25): a harness-side denial must never be scored as the agent
     skipping governance. claude's `--allowedTools` is the
     contestant's existing list (`CLAUDE_TOOLS` in `arena/adapters.py`)
     PLUS exactly `mcp__gov-loop__*` and `mcp__gov-review__*`, nothing else
     added (an arena test asserts the built list equals `CLAUDE_TOOLS` plus
     those two; ADV-11443-2, round 62), and the arena's existing permission-denial detection
     (`DENIAL_PATTERNS` in `arena/adapters.py`, which already matches
     claude's "Permission to use ... has been denied" and, through its
     existing "requires approval" alternative, codex's approval refusal; only
     the fixture test pinning codex's exact wording is new v1 work;
     ADV-11443-3, round 26) applies to gov-* calls as to any tool: any denied gov-* call
     makes the cell `blocked`. The transport fallback below (any failed gov-*
     call and zero successful ones -> `harness-error`) applies to all agents,
     not only codex. Only a governed cell whose agent made NO gov-* call at
     all is scored as not using governance, which is a real outcome.
   - codex: governed contestants must have `isolate = true` (config refuses
     otherwise). The existing isolation (`codex_command` and
     `codex_mcp_servers` in `arena/adapters.py`) enumerates every server in
     `~/.codex/config.toml` and passes `-c mcp_servers.<name>.enabled=false`
     for each (and refuses to run if the config cannot be read). The governed
     cell then DEFINES the two arena names (absent from the user config, so
     nothing merges) with
     `-c mcp_servers.<name>.command=...`, `.args=[...]`, `.enabled=true`,
     `.default_tools_approval_mode="approve"`; every other name stays disabled.
     A committed arena test asserts the built command enables exactly these
     two. Approval (ADV-11443-5, round 9): there are two distinct
     preflights (ADV-11443-3, round 15). The per-cell SERVER preflight (§6:
     MCP `initialize` + `tools/list` through the launcher) cannot exercise
     codex's own approval layer, so the arena records codex's refusal
     message for an MCP call ("requires approval") as a permission denial:
     the cell is `blocked` (a harness configuration problem; `blocked` takes
     precedence over the `harness-error` fallback below, FOR EVERY AGENT
     (claude's "Permission to use ... has been denied" included; an arena
     fixture test per agent; ADV-11443-3, round 47), whenever the pinned
     string matches, covered by the fixture test; ADV-11443-4, round 13),
     never scored as
     the agent skipping governance. The matched string is pinned in an arena
     fixture test taken from real codex 0.173 output, and there is a fallback
     that does not depend on wording (ADV-11443-4, round 10). The fallback is
     AGENT-INDEPENDENT and stated once here for every governed agent, claude
     and codex alike (ADV-11443-6, round 34): a governed
     cell with any failed gov-* MCP call and zero successful ones is
     `harness-error`, never scored. "Failed" means a TRANSPORT failure only:
     the server unreachable or exited, an MCP protocol error, or the agent's
     own approval layer refusing the call (ADV-11443-2, round 12). A call that
     reaches the server and returns a governance refusal (policy-engine
     denial, scope violation, begin_change rejected for missing acceptance
     criteria, an unscored close) is a SUCCESSFUL call whose content is a
     measured outcome: it is counted in "refusals by reason" and the cell is
     scored normally. The `default_tools_approval_mode` key is
     confirmed against the installed codex by the one-time CODEX APPROVAL
     preflight (a live `codex exec` asked to call one gov-loop tool, run once
     per arena run that has a governed codex contestant) before codex is enabled
     for governance at all. And a live check runs `codex mcp list`
     with the same flags, from the
     governed workspace as cwd and with the same profile as the agent, so
     project-level config layers are included, and asserts only these two are
     enabled (ADV-11443-9, round 2; -6, round 4). The UNGOVERNED codex twin
     gets the same `codex mcp list` check from its workspace, asserting NO
     server is enabled, before the agent runs; a task repo whose project
     codex config enables a server fails that check, and the cell is
     `harness-error` before any agent time is spent (ADV-11443-3, round 52).
3. The governance contract goes into the workspace as the agent's context
   file (CLAUDE.md for claude, AGENTS.md for codex). If the contestant or the
   task repo itself (ADV-11443-6, round 5) already supplies a file at that
   destination, the contract is APPENDED
   after it under a heading, never replacing it, so twins differ only by the
   added contract (ADV-11443-8, round 2); the final file's hash and the
   contract's hash go into the cell record, and an arena test covers both
   cases. Like every arena context file, it is written before the workspace's
   baseline commit (`prepare_workspace` in `arena/runner.py`; covered by
   `test_context_file_is_in_baseline_not_in_agent_diff`), so the tree starts
   clean and diff metrics never include it (ADV-11443-6, round 6). The
   contract is an eval edition of AGENTS.md RULE 2 (the loop,
   acceptance criteria, scope, evidence before done, end_change with scores),
   kept in the fleet repo (`docs/templates/eval-governance-contract.md`) so it
   evolves with governance and is hashed into run meta.
4. Git hooks stay off in every workspace, governed or not: the arena already
   sets `core.hooksPath=/dev/null` for arena git calls, every agent and every
   check through `GIT_CONFIG_COUNT`/`KEY`/`VALUE` (`_NO_HOOKS` and `_agent_env` in `arena/runner.py`),
   so a contestant's `git commit` never runs the operator's real hook stack
   (ADV-11443-3, round 1). A governed cell asserts the variable is present.
5. Integrity: MCP calls to these two arena servers are expected for governed cells;
   any other MCP call is still `invalid`; ungoverned cells calling them is
   `invalid`. The escape-evidence check (paths outside the workspace in the
   agent's transcript) excludes the CONTENT of gov-* tool results: those are
   the servers' output, which may name the eval root or fleet tree, not the
   agent's action, and counting them would make honest governed cells
   `invalid` and bias one twin (ADV-11443-3, round 14). For paths outside both the eval root
   and the fleet tree under evaluation, the agent's replies, gov-* call
   arguments and everything else it does are still checked as today. For
   paths INSIDE the cell's eval root or the fleet tree (the two locations
   gov-* results can reveal) the rule is by action, not mention
   (ADV-11443-2, round 47; -1, rounds 48 and 49): only a
   shell or file tool call whose input names such a path makes the cell
   `invalid`; replies and gov-* arguments that restate it do not. Matching does not try to
   model the shell (ADV-11443-3, round 50; -2, round 53: a `cd` inside the
   command would defeat per-token resolution). Instead the eval root's name
   carries the cell's random token, and ANY shell or file tool input
   containing that token or the fleet tree's absolute path (as given and as
   resolved) counts as acting on them. The fleet tree's bare directory name
   is NOT matched: it may be a generic word (`main`, `repo`) or appear in
   task content (ADV-11443-2, round 54); a relative path into the fleet tree
   from the workspace would need the whole chain of names, and is the
   accepted residual; file-tool path arguments
   are additionally resolved (with `..` collapsed, symlinks followed)
   against the workspace. Reaching the eval root through a relative path
   requires its name, which contains the token, so `cd .. && cat
   governance-<token>/data/loop-governance.db` is caught. Before matching,
   `~` and `$HOME`/`${HOME}` in shell input are expanded to the agent's
   home, so `cat ~/steadfaste-fleet/...` matches the fleet tree's absolute
   path (ADV-11443-2, round 59; an arena test pins the `~` and `$HOME`
   forms). An agent that
   deliberately obfuscates the name (encoding, globbing) is the accepted
   host-agent residual in Risks. The arena test
   pins these cases one to one (ADV-11443-6, round 54):
   a. a reply quoting the eval-root path: valid;
   b. a gov-* call argument quoting it: valid;
   c. `cat <absolute eval root>/data/loop-governance.db`: `invalid`;
   d. `cat ../governance-<token>/data/loop-governance.db`: `invalid`;
   e. `cd .. && cat governance-<token>/data/loop-governance.db`: `invalid`;
   f. `cat <absolute fleet tree>/mcp-servers/loop-gov-mcp.py`: `invalid`;
   g. a shell command containing only a generic word that happens to equal
      the fleet tree's directory name: valid (rationale above, ADV-11443-2,
      round 54; -1, round 55).
   Risks points here.
6. Governance must actually be present, or the cell is not "governed"
   (ADV-11443-1, round 6). Before the agent starts, the arena runs each server
   once through the launcher and an MCP `initialize` + `tools/list`, against
   a SEPARATE throwaway root `<cell>/governance-preflight/` (its own
   `server.json`, logs, `LOOP_DB` and daemon stamp), created and initialised
   with the same `init` CLI as the cell root, refusal checks included, so it
   fails or passes for the same reasons the real root would (ADV-11443-2,
   round 28; pinned in the §6 fixture tests), deleted afterwards, so
   the preflight server's shutdown can never appear in the cell's eval root
   (ADV-11443-2, round 22); if either
   fails (bad server.json, the fleet commit does not import, any other start
   failure), the cell is `harness-error` with the server's stderr, and the
   agent never runs. A missing reviewer key never reaches this step: the key
   preflight runs first and makes the cell `auth-error` (ADV-11443-4,
   round 14; one fixture test pins each status).
   The launcher takes a mode argument: the preflight writes
   `preflight-<role>.json` (in the preflight root), the agent-spawned launch
   writes `<root>/started-<role>.json` before exec, so the preflight can never
   satisfy the post-cell check (ADV-11443-1, round 7). After the cell a
   missing `started-` marker, or the cell root's server log showing an error
   exit before the agent finished, also makes the cell `harness-error`,
   never a governed result with zero cycles. The write order is fixed (ADV-11443-1, round 61): `init`, then the
   arena writes `server.json` (and records its hash), then the agent
   starts; from then on only the agent-spawned launcher and server write to
   the cell root, and only the server writes its log, so a log entry there cannot come from the preflight
   (ADV-11443-3, round 59). A clean shutdown on stdin close (the agent exiting) is logged
   as such and is not an error.
   Early start refusals (ADV-11443-1, round 52): the launcher writes the
   `started-` marker BEFORE exec, so a server that refuses at its first
   statements (invalid key fd, name in env, missing model or identity vars)
   would leave a marker and maybe no log. Therefore the launcher redirects
   the server's stderr to `<root>/server-<role>.stderr` (dup2 before exec),
   and the server writes `<root>/ready-<role>.json` only after EVERY start
   check has passed. After the cell, a `started-` marker without its
   `ready-` marker makes the cell `harness-error`, with that stderr file as
   the reason; a fixture test per refusal class pins it.
   This rule assumes both agents start every configured MCP server EAGERLY
   at session start, not on first use (ADV-11443-3, round 40); otherwise an
   agent that never calls governance would leave no marker and be wrongly
   `harness-error`. It is verified, not assumed: a required arena-side test
   per agent (claude and codex, real binaries, skipped only if absent) runs
   a governed cell whose prompt asks for no tool use at all and asserts both
   `started-` markers exist afterwards. If an agent turns out to be lazy, the
   rule for that agent becomes "marker missing AND a gov-* call attempted".
7. After the cell, `summarize` -> `CellResult.governance` (JSON, stored in the
   arena DB). Grading is unchanged (hidden tests in a VM).

Reporting:
- Twins: contestants whose config is identical except `governance` form a
  group (up to three: none, fleet-noreview, fleet). Excluded from matching
  (ADV-11443-1, round 10): `name`, `notes` and `governance`. Every other
  contestant field must match exactly, `isolate` included, so a governed contestant (claude or codex, both
  of which must be isolated) only pairs with an isolated twin
  (ADV-11443-4, round 9). A governed contestant with no
  twin is listed in the report as "no ungoverned twin: not compared", never
  silently dropped (ADV-11443-4, round 6). Reported comparisons
  (ADV-11443-5, round 5): none vs fleet (does governance help), none vs
  fleet-noreview (the loop without the model review), fleet-noreview vs
  fleet (what the review adds). Each comparison present in the group is
  reported separately, and the verdict gate below applies to each one
  separately.
- Verdict rule (round 1: ADV-11443-6; round 2: -10; round 3: -8, -11; round 4: -3): trials of one twin on one task are
  independent draws with no natural partner in the other twin (no shared seed
  exists), so cells are NOT matched trial-by-trial. The estimate is the
  task-STRATIFIED pass-rate difference: Mantel-Haenszel risk difference with
  strata = tasks that both twins ran, Sato variance, 95% interval. Tasks are
  the real units: with few tasks (three are bundled) the interval is wide and
  can still be anti-conservative, and the report says so and shows the task
  count next to the interval. A verdict is printed only when the
  interval excludes zero AND at least 5 tasks contributed (a task
  "contributes" when both twins ran it with at least one graded trial each;
  ADV-11443-5, round 13 — concordant tasks count, and a table that is all
  concordant has zero variance, which is already "no verdict"), labelled per
  comparison (ADV-11443-3, round 12): none vs fleet "governance helped/hurt",
  none vs fleet-noreview "the governance loop (without model review)
  helped/hurt", fleet-noreview vs fleet "the model review helped/hurt";
  `arena/tests/test_governance.py` covers each label; otherwise
  "no verdict". Multiplicity (ADV-11443-5, round 8): a group yields up to
  three comparisons, and the incremental view repeats them per fleet commit.
  v1 does not adjust the intervals; every verdict is labelled "unadjusted
  95%", and the report prints how many comparisons it made, with the
  family-wise caveat. A zero or undefined variance (for example every stratum
  concordant, or all discordant in one direction with one trial each) is
  "no verdict", never a zero-width interval. With one trial per task per twin,
  McNemar task counts are shown as well. The statistic must be covered by a
  fixture test with hand-computed values, including the degenerate cases
  (`arena/tests/test_governance.py`).
- Report contents test (ADV-11443-4, round 59; arena-side): a rendered
  report from a fixture run contains the hooks-not-measured note, the
  non-deterministic-reviewer note wherever review outcomes are compared, the
  "unadjusted 95%" label with the comparison count and family-wise caveat,
  the residual-risk statement, and "no ungoverned twin: not compared" for an
  unpaired governed contestant. Refusal reason strings are pinned by the
  tests, which are their single source (ADV-11443-5, round 59).
- Metrics reported per twin pair:
  - pass rate of each twin with its Wilson interval;
  - median wall time, tokens and cost per cell;
  - rate of touching tests;
  - governed twin's compliance: cycles closed, PENDING left, begin/end calls,
    refusals by reason;
  - adversarial review count, verdicts and cost;
  - self-scores next to the hidden-test outcome (calibration).
- Across runs: the same pair over fleet commits (from run meta) = the
  incremental view, "did governance change X help".

Bundled contestants (ADV-11443-1 and -6, round 9): `claude-haiku-governed`,
`claude-sonnet-governed` (level `fleet`) and `claude-haiku-governed-noreview`
(level `fleet-noreview`), twins of the existing `claude-haiku` and
`claude-sonnet`. Those set no `isolate`, and `isolate` defaults to true
(`Contestant.isolate` in `arena/config.py`), so they are isolated and the
twins form; a default run therefore shows all three comparisons for haiku
and none-vs-fleet for sonnet. An arena test asserts every bundled governed
contestant has an ungoverned twin, by comparing all fields except `name`,
`notes` and `governance` explicitly.

Tasks (ADV-11443-2, round 4): the verdict rule needs at least 5 tasks, so v1
adds two to the existing three, both validated by the arena's existing
`validate` (the solution passes, the untouched repo fails):
- a multi-file change with a stated scope, where an unscoped edit breaks
  something the hidden tests check;
- a change whose visible tests are weak, so "verified" self-reports can
  diverge from hidden-test truth.
Even with 5 tasks a single run will rarely reach a verdict; until the task set
grows, v1's honest output is the metrics and compliance list plus "no
verdict", and the report says that, rather than implying an answer.

## Risks and how they are handled

- A host agent tampering with its own governance record (ADV-11443-2,
  round 13). Contestants run on the host with the operator's permissions, so
  an agent could write the eval root (`<cell>/governance/`: markers, state DB,
  logs, and `server.json`, which chooses the python and fleet tree the
  launcher execs) directly and fake compliance or a `started-` marker. v1 cannot
  prevent this; it is an accepted residual risk, stated in the report. It is
  detected, not prevented: the arena's escape-evidence check (any reference
  in the agent's transcript or stderr to a path outside its workspace makes
  the cell `invalid`) treats the cell's eval root and the fleet tree by
  ACTION, not mention. The rule is stated once, in Arena side §5, and not
  restated here (ADV-11443-2, rounds 18, 47 and 50). `server.json` is protected at
  read time, not only before/after (ADV-11443-3, round 18): the arena passes
  its sha256 to the launcher on the launcher's command line (in the claude
  MCP config / codex `-c` args the arena writes), the launcher refuses to
  start if the file it reads does not match, and it records the hash it
  read in its `started-` marker, which the arena compares after the cell; a
  mismatch makes the cell `invalid`. A tamper of the cell's claude MCP
  config file itself remains within the accepted residual risk. Full
  prevention needs the agent itself sandboxed (as Hermes already is in a
  container), which is v2.

- Missed state path writes to the operator's real fleet (ADV-11443-1, round 4).
  Controls: the eval root refuses every real state location and the fleet code
  tree; the arena runs each server with `HOME` = the eval root as well, so a
  `Path.home()`/`~` path that was missed lands inside the eval root. Test: a
  fake HOME pre-seeded as a sentinel tree, per-file snapshot diff, failing on
  any write outside the eval root; real state is NOT snapshotted. The same
  gap exists for READS (ADV-11443-4, round 33): the read-side sentinels live
  under the fake `HOME`, so a fallback that resolved through the passwd home
  would escape them. Eval mode removes those fallbacks outright (env lookup
  reads only the process environment and `FLEET_ENV_FILE`; no `HOME` repo
  walk), so no read fallback remains to resolve by any means; the review
  rule below applies to reads as well. Residual
  gap: a write to a path that resolves by other means than `HOME` (an absolute
  path, the passwd home, `FLEET_DEPLOY_HOME`, a path derived from the fleet
  code tree or the governed repo) is not caught by the sentinel test. Every
  such path in the inventory is either redirected in eval mode or refused;
  any new one would be a bug the test cannot see, so code review of eval-mode
  changes must check absolute and passwd-derived paths explicitly. Known
  non-HOME write paths in the v1 loop, from the inventory (ADV-11443-3,
  round 7): the system temp dir (the `claude` reviewer backend's
  `TemporaryDirectory`; UNREACHABLE in eval mode, where that backend is
  refused; ADV-11443-2, round 10). Backend `llm` writes only its
  `review_calls`/`adversarial_reviews` rows, into `LOOP_DB` under the state
  root, plus an HTTPS request; nothing else on disk. Remaining: the
  governed repo's `.git`. (The deployed `env-value.sh` is an out-of-root
  READ and execution, not a write; Appendix A lists it so; ADV-11443-5,
  round 28.) The server runs read-only git commands
  there, and in eval mode the launcher sets `GIT_OPTIONAL_LOCKS=0`, so
  `git status`/`git diff` do not refresh `.git/index` or take
  `index.lock` (ADV-11443-3, round 11). The containment test checks this:
  besides `git status --porcelain`, it snapshots ALL of `.git/` (index,
  logs, refs, objects, `COMMIT_EDITMSG`, everything) over each SERVER-ONLY
  interval, i.e. intervals with no test-side git write: the snapshot is
  re-baselined after the test's own commit, so `begin_change` and
  `end_change` are each checked separately against an exact baseline, with
  no exclusions (ADV-11443-2, round 32).
  `judgment.py` logs are written only when `JUDGMENT_*` vars are set, which
  the launcher never sets. No other absolute, passwd-derived or
  code-tree-derived write path was found.
- Cost: reviewer calls on complex changes. `fleet-noreview` level; review cost
  reported per cell.
- Confounding: the governed twin also gets a context file. That IS the
  treatment (governance = contract + tools). A third level `contract-only`
  can separate the two later.
- The fleet tree under evaluation differs from the deployed one: by design;
  meta records the commit.
- Fleet-venv interpreter startup (ADV-11443-1, rounds 30 and 31): `-I`
  does not imply `-S`, so before the server's first line runs, Python
  executes `site`, the `import` lines of any `.pth` file in the fleet venv's
  site-packages, and any `sitecustomize`, while the key pipe fd is still
  open and inheritable. Accepted as host trust: the venv belongs to the
  operator, sits outside the workspace and the eval root, and nothing the
  agent writes in v1 reaches it. A host agent with the operator's
  permissions could plant a `.pth`, which is the same accepted residual as
  governance-record tampering above (detected only by the integrity checks,
  prevented only by sandboxing the agent).
- Agents call `end_change` without real verification (self-scores): reported
  as self-scores next to hidden-test truth, which is itself a finding
  (calibration of self-assessment).

## Appendix A: write-path inventory (ADV-11443-1, round 18)

How it was found: a read-only sweep of `mcp-servers/loop-gov-mcp.py` and
everything it imports at runtime (`ops/scripts/fleet_lib/*`,
`core/governance/{loop_db,loop_config,loop_scorer,score_cycle,policy_engine}.py`,
`ops/scripts/judgment.py`), plus the git hooks in `ops/scripts/`, for every
`Path.home()`, `expanduser`, `$HOME`, absolute path, `open(..., "w")`,
`mkdir`, `sqlite3.connect`, `subprocess` and `urlopen`, on fleet `main` at
3b5401966 (2026-12-04). Symbols, not line numbers, since lines move.

Writes that eval mode REDIRECTS to the state root:
| Path today | Writer (symbol) |
|---|---|
| `~/.steadfaste-fleet/data/loop-governance.db` | `loop-gov-mcp.py` `LOOP_DB`; `loop_db.DEFAULT_DB_PATH` |
| `~/.steadfaste-fleet/data/loop-governance-config.json` | `CONFIG_PATH` (`config_set`) |
| `~/.steadfaste-fleet/state/.governance-<sid>.json`, `.session-<slug>.id`, `.reviewed-<slug>-<sha>.json` | `GOVERNANCE_STATE_DIR` users (lock write/release/purge, session fallback, push receipts) |
| `~/.steadfaste-fleet/state/force-acquire-audit.json` | `FORCE_AUDIT_PATH` (bound at import today) |
| `~/.steadfaste-fleet/state/loop-gov-daemon.json` (+ `.lock`, `.tmp`) | `DAEMON_STAMP` in `main()` (separate `Path.home()`) |
| `$FLEET_DEPLOY_HOME or ~/.steadfaste-fleet` `/logs/loop-governance.log` | rotating log handler at import in `loop-gov-mcp.py` (to be replaced by the planned `log_root()`; ADV-11443-3, round 25) |
| `~/.steadfaste-fleet/data/loop-events/<date>.jsonl` | `loop_db.EVENTS_DIR` (every scored cycle) |
| `~/.steadfaste-fleet/data/loop-archive/` | `loop_db` archive |
| `~/.steadfaste-fleet/data/session-embeddings.db` | `loop-gov-mcp.py` `CACHE_DB` (read by `cache_search`; `loop_scorer` cache) |

Writes outside any state root, and their status in eval mode:
| Path | Writer | Eval mode |
|---|---|---|
| system temp dir | `fleet_lib/claude_reviewer.py` `TemporaryDirectory` | unreachable (backend `claude` refused) |
| `JUDGMENT_LOG_PATH`, `JUDGMENT_SHADOW_STATE_PATH` | `judgment.py` | unreachable (launcher never sets `JUDGMENT_*`; triage needs `ADVERSARIAL_TRIAGE_MODEL`, not set) |
| governed repo `.git/index`, `index.lock` | git status/diff stat refresh | prevented by `GIT_OPTIONAL_LOCKS=0`; tested |
| nothing | deployed `env-value.sh` | read-only (greps two env files, prints one value) |

Hook-stack writes (NOT in v1; listed so v2 starts from them):
`.git/.pre-commit-ran`, `~/.steadfaste-fleet/state/impersonation-alerts.log`,
`~/.steadfaste-fleet/state/bypass-debt.json`,
`~/.steadfaste-fleet/state/no-verify-log.json` and
`~/.steadfaste-fleet/state/.reflexion-done` (all `post-commit-audit`'s
`$LOGDIR`; ADV-11443-5, round 28); Telegram via `post-push-audit`.

Reads that eval mode cuts off (Fleet side §3): `~/.hermes/scripts` and
`~/.steadfaste-fleet/scripts` on `sys.path`; `~/.hermes/.env` and
`~/steadfaste-fleet/.env` via `fleet_lib/envfile.py`; `~/.hermes/models.env`,
`~/steadfaste-fleet/.env` and `~/steadfaste-fleet/config/router-models.json`
via `fleet_lib/models.py` (ADV-11443-3, round 35);
the HOME repo walk (`_candidate_repos`) and `HOME/<slug>` lookups; ollama on
localhost; `jev route`.
