# Lock Identity & Scoping Checks

## The lock has ONE owner — resolve which session actually holds it

`check_lock()` and `session_identity` resolve the *caller's* own lock by
session. A live lock created by a PREVIOUS session of the same agent (e.g. a
cycle started before a compaction/restart) therefore reads as `not mine`,
`ownership: none`, or `lock_state_unknown` — the tools answer about the caller,
not about who wrote the lock file. That is the mechanism working, not a
mismatch to fix.

Procedure when a live lock must be closed:

1. `check_lock()` — read `locks[]` (every live lock on disk: task_id,
   session_id, repo_path, heartbeat). It refreshes the heartbeat of the
   caller's own lock; the list shows all others.
2. `check_repo_lock(repo_path=...)` — definitive yes/no on whether a live lock
   covers a SPECIFIC repo. `covered: false` means: call `begin_change` before
   any write. Prefer this over interpreting the lock list when only one repo
   is in play.
3. When `locks[]` names a task_id whose session_id is NOT the caller's, read
   the lock file itself (`~/.steadfaste-fleet/state/.governance-<session>.json`)
   to confirm which session owns it before acting on it.
4. Close by the OWNER's session identity. `end_change(task_id=...)` resolves to
   the lock's own session; the caller's ambient session id never releases a
   peer's (or a previous-session's) lock.

## Stale-lock recovery is a takeover, not a release

A dead peer's lock is ended with `reclaim_dead_locks(apply=true)` — that ENDS
the dead session's lock and closes its cycles UNSCORED. Taking the work over is
a FRESH `begin_change` under your own name, with its own cycle and review.
Never edit the lock file to "clear" it, and never hand-write one.

## Scoping gates to the repo they govern

- A lock is scoped per git repo (`.governance-<session>.json` in the state dir;
  two repos govern independently).
- `check_repo_lock(repo_path)` is the per-repo probe; a refusal naming
  `live_lock_count` without a name is answered by reading the lock list, not by
  assuming the caller owns the only lock.
- The same scoping applies to enforcement gates: a gate fires only in the
  repo/workflow it protects.
