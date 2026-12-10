# Plan — one model selection and routing layer for every agent

## Goal (operator, 2026-12-10)
Any agent (Claude Code, Codex, Hermes, Pi, opencode, ...) can be pointed at any
supported provider and that provider's models. Switching is one command. The same
routing algorithm then picks the model, automatically or from a hand-set list.
Agent differences live only in the agent integration.

## Today (read from the repo and this host)
Several separate mechanisms:
1. Session/cron model: SESSION_MODEL env, fleet .env, then `baseline` in
   config/router-models.json (fleet_lib/models.py). Used by codex-fleet,
   opencode-fleet, fleet-gateway, the Hermes materializer. Assumes OpenRouter.
2. Per-turn routing: tiers simple/medium/hard x specialty in router-models.json,
   written to $HERMES_HOME/jev/routing.json. Hermes only. OpenRouter ids only.
3. Claude Code: `jev lane` small/medium/high/escalate to haiku/sonnet/opus, in
   ~/.claude/agents files owned by the hermes-jev-skills installer, plus
   CLAUDE_CODE_SUBAGENT_MODEL set by our installer.
4. Reviewer: ADVERSARIAL_REVIEWER_MODEL or a walk over the OpenRouter pools,
   flash-class skipped in code; the env override is not checked against that rule.

## Design
Two independent settings: **agent** (the harness) and **provider** (who serves the
model). Hermes is an agent, not a provider.

- **One tier ladder:** small, medium, high, escalate (each a model plus effort),
  optional specialty override. Mapping: simple to small, medium to medium, hard to
  high. escalate is new; on OpenRouter it starts as a copy of the hard list.
- **Provider catalog** (in the repo): per provider (openrouter, anthropic, openai,
  local), an ordered model list per tier and `mode: manual | auto`.
  - manual: your list, never rewritten by any job.
  - auto: a deterministic script (no model editing files) re-orders by price within
    the ceilings and writes a generated file. Only for per-token providers; a
    subscription has no per-token price.
  - Defaults: openrouter auto; anthropic, openai and local manual.
- **Choice, per coding agent type** (operator question, 2026-12-10): fleet-wide
  defaults per agent in the repo (claude-code: anthropic, hermes: openrouter, ...), and
  an optional per-machine override in ~/.steadfaste-fleet/models.json (JSON: the launchers run without PyYAML). Order: this
  machine's agent entry, then this machine's default (`use` without --agent), then the
  fleet's agent entry, then the fleet default.
  `fleet model use openrouter --agent claude-code` changes this machine; `--fleet`
  changes the repo default (committed like any change). `fleet model status` shows
  each agent's provider and where it came from; `fleet model explain --agent codex
  --tier high` shows the pick. Takes effect on the next session.
- **Resolver** (fleet_lib, no Hermes): (agent, tier, specialty, role) returns
  provider, model, effort. Jev only classifies the work into a tier; the fleet maps
  tier to model. If Jev is unavailable: keep the current model, or the provider's
  medium tier when there is none yet (session start, cron), and log it.
- **Agent adapter** (declared in harnesses/registry.yaml): which providers the agent
  accepts, how to apply a choice (env, config file, --model), and how finely it can
  route: per turn (hook), per delegated subtask, or per session start. An unsupported
  pair, or a provider whose key is missing, is refused by `fleet model use` with the
  reason, never silently ignored.
- **Roles:** reviewer (and later cron) has its own provider setting, so switching your
  coding provider does not silently change the judge. The weak-model ban applies to
  every reviewer source, including overrides.
- Keys stay in the .env file; the choice file holds no secrets.

## Phases (each ships alone, rollback = revert)
1. Resolver and catalog whose defaults reproduce today's picks exactly (parity test against a
   pinned snapshot; automatic re-ordering stays off until parity passes). One
   deliberate change, with its own test: the reviewer ban now covers overrides.
2. `fleet model` command.
3. Adapters: Claude Code, Codex, Hermes, then Pi and opencode. Each is proven with a
   real tool-using session per provider before it is listed as supported.
4. Move gateway, crons and reviewer to the resolver; delete the old paths and the
   market scan's ability to edit settings.
Phases 1 and 2 are built (config/model-catalog.json, fleet_lib/model_select.py,
`fleet model` in fleet_lib/model_cli.py). No agent applies a choice until phases 3
and 4. The command is not on PATH: run ~/.steadfaste-fleet/scripts/fleet model.

This is the model-settings part of phase 1 of docs/plans/off-hermes.md.

## Limits to state up front
- Claude Code on OpenRouter needs a base-URL and key override. Not tried here;
  non-Claude models may mishandle its tools, and billing moves from subscription to
  per token. Claude-models-on-OpenRouter is the safer first step.
- Claude Code cannot swap its main model on each turn; it routes at session start and
  on delegated subtasks. Which other agents can route per turn is unverified.
- The jev installer owns the lane agent files; the adapter must take them over or
  generate beside them, or a jev update undoes the choice.

## Decisions for the operator
- Four tiers (small/medium/high/escalate) as the common ladder? Recommended.
- Reviewer pinned to its own provider setting? Recommended.
- (Resolved) Choice is per agent type: fleet default, per-machine override.
