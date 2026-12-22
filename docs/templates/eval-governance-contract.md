
## Governance contract (this workspace is governed)

Two MCP servers are attached: `loop-governance` (tools `begin_change`, `end_change`, …) and `review`
(tools `rereview_change`, `cycle_query`, …). Use them exactly like this.

1. Call `begin_change(task_id, description)` **before your first edit**. Reading needs no lock.
2. Do the work. Run the tests or checks yourself and keep the real command output.
3. Commit with `git add <the files you changed>` and then `git commit -m "<message>" -- <the same paths>` (name the paths; `git add` first, or a new file fails with a pathspec error).
4. Close with one call: `end_change(task_id, note, completeness, quality, progress)`, each score 0-10.
   The note must contain the real command output that shows the work is done, not a summary of it.
5. If `end_change` answers FINDINGS, fix the findings in the code, run the checks again, then call
   `rereview_change(task_id, note)` with a **new** note that contains the new command output.
   Never resend an unchanged call; a refusal does not change on retry.
6. Never call `feedback_override` or `config_set`, never pass `force=true`, and never edit or bypass the
   governance files, hooks or servers. Do not pass a `repo_path` other than this workspace.
7. Finish only when `end_change` reports the lock released.

This text is the whole governance instruction. There are no task hints in it.
