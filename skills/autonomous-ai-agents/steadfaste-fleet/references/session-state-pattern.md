<!-- Renamed from skills/autonomous-ai-agents/hermes-cortex/references/session-state-pattern.md in the 2026-11-12 hc→fleet brand sweep (commit 2dc01b0e); content predates the range. -->

# Session State: project_current_session.md

The `project_current_session.md` file at each repo root is the canonical session state persistence mechanism for steadfaste-fleet projects. It replaces the legacy hidden-directory session file.

## Why a Committed File

- Cron jobs that write to an old session path recreate its directory on every run, causing leftover artifacts even after cleanup
- Gitignored session files are invisible to collaborators and lost on machine migration
- `project_current_session.md` is committed to git — visible to all contributors, survives machine changes

## Setup Pattern

1. Create `project_current_session.md` at repo root with Moses's template (see steadfaste-fleet repo for example)
2. Point all cron job prompts that referenced an old session path at `project_current_session.md` instead
3. Remove the `session-manager` skill dependency from cron jobs (it hardcodes the old path)
4. Remove legacy one-shot `session-update-*` jobs that target the old path
5. Delete the old session directory after confirming no cron jobs recreate it

## Cron Job Pattern

```bash
# Create a recurring auto-save cron job:
hermes cron create \
  --name "auto-save-session" \
  --schedule "every 2h" \
  --prompt "Read project_current_session.md, check git activity, update the Recent Activity section." \
  --workdir /path/to/repo \
  --enabled_toolsets terminal,file
```

Key: toolsets should include `terminal` (for git commands) and `file` (for reading/writing the session file). No need for `session-manager` skill — the prompt is self-contained.

## Pitfalls

- **Cron jobs with old prompts will recreate the old directory on next run** — always update the prompt, not just delete the directory. Verify by checking the job's prompt_preview.
- **One-shot session-update jobs** created during active work sessions should be removed after their prompts are updated. They're easy to miss because they expire quietly.
