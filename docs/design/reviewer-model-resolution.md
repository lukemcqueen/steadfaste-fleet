# Reviewer model resolution — agent implementation guide

This is the canonical, current guide for changing or wiring a reviewer model. Read this before editing any reviewer consumer. **Do not pin a model slug in a consumer.** The default is routed; the constant is only the fail-closed safety net.

## Contract

`ops/scripts/fleet_lib/models.py` is the source of truth:

1. `get_reviewer_model()` uses the process environment's `ADVERSARIAL_REVIEWER_MODEL`, then the fleet env-file value, when either is set.
2. Otherwise, `get_reviewer_default()` calls `route_reviewer_model()`:
   - `jev route` classifies the fixed adversarial-review prompt into a tier and specialty.
   - The resolver reads that tier/specialty pool from `config/router-models.json` (falls back to that tier's `general` pool).
   - It walks the configured order, skips members matching `free_tier_policy.class` (currently the flash class), strips routing labels, and selects the first remaining member. Pool ordering is expected to put the cheapest relevant pro first; the resolver does not compute or sort prices itself.
3. Any routing failure returns the known-good `REVIEWER_MODEL_DEFAULT` (`deepseek/deepseek-v4-pro-0813`, the dated snapshot) and emits a warning for failures that would otherwise be silent. It must never fail open to a flash model or an unverified default.

Every reviewer call also records its measured cost: both recorders (`loop-gov-mcp.py` and `adversarial-review.py`) write `estimated_cost_usd` and `price_snapshot` beside the token counts in `review_calls`, priced by `fleet_lib.models.estimate_review_cost()` from `config/router-models.json` — the same table the daily scan refreshes. An unpriced model records NULL rather than a fabricated 0.

> ⚠️ **Measured failure mode 2026-12-02 (titus):** on a host with NO Jev key,
> `jev route` returns `{"routed": false, "reason": "Jev unavailable (no_key)", …}`
> (no `tier`/`specialty`), so the resolver fails closed to `REVIEWER_MODEL_DEFAULT` on
> EVERY review call — while the constant carried the undated `deepseek/deepseek-v4-pro`
> alias at 8× the dated `-0813` input price. The stderr WARNING is the only signal.
> Diagnosis: `jev doctor` (key presence) + the `review_calls.reviewer_model` column.
> Fixes: (a) host env `ADVERSARIAL_REVIEWER_MODEL=<dated-pin>` as an immediate stopgap
> (verified on titus 2026-12-02); (b) change the fleet constant to the dated pin so every
> no-key host fails closed cheap; (c) operator runs `jev setup-key` per host to restore
> routing to the cheapest routed pro (measured 11-30: hard/coding pool head
> `openai/gpt-6-luna`, several-fold cheaper, comparable verdicts). Record:
> `docs/evidence/model-cost-fixes-2026-12-02.md`.

The routed result is cached for 300 seconds so a close window uses one stable judge. The `jev route` subprocess timeout is 20 seconds.

## Consumer map and intentional exception

| Consumer | Resolution | Source |
|---|---|---|
| Close-gate heavy reviewer | `get_reviewer_model()` | `mcp-servers/loop-gov-mcp.py` (`_reviewer_model`) |
| Plan/adversarial reviewer | `get_reviewer_model()` | `ops/scripts/orch-bus/adversarial-review.py` |
| DeepSeek review MCP server | `get_reviewer_model()` | `mcp-servers/deepseek-review-mcp.py` (`DEFAULT_MODEL`) |
| Close-gate light-but-complex judge | `get_reviewer_default()` — routed default, **without** `ADVERSARIAL_REVIEWER_MODEL` override | `mcp-servers/loop-gov-mcp.py` (`_light_reviewer_model`) |
| Optional Pi agent-backend script | Direct `ADVERSARIAL_REVIEWER_MODEL` env var (required); does **not** import the shared resolver | `ops/scripts/manage/reviewer-agent-pi.sh` |

The Pi shell script is a separate opt-in `ADVERSARIAL_REVIEW_BACKEND=agent` adapter, not one of the Python consumers. Keep its required model variable documented; do not claim it automatically follows the routed resolver.

The light tier changes transport/budget, not the choice of a cheap judge. Its exclusion of the per-host override is deliberate and tested; do not replace `get_reviewer_default()` with `get_reviewer_model()` there without an explicit product decision and test updates.

## Safe change procedure

1. **State the desired behavior first**: which tiers/specialties, whether env overrides apply, the fallback, and whether flash remains prohibited. Keep the operator directive “FLASH SHOULD NOT BE THE REVIEWER DEFAULT” intact unless explicitly changed.
2. Edit the resolver/config seam in `fleet_lib/models.py` and/or `config/router-models.json`; update consumers to call the appropriate shared resolver. Do not add a second resolver or hardcode a model in an adapter.
3. Add/adjust hermetic tests in `tests/test_reviewer_route_model.py` for routing, flash-skip independent of pool order, malformed/missing route fallback, and env precedence. Preserve the light-tier contract in `tests/test_reviewer_model_default.py` and test consumer wiring in `tests/test_dry_reviewer_model.py` / `tests/test_deepseek_review_mcp.py`.
4. Run the focused files with the repository's supported test runner (`tests/run-tests.sh <test paths>`); then run the full suite when the change warrants it. Record existing failures separately and prove whether they predate the change.
5. Search all consumers and docs before closing: `get_reviewer_model`, `get_reviewer_default`, `REVIEWER_MODEL_DEFAULT`, and `ADVERSARIAL_REVIEWER_MODEL`. Update this guide and linked entry points in the same change. For operational code, follow the normal deploy/doctor/push gates; a committed source edit is not proof the deployed consumer uses it.

## Verification checklist

- [ ] Consumer calls the shared resolver; no model slug is newly pinned in that consumer.
- [ ] `ADVERSARIAL_REVIEWER_MODEL` override behavior is covered and documented.
- [ ] Routed pool skips the configured flash class even if flash is first.
- [ ] Every absent/invalid route and empty eligible pool fail closed to the constant.
- [ ] Light-tier override exception remains intentional, tested, and described.
- [ ] All consumers, tests, and agent-facing docs agree; no stale “one-line constant edit” claim remains.
- [ ] Tests and (when applicable) deployed-path verification are reported with actual output.

## Maintained entry points

- `AGENTS.md` Rule 31 and `CLAUDE.md` Rule 11 — agent instructions.
- `docs/env-vars.md` — environment-variable contract and override name.
- `docs/external/mcp-adversarial-review.md` — MCP consumer behavior.
- `docs/runbooks/review-triage-system-one.md` — backend and tiering behavior.
- `ops/install/harnesses/pi/ADDON-deepseek-mcp.md` — Pi MCP adapter.
- `skills/devops/hermes-model-config/SKILL.md`, `skills/devops/loop-governance/SKILL.md`, and `skills/devops/governance-closeout/` — procedural guidance.

These point here for the complete contract; update this guide first when behavior changes, then keep their short summaries accurate.
