# Fresh sessions for managed coding work

Run the task through Fleet to enable automatic rotation.

```sh
fleet run codex --max-sessions 6 "Implement the approved migration and run its tests"
```

The supported names are `claude`, `codex`, `pi`, `hermes`, and `opencode`.
Each child works on one coherent milestone and returns the completed work, test
evidence, and its next step. Fleet verifies a new commit, a clean checkout, the
same branch, and a conclusive unlocked governance check before saving that
checkpoint and launching a fresh native session. The next child receives the
original task and the bounded checkpoint. Existing native transcripts are
retained. Completion output identifies what the child reported.

Fleet permits one managed run per checkout. It defaults to six sessions per
invocation and a 30-minute timeout per session. Change those limits with
`--max-sessions` and `--timeout` (seconds). The harness uses its normal account
and tool approvals. This applies to work started through `fleet run`.

When the session limit is reached at a verified boundary, recover the exact
checkpoint with `fleet run --resume RUN` in the same checkout and at the saved
commit. A crash, timeout, or invalid final checkpoint can leave an uncertain
attempt. Inspect the native transcript and the worktree first. After confirming
the child has ended, `fleet run --abandon RUN` retains the checkpoint and clears
the recovery hold. Start a new managed task with the confirmed remaining work.
