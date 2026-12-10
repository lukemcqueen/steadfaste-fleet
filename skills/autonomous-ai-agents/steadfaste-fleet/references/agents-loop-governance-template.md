<!-- Renamed from skills/autonomous-ai-agents/hermes-cortex/references/agents-loop-governance-template.md in the 2026-11-12 hc→fleet brand sweep (commit 2dc01b0e); content predates the range. -->

# Template Reference: AGENTS-loop-governance.md

A standalone template for adopting loop-governance scoring in any project's
`AGENTS.md` is available in the steadfaste-fleet repo at:

`docs/templates/AGENTS-loop-governance.md`

## When to use

- You're setting up a new project and want loop-governance integration
- You're adopting steadfaste-fleet's scoring system in an existing project
- You need a lightweight drop-in section for AGENTS.md without copying the
  entire steadfaste-fleet AGENTS.md

## What it covers

- The "Score every change" rule with MCP dual-path (MCP tools for agents, CLI for hooks/scripts)
- Session initialization sequence (config_show + cycle_stats + cache_search)
- Multi-file change scoring guidance
- Troubleshooting table for common scoring failures
- Setup instructions (setup.sh, hermes mcp add, ollama pull, install-score-hook)

## Worktrees

Work in the checkout you were started in. Create a git worktree only when another session holds a governance lock on that checkout (`check_repo_lock`) or it holds uncommitted changes that are not yours; then pass the worktree as `repo_path` to `begin_change`. Remove a worktree you created as soon as its work is committed, pushed and the tree is clean; the branch stays, so do not wait for it to land. First keep or move any ignored file that exists only there (data, logs, results). Never remove another session's worktree without asking. An uncommitted instruction-file update left by fleet-update counts as yours: commit it.
