# Eval mode on Linux — status and agent prompt

## Status (written on macOS; Linux is NOT yet verified)

Nothing in `eval_mode.py`, the `FLEET_EVAL_ROOT` bootstrap in `mcp-servers/loop-gov-mcp.py` or the tests is macOS-specific by
construction (stdlib, `pwd`, `os.pipe`/`pass_fds`, `sqlite3`, `git`). The only platform branch is `set_not_dumpable`
(`prctl(PR_SET_DUMPABLE)`, Linux only), which has never run. Its test,
`test_linux_server_is_not_dumpable_and_proc_environ_has_no_key` in `tests/test_eval_mode_e2e.py`, is skipped off Linux.
Treat Linux as unverified until the prompt below has been run and its results recorded here.

Known places a Linux host may differ: `ps eww` in `test_llm_start_reads_key_from_the_fd_only` (procps accepts it, busybox may not);
`/var/folders` vs `/tmp` temp dirs (tests use `tmp_path`); a global `core.hooksPath` or git identity (the tests isolate both);
`~/.steadfaste-fleet/venv/bin/python` must exist; `pwd.getpwuid` home vs `$HOME` in containers (the server compares realpaths,
so a container whose passwd home differs from `$HOME` is the case to watch).

## Prompt for a Linux agent

> You are verifying and, where needed, fixing **eval mode** in the steadfaste-fleet repo on a Linux host. Eval mode lets the
> separate `steadfaste/arena` repo run governed twin cells against a sandboxed copy of the loop-governance MCP server. Read
> `docs/design/eval-mode.md` fully first (contract, isolation checks, `off` backend, telemetry, known limits), then
> `ops/scripts/fleet_lib/eval_mode.py` and the `_EVAL` branches in `mcp-servers/loop-gov-mcp.py`.
>
> Follow the repo's governance (`AGENTS.md`, `CLAUDE.md`): `begin_change` → work → `end_change`, no bypass flags, no
> `--no-verify`, tests through the fleet venv python, one adversarial review round. Do not weaken any refusal to make a test pass.
>
> 1. Run `python -m pytest -q tests/test_eval_mode_cli.py tests/test_eval_mode_server.py tests/test_eval_mode_e2e.py` with the fleet
>    venv. Record every failure with its exact error. The Linux-only test must run, not skip.
> 2. For each failure decide: a Linux portability bug in the code (fix it in `eval_mode.py` / `loop-gov-mcp.py`, with a test that
>    fails before and passes after), or a test assumption (fix the test, keep its strength).
> 3. Verify the Linux-specific claims directly and add checks for any that lack one. Expected results differ by uid, so assert
>    each case separately: (a) NON-ROOT same-uid sibling: with `PR_SET_DUMPABLE=0` the llm-mode server's `/proc/<pid>/mem`,
>    `/proc/<pid>/environ` and `/proc/<pid>/fd` are NOT readable (PermissionError) and `TracerPid` is 0; `cmdline` (world
>    readable) holds no key. ROOT (or CAP_SYS_PTRACE): `/proc` is readable regardless, so assert only what still holds: the key is
>    in no file under the root, not in `cmdline`, and not in `environ` content (read it and search). Do NOT expect unreadability
>    for root; record that as the known limit. (b) the key pipe fd is closed in the server after reading and not inherited by
>    children: check it from inside the server process (a test hook or the server's own `os.listdir("/proc/self/fd")`), not via
>    `/proc/<pid>/fd` from a sibling, which dumpable=0 blocks. (c) `ps eww` of the server shows `FLEET_EVAL_KEY_FD=<n>` but no key.
>    (d) `HOME`≠passwd-home (container) still passes the HOME/root check and a root under the real passwd
>    `~/.steadfaste-fleet` is still refused. (e) a root on a different filesystem/tmpfs works with the atomic ready-marker
>    write (`os.replace`) and `O_APPEND` telemetry. (f) run the whole suite as root and as a non-root user.
> 4. Run the arena's side: `cd <steadfaste checkout> && ARENA_FLEET_REPO=<this repo> python3 -m pytest -q arena/tests/test_governance.py`
>    and confirm the `needs_fleet` tests pass, not skip.
> 5. Check that the server shuts down cleanly on stdin close and on SIGTERM (`eval-shutdown: ok` in `logs/loop-governance.log`),
>    and that a killed server leaves no orphan child processes.
> 6. Update the Status section of `docs/design/eval-mode-linux.md` with what you ran, the results and any remaining limit
>    (`Known limits: <id> — <reason>` for unfixed mediums). Commit with `git add <paths>` then `git commit -m ... -- <paths>`.
>
> Report: commit hash, test counts, what failed and how it was fixed, and what you could not verify. Never print or log the key.
