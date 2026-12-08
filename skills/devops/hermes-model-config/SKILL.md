---
name: hermes-model-config
description: "Use when sessions run the wrong model or config regresses."
version: 1.0.0
category: devops
author: Titus
license: MIT
platforms: [linux, macos]
---
<!-- Backport provenance (deployed -> repo): the DEPLOYED copy of this file carried
     lessons the repo lacked. Every repo-only line it would drop was checked by phrase
     match and is a reflow or a deliberate CORRECTION, so the direction is
     deployed -> repo. Everything below is the deployed lesson copied verbatim, plus this
     note; it was NOT authored in the backport range that landed it.
     SECOND backport the same day (2026-11-16, model-servability / selector-value
     work): further lessons again lived only in the deployed copy — the
     upstream-servability mechanism (now references/model-upstream-servability.md),
     the CORRECTED acceptance recipe (`Fallback activated` + `Turn ended: …
     model=<SERVED>`, NOT the `conversation turn:` line, which prints the
     CONFIGURED model), and the CORRECTED latency claim (percentiles are
     auth-only; the free feed gives availability). Repo-only lines dropped in this
     pass were checked by phrase match and are superseded IN PLACE, not lost. -->

# Hermes Model & Provider Config

**Trigger:** "sessions use the wrong model", "model is X but should be Y",
deepseek-chat/deepseek-flash questions, `⚠ Deprecated .env settings detected`
warning, cron model overrides, model.default regressions after `hermes update`.

## Fleet model convention (the MECHANISM is the rule — the ids move)

- **Regular sessions run whatever `config.yaml model.default` says.** Read it
  with `hermes config get model.default`; never assume an incumbent id and
  never trust a doc/skill that names one (this section used to name a model;
  it rots). **On a fleet host `model.default` is a MATERIALIZED artifact, not
  the authority.** `ops/scripts/fleet_lib/models.py` resolves the session target
  (process env `SESSION_MODEL` → per-host `.env` `SESSION_MODEL` →
  `config/router-models.json` `baseline`, label-stripped), and
  `ops/scripts/manage/materialize-fleet-model.sh` — run by `fleet-update.sh` on
  every host — writes that result with `hermes config set`. So a session model
  that DISAGREES with the router `baseline` is a per-host OVERRIDE rather than a
  hand-set value: chase the override (step 1b) before reasoning about the model.
  `hermes config set` is the correct tool for a bare host with no such owner, or
  to repair a label. Never hand-edit config.yaml.
- **Never hardcode a model id in a script, doc, or skill — resolve it.** The
  canonical Python reviewer contract is in [`docs/design/reviewer-model-resolution.md`](../../../docs/design/reviewer-model-resolution.md): `get_reviewer_model()` applies process env → env-file override → routed default → fail-closed `REVIEWER_MODEL_DEFAULT`. Consumers must not pin a current slug; a consumer that cannot resolve the reviewer must FAIL CLOSED, never default silently. A separate adapter must explicitly document its exception. When changing routing, survey consumers, pools, pricing, tests, env templates, and docs rather than sweeping old slugs blindly.
- **Sweep the OVERRIDES, and find which one WINS.** Heavy-review selection is process env → env-file value → routed default → fail-closed constant. The light-but-complex close tier deliberately calls `get_reviewer_default()` instead, so it uses the routed default while ignoring `ADVERSARIAL_REVIEWER_MODEL`; the tiers may therefore intentionally choose different judges. Preserve this distinction and the tests unless the operator explicitly changes the contract. Settle read semantics from the running system, not a doc: the env file is re-read on every call (no restart needed) UNLESS the name is present in the live process's own environment, so check `/proc/<pid>/environ` before believing a file edit took effect. Two docs disagreeing about whether a restart is required is itself a finding to fix.
- **Before touching ANY reviewer-model knob, check the backend switch —
  `ADVERSARIAL_REVIEW_BACKEND`.** The fleet's reviewer surfaces (close-gate heavy AND
  light tiers in `loop-gov-mcp.py _call_reviewer`; plan review in
  `adversarial-review.py _call_model`) dispatch on THIS one variable. `claude` is the
  standing operator rule: every tier runs on the `claude` CLI's SUBSCRIPTION login via
  `ops/scripts/fleet_lib/claude_reviewer.py` — never OpenRouter, never a billed API key.
  The child strips every `ANTHROPIC_*` and provider-switch var and loads no settings
  (`--setting-sources ""`), then the CLI's own `apiKeySource` init event must be `none`
  or the answer is REFUSED (fail-closed, no fallback to another provider). Model knob:
  `CLAUDE_REVIEWER_MODEL` (default `opus`); tools knob `CLAUDE_REVIEWER_TOOLS`
  (Read/Grep/Glob only). Under this backend `ADVERSARIAL_REVIEWER_MODEL` is NOT the
  lever — it feeds only the `llm` path, so setting it to an `anthropic/...` id does
  nothing here and smuggles an OpenRouter-style id past the directive.
- **Cron `model`/`provider` pins are GENERATION crons — not the reviewer surfaces.**
  "Make the reviewer Opus" is answered by the backend switch above, never by pinning
  briefing/job crons in `jobs.json` to a model with `provider: openrouter`: those jobs
  generate content, they do not review changes, and `openrouter:` is exactly the
  provider the rule excludes. Verify a reviewer change by driving the real path once:
  `FLEET_ENV_FILE=<deploy-root>/.env <venv>/bin/python3 -c "from fleet_lib.claude_reviewer
  import call_claude_reviewer; print(call_claude_reviewer('Reply with the single word: OK')[0])"`
  — a returned answer proves the subscription login; any billed credential raises
  `ReviewerBillingRefused` before an answer is used.
- **A guard test has two legitimate shapes, and the wrong one is silently
  useless.** A CONSISTENCY test (do the surfaces resolve through the resolver?)
  must DERIVE its expectation from the code, so it survives a repoint. A test
  that PINS the canonical id must use a LITERAL — deriving it makes the assertion
  tautological, so it can never fail and never tells you the reviewer changed.
  Decide which of the two you are writing before reaching for the resolver.
- **`deepseek-chat` is LLM-cron-ONLY.** It must never be the session default.
  Crons pin it per-job: `"model": "deepseek-chat"` in `~/.hermes/cron/jobs.json`
  (see `LLM_CRON_MODEL=deepseek-chat` in `ops/scripts/install-crons.sh` and
  `ops/install/cron-manifest.yaml`). A config.yaml default of deepseek-chat is
  the regression symptom.

## What each tier is FOR — the tier decides which evidence qualifies a model

The tier a model sits in determines the evidence that picks it, and using the wrong
evidence selects a wrong model with full confidence:

- **`medium`, and the session default, carry general work INCLUDING building.** Codegen
  quality is the axis there (an A/B on hidden tests) because that tier writes code.
- **`hard` / the pro tier is REVIEW OR PLANNING ONLY — an operator standing rule, not a
  preference.** Nothing in this tier builds. So the qualifying evidence is the
  plan/reviewer A/B, never a codegen score:
  - **Recall is FLAT across reviewer models** — the record is
    `docs/evidence/plan-reviewer-model-eval-2026-11-13/README.md`, which states it
    directly ("Recall is NOT a differentiator. All four caught all three planted"). Every
    candidate in the reviewer A/B caught every planted defect, so recall separates nothing
    and a "best coder" ranking is the wrong input entirely.
  - What actually decides: **latency against the review ceiling**, **cost per review**,
    and **provider depth**. With equal recall, the cheap fast one is simply better — that
    same record carries its own cost comparison (roughly 6x cheaper per plan review at the
    same recall).
  - The measurement surface already exists: the plan-reviewer A/B runner, whose evidence
    sits under `docs/evidence/plan-reviewer-model-eval-<date>/`. EXTEND that eval for a new
    candidate instead of arguing from structure: a slot picked on "1M ctx and 6 providers"
    with no measured review recall is a guess wearing a table. Cite the eval's own record
    path in the verdict, so the next reader can re-run it rather than trust the summary.
- **Eligibility is a hard gate, and it is not just price or context.** A candidate must
  serve `tool_calls` across MORE THAN ONE distinct provider. Count DISTINCT providers —
  several endpoints under one provider is ONE upstream (the single-upstream trap). And
  check tool support on EVERY endpoint, because endpoints can disagree: a model can clear
  price, ctx and the whitelist bar and still be ineligible because routing picked the one
  endpoint that cannot call tools. A reviewer that cannot reliably call tools cannot read
  the diff it is reviewing. Note the whitelist's own `why` text claims reasoning + tool_call
  without verifying either — verify it yourself.

## Diagnose (in order)

1. **Truth for NEW sessions = config.yaml, not the banner.** Run
   `hermes config get model.default` (+ `model.provider`, `model.base_url`).
   The session banner snapshots the model at session START — a mid-session
   `hermes update` changes config underneath it (observed 2026-08-18: banner
   showed deepseek-v4-flash while config already said deepseek-chat).

   **1b. Session model ≠ the router `baseline` → it is a per-host OVERRIDE; find
   it, don't theorize about the model.** The per-host `.env` beats `baseline` by
   resolver priority, so "why are we running X?" is usually answered there:
   `grep -n SESSION_MODEL <deploy-root>/.env` for the value, then
   `grep -n -B 25 SESSION_MODEL <deploy-root>/.env` for the rationale.
   ⚠️ `read_file` and `search_files` REFUSE a `.env` (secret-bearing), so a
   single-command terminal grep IS the read path — and it stays lock-free when
   the path is outside a governed git repo (the deploy root is; the repo copy is
   not). Grep BOTH `~/.steadfaste-fleet/.env` and `~/steadfaste-fleet/.env` and
   use whichever answers: the resolver reads the repo path, while an installed
   host commonly carries the file at the deploy root. **Read the comment block
   above the value** — the override's reason is recorded there, dated, with the
   condition it was written for.

   **1c. An override's recorded rationale goes stale and NOTHING reports it.**
   The override keeps winning and the materializer keeps re-writing it into
   `config.yaml`, so a workaround silently outlives its cause. Re-verify the
   comment against the fleet's own evidence —
   `docs/evidence/pool-accessibility-<date>.txt` is a `hermes chat` one-shot per
   pool model whose `OK (served=<model>, api_calls=1/N)` means it served
   DIRECTLY (no fallback) — or against a fresh probe; the newest record beats
   the comment. Then check the override's model is ROUTED AT ALL: a model that
   appears only in `router-models.json` `candidates` ("priced only, NOT
   routed") and sits above its tier's `max_multiple_of_baseline` ceiling is
   running un-vetted and over budget — a finding to report, never a default to
   keep. Quote cost on the fleet's own basis (blended `$/M = in + out`; see
   `references/openrouter-account-provider-policy.md`), and treat the choice as
   a POLICY call: present delete-override / repoint / leave, let the operator
   pick.
2. **If config changed unexpectedly**, check
   `stat -f '%Sm %N' ~/.hermes/config.yaml` and `tail ~/.hermes/logs/update.log`
   — `hermes update` rewrites config.yaml AND ~/.hermes/.env in the same
   second. To rule out a migration, grep the key in
   `~/.hermes/hermes-agent/hermes_cli/config_migrations.py` (model.default had
   NO migration — it was a stale manual setting).
3. **Cron overrides:** `grep -n '"model"' ~/.hermes/cron/jobs.json` — per-job
   `model` field; `model_snapshot` records what it actually ran as. `no_agent`
   jobs (script-based) ignore `model` entirely.
4. **Check the whole repo for the convention:** `grep -rn '<model-id>'
   ~/steadfaste-fleet --include='*.sh' --include='*.yaml' --include='*.py'` —
   install scripts/manifests show the intended per-role model split.
5. **The session runs a model nobody configured → suspect a FALLBACK, not the
   config.** An id the provider rejects does NOT raise: Hermes falls through
   `fallback_providers`, the run still reports healthy, and the banner looks
   fine. The only traces are the rejection in the log — `grep -nE 'is not a
   valid model ID|BadRequestError' ~/.hermes/logs/agent.log` — and a `sessions`
   row whose `model` differs from the model the turns actually used. Trust the
   log over the banner AND over the config: the config states the intent, the
   log states what ran.
   **A 404 reading `All providers have been ignored` means the ACCOUNT's own
   allowed/ignored-provider settings filtered every endpoint before any provider
   was contacted — host config is not involved.** It can be INTERMITTENT (a
   surviving endpoint flaps, so the same model serves a direct one-shot and 404s
   in the gateway minutes later): classify by COUNTING over a window
   (`journalctl --user -u hermes-gateway --since <time> | grep -c 'All providers
   have been ignored'`), and never clear a model on a single successful probe.
   When the gateway unit carries no API-key env (`systemctl --user cat
   hermes-gateway | grep Environment`), CLI and gateway share the same config, so
   the difference is request-time endpoint availability, not a second key —
   compare credentials by FINGERPRINT only, never print a key.
   **The account's allowed/ignored list is NOT machine-readable:**
   `GET https://openrouter.ai/api/v1/auth/key` (Bearer the real key) returns
   `allowed_providers: null, ignored_providers: null` even when the 404
   metadata simultaneously cites "your account's allowed-providers setting" —
   the API simply does not expose the privacy-page list. Never burn a probe
   trying to fetch it; the allowed set must be operator-maintained in config
   (the `allowed_providers` design: `references/openrouter-account-provider-policy.md`).
   Detail: `references/model-upstream-servability.md`.
6. **A model that IS live, priced and correctly written can still be UNservable
   — check the UPSTREAMS, not just the id.**
   `curl -s https://openrouter.ai/api/v1/models/<author>/<slug>/endpoints` and
   count DISTINCT PROVIDERS, not endpoints — several endpoints under ONE
   provider (`endpoints=2`, both `Amazon Bedrock`) is the same single-provider
   fragility as `endpoints=1`, so reading the endpoint count alone lets it pass
   as healthy. A single upstream is a single point of incompatibility: `400 'Provider returned error'
   provider_name='Amazon Bedrock'` with `raw: "User messages cannot contain
   reasoning content. Please remove the reasoning content and try again."`
   means the model is served only by Bedrock, which rejects the reasoning
   Hermes replays — so EVERY turn 400s and rides the fallback chain while the
   banner stays clean. The catalog id lookup (`/api/v1/models`) proves
   PRESENCE; only the endpoints call proves SERVABILITY. Mechanism and why no
   config knob fixes it: `references/model-upstream-servability.md`.

## Fix

- **Decide the OWNER before touching the value.** On a fleet host the session
  default is not free-standing: the Jev list's `baseline` must equal it, and the
  daily `orch-model-market-scan` cron owns re-pointing both. Check
  `config/router-models.json` → `baseline`; when it names this host's model,
  the AUTOMATED process owns the change — run that job rather than hand-writing
  the config: `cronjob_manage action=list` to find the job id (never guess one),
  then `cronjob_manage action=run` with that id; pass your diagnosis in the
  transient `prompt` (that fire only, never persisted) so the job's own STEP 1.2
  decides with the facts, and do NOT poll — its outcome re-enters the
  conversation. Note the job runs on the MAIN model, so a broken default
  surfaces in its transcript too. A hand `hermes config set` is for a bare host
  with no such owner, or to repair a label — the operator will reject a
  hand-switch of a fleet-owned value even when the new value is right, because
  the point is that the process, its gates and its invariants move together.
  **Decide the owner BEFORE the first write, not after the objection.** If you
  already hand-wrote a fleet-owned value, REVERT it in the same session — set it
  back to the list's `baseline` (bare id) and read it back both ways (`hermes
  config get` AND the file on disk) — then hand the decision over by running the
  owning job. Leaving your value standing while the process supposedly "decides"
  IS the hack the operator objects to, and defending it invites the same
  correction again. Choosing no value yourself is the deliverable; a revert is
  not a new model decision.
- `hermes config set model.default <model-id>` — **NEVER hand-edit
  config.yaml** (stray indent breaks the live gateway; hermes-agent hard
  invariant). Agent file-write tools refuse the file outright
  (`Refusing to write to Hermes config file: … security-sensitive configuration`),
  so the CLI is not just preferred — it is the ONLY path from an agent.
  Verify by reading back BOTH the resolved value (`hermes config get
  model.default`) and the file on disk; the change applies to NEW sessions
  (the running session keeps its start-of-session model).
- `provider` / `base_url` are untouched by this command.
- No gateway restart needed: `_resolve_gateway_model` (gateway/run.py) reads
  `model.default` fresh per session from raw YAML.
- **Re-anchor the Jev router when the default moves.** If the Jev layer is live,
  its pricing-list `baseline` is the anchor every multiplier and every
  "cheaper than" claim is measured against, and the doctor's cost guard compares
  pool heads to the host's actual model. `model.default` change → update the
  baseline to the same model, swap the medium pools' in-pool fallback (a
  cheaper baseline can leave the old fallback above the 1x ceiling), and
  express hard-tier budget caps in absolute $/M rather than multiples of the
  baseline so a cheaper baseline cannot evict whitelisted models
  (see the pricing-list-policy reference of the system-one-judgment skill).
  The selftest checks EVERY model in a pool and catches the stranded fallback
  the tests miss.
- **A cheaper baseline is not a local edit — it cascades through the ceilings.**
  Ceilings are MULTIPLES of the baseline (`simple: 0.5`) and the simple rule is
  asserted for EVERY member of a simple pool, not just its head. A baseline
  below twice the dearest simple member therefore forces that member out of
  every simple pool, which re-picks those heads, which changes what the cheap
  tier runs fleet-wide. Compute that cascade BEFORE proposing a re-anchor, and
  treat any change to a ceiling multiple or to the vetted set as a POLICY call:
  state the concrete consequence and let the operator decide — never restructure
  the cheap tier on your own initiative just to make `--selftest` pass.
  So answer an "is there a cheaper default?" question by computing that cascade
  FIRST: count how many vetted models sit AT the current baseline price point
  (usually exactly one, so "no third option" is the common truthful answer),
  then note that any cheaper baseline evicts the dearest simple member from
  EVERY simple pool. The honest options are therefore (a) a model already in the
  list at or above the price the ceilings require (state the multiple it costs),
  (b) a NEW model that must first pass A/B vetting to hold the same price point,
  or (c) a policy change to the ceiling multiple — never a silent swap.
- **The config's DOCUMENTED fields go stale SILENTLY while the tests stay
  green.** Enforcement reads `prices[baseline]` LIVE, so `derivation.heads`,
  `candidates`, and `baseline_price_usd_per_m` can contradict reality (a head
  listed as model A while the pool order actually leads with model B) and
  nothing fails. Recompute `derivation.heads` FROM `tiers` + `prices` (first
  model in each pool) — never hand-edit — and re-check `candidates` (a model
  promoted into a routed pool is no longer a mere candidate).
- **Re-anchoring is a two-part change that must move together:** the
  enforcement-visible `baseline` field AND the baseline test that asserts it
  equals the host's session default — a half-migrated config (baseline moved,
  the test still pinning the old model) is exactly the drift that test exists
  to catch. Prove it with `router-pools.py --selftest` plus the router pool
  tests; the selftest checks every pool member, not just the head.
- **The fleet AUTOMATES the re-order** — the daily `orch-model-market-scan`
  cron re-prices from the live catalog, re-orders each pool cheapest-first
  WITHIN the pre-vetted set (it never introduces a new model = quality
  preserved), flags new unvetted cheaper candidates as A/B alerts (`rc=2`,
  never auto-adopted; `:free` SKUs route PAST the account's provider filter — a free
  candidate can serve on the key where its paid sibling 404s, so probe flagged free
  candidates before dismissing them on provider grounds, `references/model-upstream-servability.md`),
  and on a price/order change (`rc=1 apply_pending`) does
  a governed apply that re-points the session/reviewer default only if the
  vetted head changed. So a manual re-price is the exception; let the scan
  drive it and verify with `router-pools.py --selftest`. The three surfaces, in
  the order you use them: a BARE run (`router-pools.py`, == `--check`) is the
  read-only drift check and prints `no findings — every pool matches the list`
  against the live `$HERMES_HOME/jev/routing.json`; `--write` projects the list
  into that live routing (the sanctioned rebuild — `--refresh` re-prices the
  list itself); `--selftest` must PASS and checks every pool member, not just
  the head. Run the detector first (`orch-model-market-scan.py --json`) and read
  its exit code as the contract before touching either.
- **The selector is automatic on PRICE only — acceptance is not an input, so a
  broken-but-cheapest head never moves.** Its re-point trigger is
  `order_changed`: a model that is still the cheapest vetted candidate keeps
  head position and stays in `model.default` indefinitely while every turn 400s,
  because nothing in the ladder measures whether the model ANSWERS.
  `missing_models` means "absent from the catalog at a price" — it is NOT a
  servability verdict. Extend the existing ladder rather than adding a parallel
  one: the miss gate ALREADY fails closed, so feed the same shape a head that is
  detected unservable, demote it out of head position, and re-point the default
  to the next cheapest model that is ALREADY VETTED — never adopt an unvetted
  model to fill the gap (that is an A/B quality decision, not a mechanical one).
  Evidence shapes to key on and the gate gap to close:
  `references/model-upstream-servability.md`.
  **The operator's policy for that gate — do not re-litigate the weights:**
  value, not price alone. Quality stays held by the PRE-VETTED set (a cheaper
  unvetted model is an A/B decision, never an auto-adopt); PRICE orders within a
  pool; AVAILABILITY is a hard ELIGIBILITY gate (no usable upstream, or a
  configured-but-never-served model, is not eligible to head a pool and is a
  MOVE trigger, not a warning); PERFORMANCE only VETOES a pathologically slow
  head — "price beats speed … unless it's really slow" — measured from our own
  paired turn logs, with provider percentiles as corroboration only when the
  call is authenticated. So a broken-but-cheapest head MUST be movable: "it is
  still the cheapest vetted head" is never a reason to leave it in
  `model.default`.
- **Read the scan's exit code as the CONTRACT, not a hint:** `0` nothing to do,
  `1` a price/order move is pending, `2` an unvetted cheaper candidate was
  found, `3` **could not verify — nothing may be auto-applied**. `3` is also
  what an id the live catalog no longer serves must produce: an unpriceable
  model belongs in `missing_models` AND in the violation set that gates the
  run. Without that gate a vanished id rides the ordinary apply path (its
  absent price reads as "changed"), gets sorted silently to the BACK of its
  pool, and stays in the list — and in `model.default` — indefinitely. When you
  touch that ladder, keep the availability condition feeding it: a condition
  that is measured but never consulted is a report, not a gate. `missing_models`
  is therefore load-bearing — do not treat it as a decorative field.
  **A violation quoting `$0.000/M` for a model the list prices above zero does NOT
  by itself mean the read failed.** Two different faults produce that string, and
  they need opposite remedies — check which one you have before touching either:
  (a) the READ failed (the catalog/cache returned nothing usable) — then there is
  no basis at all and the read must be fixed before any apply; or (b) the READ was
  fine and the MESSAGE is mislabelled — a value still on the catalog's $/TOKEN
  basis printed with a `/M` suffix, so every model rounds to `0.000`. Distinguish
  them from the state snapshot itself: if the recorded per-token values, x1e6,
  equal the prices the committed list holds, the read is correct and the fault is
  the unit/label. In case (b) the violation may be GENUINE on that basis (a head
  really can sit over the baseline and the ceiling), so `rc=3` is the correct
  verdict and the fix is the UNITS, never the read and never a suppression of the
  violation. Report the verdict honestly either way: a gate whose numbers all read
  `0.000` is read by the next agent as "the lookup failed" and it then refuses to
  act on a run that was telling the truth.
- **Convert units ONCE, at the catalog boundary, and make every EMITTED surface
  carry the consumer's unit.** The feed prices per TOKEN; the list, its ceilings
  and the hard cap are per MILLION. A half-converted pipeline is worse than an
  unconverted one: `price_changed` and the cap may compare correctly while the
  invariant messages, the unvetted-candidate figures and the state snapshot still
  print raw $/token under a `/M` label, and each one misleads a different reader.
  The state file's unit is a CONTRACT, not cosmetics — the daily cron's apply step
  copies its `prices` block straight into `config/router-models.json`, so a
  $/token leak there writes `7.5e-08` for a $0.075/M model and makes the whole
  routed set read as free. Declare the unit in the artifact, and pin the boundary
  with a test that drives the emitted surface (not the internal helper).
- **The catalog's top-level price is a REPRESENTATIVE value that swings between
  upstreams — it is not necessarily what you pay.** One model read `$0.075/$0.300`
  (one upstream's list price) on the day the same model served at `$0.017/$0.085`
  on a cheaper endpoint, so a baseline/ceiling check can fire on the aggregate
  rather than on the routed cost. When a pool head trips a ceiling, check the
  model's `/endpoints` feed before concluding the price moved: if a cheaper
  endpoint is live, the finding is about the PRICING BASIS, not the model —
  report it and let the operator decide (changing the basis re-defines every
  ceiling), never silently re-point or re-price around it. When the operator DOES direct the basis change: price from the cheapest endpoint's OWN input+output pair — never a per-axis minimum across endpoints, which is a price no real upstream offers; skip dynamic-pricing sentinels (`-1/-1`), keep free endpoints (`0/0`), parse the feed's pricing values as STRINGS (`"0.000000017"`); and mark every model the feed cannot price as an explicit top-level fallback in state (`price_basis: endpoints | top_level_fallback`) rather than re-pricing it silently — a silent fallback re-introduces the original swing. Feed shape and the blended-pair rule: `references/openrouter-account-provider-policy.md`.
- **Ids in the pricing list carry a ROUTING LABEL — strip it before any provider
  call.** Entries are written `openrouter:<provider>/<model>`, the same shape
  `~/.hermes/jev/routing.json` holds, and a request built from the label
  verbatim is answered `… is not a valid model ID` for a model that IS live.
  Diagnose that error by checking the live catalog FIRST: if the id is priced
  there, the LABEL is the bug, not the model, and the fix is on the consumer's
  side (strip the `label:` prefix, then split on the FIRST `/`).
- **Never WRITE the label into config.yaml — it is not a model id, and the host
  degrades SILENTLY.** `model.default` holds the BARE id
  (`qwen/qwen3-coder-30b-a3b-instruct`); the provider lives in `model.provider`.
  A label there is answered `… is not a valid model ID` (HTTP 400, not
  retryable), and because Hermes then falls through to `fallback_providers`,
  every new session runs a DIFFERENT model than configured while nothing
  reports it — measured 2026-11-16: a host 400'd on every turn for hours (17:07,
  17:10, 17:21, 17:28 in agent.log) with the banner looking fine. The writer is
  the daily `orch-model-market-scan` STEP 1.2 (its "new head" is a label), and
  `fleet_doctor.router_layer._current_model` merely TOLERATES a colon in `default`, so
  the cost guard stayed green through it. The doctor's `Model default` check now
  FAILs on a label; fix with `hermes config set model.default <bare-id>` and
  verify against the LIVE surface, not a fixture.
- **When DETECTING a label, never fire on "any colon".** An Ollama tag
  (`qwen2.5:3b`, which `hermes config set model.default qwen2.5:3b` legitimately
  writes) contains a colon, so a colon-alone test flags every local-model host
  forever — a permanent false alarm is worse than no gate. The tells are a colon
  followed by a provider-qualified `org/model` id, or the value carrying this
  host's own `model.provider` as a prefix; assert the tag case in the tests.

## Verify end-to-end (mandatory)

1. Spawn a real one-shot: `hermes chat -q "Reply with exactly: OK"` — note the
   `Session:` id in output.
2. Confirm the recorded model:
   `sqlite3 ~/.hermes/state.db "SELECT id, model, billing_provider,
   billing_base_url FROM sessions WHERE id='<session-id>';"`
   ⚠️ sessions table has `model` + `billing_provider` — there is NO `provider`
   column; `billing_provider` is the provider.
   ⚠️ `model` records the id the session was CONFIGURED with, NOT proof the
   provider accepted it: a row naming a routing label or an unknown id can have
   400'd on every turn and run a fallback model underneath.   Prove ACCEPTANCE
   from the log: the ABSENCE of `Fallback activated` for that id in the window,
   plus a rejection grep that must not name it
   (`grep -nE 'is not a valid model ID|Provider returned error' ~/.hermes/logs/agent.log`).
   ⚠️ Do NOT read the `conversation turn: session=<id> model=<model>` line as
   what RAN — it prints the session's CONFIGURED model, so a turn that 400'd and
   rode the fallback still logs the configured id (seen: turn lines naming the
   configured model in the same seconds as `Fallback activated: <configured>
   → <actual>` lines for that same turn). Prove ACCEPTANCE two ways, preferring
   the second: `Fallback activated: <configured> → <actual>` (its arrow is a
   UNICODE `→`, U+2192 — a grep for ASCII `->` matches none of them), and the
   per-turn `Turn ended: reason=… model=<SERVED> api_calls=… session=<id>` line,
   which POSITIVELY records the model that ANSWERED that turn. Pair it with the
   `conversation turn:` line for the same session: configured != served means the
   configured model did not serve, which is the acceptance verdict and needs no
   error-text regex. The pair also yields turn DURATION (end minus start) — the
   only per-model latency we own, since provider percentiles are auth-only.
3. Re-check the cron overrides still pin the cron-only model where intended.

## Provider latency / "why is it slow, what should we switch to" triage

When the complaint is model SLOWNESS or a request for better models (not a
wrong-model regression), separate the THREE layers before concluding anything:

1. **Platform health** — check the provider's status page first.
   OpenRouter: `https://status.openrouter.ai/` (Datadog). "All Systems
   Operational" + no incidents in the recent window means the platform is not
   the failure; per-endpoint load on the specific model's provider is then the
   prime suspect. Status pages cover gateway + chat completions, not per-model
   hosts.
2. **Network latency to the gateway** — BOTH the platform and your config could
   be fine while the box is far or congested.
   ```bash
   curl -s -o /dev/null -w "ttfb=%{time_starttransfer}s total=%{time_total}s http=%{http_code}\n" \
     --max-time 60 https://openrouter.ai/api/v1/models
   ```
   A TTFB around 60–100ms is normal for OpenRouter from a home/cloud box;
   that rules out a routing problem and isolates model-side throughput.
3. **Model-side comparison** — for prices/context across candidates, hit the
   public model catalog (no auth needed):
   `curl -s https://openrouter.ai/api/v1/models` → `jq '.data[] | select(.id=="<id>") | [.id, (.context_length|tostring), .pricing.prompt, .pricing.completion]'`.
   ⚠️ **Ranking candidates by measured speed needs AUTH; the FREE feed gives you
   AVAILABILITY instead — and a null must not be read as "no such data".** The
   `/models` catalog's `top_provider.throughput` / `.latency` are null for many
   ids, and the per-model `/endpoints` feed's `latency_last_30m` /
   `throughput_last_30m` (p50/p75/p90/p99 objects; latency = time to first token)
   are populated ONLY when the call is AUTHENTICATED — unkeyed they come back
   null for every upstream, which is a property of the CALL, not evidence that
   the provider publishes nothing. `status` and `uptime_last_5m/30m/1d` need no
   auth and are the free performance fact: never author a "switch to X it's
   faster" claim from an unauthenticated feed, and assert availability instead.
   Field semantics, the reading that matters (DISTINCT PROVIDERS, never the
   endpoint count) and how they arm a selection gate:
   `references/model-upstream-servability.md`.

**Measuring live latency requires the API key — and it is NOT in config.yaml.**
`~/.hermes/config.yaml` carries `provider: openrouter` + `base_url` but
references the key only as the env var `OPENROUTER_API_KEY` in a comment; it is
not inline and not in the gateway's systemd env file. The actual key lives in
`~/.hermes/auth.json` (Hermes auth store). Reading a credential file to fire
live probes is a consent-gated action — ask the operator before pulling it, and
report the status/network/catalog findings (all unauth'd) while that's pending
decision.

## Deprecated .env settings warning

- The runtime warning comes from `warn_deprecated_cwd_env_vars`
  (hermes_cli/config.py) and checks **process env** for `MESSAGING_CWD` /
  `TERMINAL_CWD` — it can false-positive on Hermes's own launch-dir bridge
  (the message says "found in .env" even when the var came from Hermes).
- Authoritative check = `hermes doctor`, which scans the **.env file**
  (`hermes_cli/doctor.py` `_DEPRECATED_ENV_VARS`): `TERMINAL_CWD` →
  `terminal.cwd`, `MESSAGING_CWD` → `terminal.cwd`,
  `HERMES_TOOL_PROGRESS` / `HERMES_TOOL_PROGRESS_MODE` → `display.tool_progress`,
  `QQ_HOME_CHANNEL` / `QQ_HOME_CHANNEL_NAME` → `QQBOT_HOME_CHANNEL[_NAME]`.
- `hermes update` auto-comments deprecated .env entries. Check for ACTIVE
  leftovers with:
  `grep -nE '^(TERMINAL_CWD|MESSAGING_CWD|HERMES_TOOL_PROGRESS|HERMES_TOOL_PROGRESS_MODE|QQ_HOME_CHANNEL|QQ_HOME_CHANNEL_NAME)=' ~/.hermes/.env`
- Migration target `terminal.cwd` is PER-PROJECT: keep `terminal.cwd: .`
  (launch dir) on multi-project hosts. Do NOT set a global project path just
  to silence the warning.

## Pitfalls

- state.db sessions table: `billing_provider`, not `provider` (query error).
- The `.env` deprecated entry may already be commented by a recent `hermes
  update` — verify before "removing" anything; an empty grep result means the
  warning is already neutralized.
- model ids evolve: verify the exact id against
  `grep -n '"model"' ~/.hermes/cron/jobs.json` and `~/steadfaste-fleet/.env`
  before assuming a shorthand ("deepseek-flash" = `deepseek-v4-flash`).

  2026-08-18 deepseek-chat regression: investigation trail + verification
  output.
