# Coding-agent context budget

Fleet's [context policy](../../ops/scripts/fleet_lib/context_budget.json)
targets 200,000 active input tokens where the native harness supports an
absolute trigger. A model's smaller native context limit takes precedence.
Compaction summarizes earlier context and retains the session. It has an
inference cost of its own, so it should leave enough room for several more
requests to benefit.

| Harness | Fleet adapter |
| --- | --- |
| Claude Code | The usage-default installer sets `CLAUDE_CODE_AUTO_COMPACT_WINDOW`. It keeps an explicitly smaller cap. |
| Codex | The installer fills an unset `model_auto_compact_token_limit` through Codex's config API. It keeps explicitly configured limits and scopes. The write is conditional on the version of the user config read by the installer. |
| Pi | The Fleet extension checks context when the agent settles. It requests native compaction only at or above the Fleet cap on a larger model window. A five-minute retry interval bounds low-yield or failed summaries. |
| Hermes | The installer sets `compression.threshold_tokens` through `hermes config set` and reads it back. It keeps a smaller cap. An existing `SOFT_SESSION_CAP_TOKENS` override still takes precedence. |
| OpenCode | The installer enables native auto-compaction by default and uses a 20% buffer on V2 when no buffer is configured. V1 uses its native reserve. The buffer is relative to the model window and can compact earlier or later than the absolute Fleet cap. |

Fleet update applies these defaults for installed, enabled harnesses.
Codex and Hermes also register their standalone installers for `fleet install`.
A Codex installation can skip adding the Fleet default by setting
`FLEET_CODEX_AUTO_COMPACT=0` for that installation. An already configured
native value remains in effect. Uninstall leaves native settings in place because
Fleet does not track which individual settings the operator changed.

At a verified milestone, save the current goal, constraints, completed
work, exact test or review evidence, and next unfinished step in a Fleet
session checkpoint. Use that checkpoint as the handoff when another chunk
starts. Keep a continuous context for work that still depends on the same
unresolved diagnosis. Fleet's automatic trigger compacts existing sessions.
Starting a separate session from a verified milestone remains a separate
operation.

Run `fleet-test.sh --dry-run` to inspect individual test-selection reasons.
A normal run prints the selection verdict and full-run reasons, then runs
the same selected tests. The internal JSON result still carries all paths.
