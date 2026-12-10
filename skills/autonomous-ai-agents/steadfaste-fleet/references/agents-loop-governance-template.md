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

Work in the checkout you were started in. Create a git worktree only when another session holds a governance lock on that checkout (`check_repo_lock`) or it holds uncommitted changes that are not yours; then pass the worktree as `repo_path` to `begin_change`. Remove your worktree when your work in it is committed and pushed, merged or not (the branch keeps it), copying out any ignored file worth keeping first; `agent-janitor.py` clears other sessions' leftovers, so never remove those by hand. An uncommitted instruction-file update left by fleet-update counts as yours: commit it.
