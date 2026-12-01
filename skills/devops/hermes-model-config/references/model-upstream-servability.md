<!-- Backport provenance (deployed -> repo), 2026-11-16: the lessons below were
     authored earlier the SAME DAY in the DEPLOYED copy on this host (a session
     written to the deployed tree, which the repo copy did not share) during the
     model-servability / selector-value work. They are copied into the repo so the
     deploy carries them fleet-wide. Every repo-only line this supersedes was
     checked by phrase match: each is superseded IN PLACE (a corrected acceptance
     recipe and a corrected latency claim), not lost. -->

# Model upstream servability — why a live model can still 400 every turn

## When to Use

A session reports healthy but runs a model nobody configured (a fallback), the
id resolves in the catalog, and `model.default` is a correct BARE id.
"Present in the catalog" and "servable by this client" are different facts;
this file is how to prove the second one.

## The probe (no auth needed)

```bash
curl -s https://openrouter.ai/api/v1/models/<author>/<slug>/endpoints
```

Read two things: the number of entries in `endpoints`, and each
`provider_name`. Then confirm what actually happened on the wire:

```bash
grep -nE "Fallback activated|BadRequestError|is not a valid model ID" ~/.hermes/logs/agent.log | tail
```

## The signature: one upstream, reasoning-hostile

A model with a SINGLE endpoint has no routing freedom — no provider preference
can rescue it. When that one provider is Amazon Bedrock, the request fails with:

```
400 'Provider returned error'  provider_name='Amazon Bedrock'
raw: "User messages cannot contain reasoning content. Please remove the reasoning content and try again."
```

It is HTTP 400 and marked NOT retryable, so Hermes activates
`fallback_providers` immediately. Every turn pays one wasted round-trip and the
user sees a `⚠️ Model fallback: … unavailable` line, while the banner, the
config and the session row all still name the configured model.

## A second signature: every endpoint on an ignored/excluded provider

A model whose endpoints ALL sit on a provider this key ignores or excludes never
reaches the upstream at all. OpenRouter's routing funnel rejects it before any
provider is contacted:

```
404 {'error': {'message': 'All providers have been ignored. …', 'code': 404,
  'metadata': {'routing_funnel': [{'step': 'Initial Endpoints', 'endpoint_count': 2},
  {'failed_routing_step': 'Filter by Ignored Providers'}]}}}
```

The endpoints feed LIEs about this class: it shows `status: 0` and
`uptime_last_5m: 100` for the very endpoints that are being filtered out,
because the feed measures the upstream's health, not the account's routing
eligibility. The client retries the 404 (3 attempts, ~14s of wasted latency per
turn), then silently falls back — so the pool still answers via the fallback
and nothing reports red. Catch it only by attributing the SERVED model per
session (`Fallback activated: <configured> → <actual>` + `Turn ended:
model=<SERVED>`), or by checking each pool member's endpoint provider list
against `provider_exclusions` / the account's ignored set before trusting the
feed. A single-upstream model whose one provider is excluded is structurally
unroutable no matter how healthy the feed looks.

### The INTERMITTENT variant — same 404, but it serves some of the time

The funnel filters by the ACCOUNT's allowed/ignored-provider settings
(metadata: `Filter by Allowed Providers: 1 … 'not in your account's
allowed-providers setting'` → `failed_routing_step: Filter by Ignored
Providers`), and a surviving endpoint can FLAP: the same model answers a
direct one-shot and 404s in the gateway minutes later. So one successful
probe does NOT clear a model — classify by counting the gateway's own journal
over a window (`journalctl --user -u hermes-gateway --since <time> | grep -c
'All providers have been ignored'`, plus the 3-attempt 404 line for the exact
funnel) and compare against a direct probe of the same key
(`hermes -z 'reply with exactly: ok' -m <id> --provider openrouter` answers
with NO fallback warning when the model serves; the model-parameterized
one-shot is the routability probe, `hermes chat --json` is not a valid flag
shape). Check the gateway unit for a second key source first
(`systemctl --user cat hermes-gateway | grep Environment`) — no key env means
CLI and gateway share config, so the difference is request-time endpoint
availability, not credentials. A fleet default that flaps this way runs the
PAID fallback for every miss while the banner and config stay clean.

### The one thing the account filter does NOT apply to: the `:free` tier

Free SKUs (`<org>/<model>:free`) route PAST the account's allowed/ignored-providers settings — a free candidate can answer directly on a key whose paid sibling 404s with `All providers have been ignored` (measured on one key: gemma-4-31b-it:free, gemma-4-26b-a4b-it:free and baidu/ernie-5.5-flash-preview:free all served a direct one-shot while qwen/qwen3-coder-30b-a3b-instruct flapped 404). So when the market scan flags `:free` unvetted candidates (rc=2), routability is NOT the barrier its price-based screen implies — the A/B quality vet is. Probe them with the same one-shot before dismissing them on provider grounds; they can be the legitimate best-value answer. Confirm WHICH model answered by putting a distinctive token in the prompt (`reply with exactly: <token>`), never by trusting the configured id.

## Mechanism (why the replay is never suppressed)

Reading the client, not guessing it:

- `agent/message_sanitization.py` sets `_DEFAULT_CARRIERS = frozenset({RC})`,
  so stored `reasoning_content` is replayed on assistant turns to EVERY
  chat-completions route unless a host rule or a recorded rejection removes it.
- `apply_reasoning_content_policy()` returns early for any message whose role
  is not `assistant`, while Bedrock's wording complains about USER messages —
  the sanitizer is not looking at the message Bedrock objects to.
- The self-heal `rejected_reasoning_fields()` only fires on UNKNOWN-FIELD
  phrasings ("extra inputs are not permitted", "is unsupported", "no such
  field", …). Bedrock's wording matches none of them, so the rejection is never
  RECORDED, the route is never narrowed, and the 400 repeats indefinitely.

Consequence: a model served only by such an upstream is structurally unusable
as a session default AND as a routed pool tail — it fails the same way wherever
it is chosen.

## Why no config knob fixes it

Check these before promising a config-only fix:

- `supports_reasoning: false` (per-model metadata) gates only OUTGOING reasoning
  params (`reasoning_params.unset_reasoning_default`) — it does not stop the
  REPLAY of stored reasoning.
- `provider_routing: {ignore: [...]}` cannot help a single-upstream model —
  ignoring that provider leaves zero providers, so the request has nowhere to go.
- `reasoning_echo` is per-entry opt-IN (adds the must-echo pad); there is no
  mirror-image flag that declares a route strict.

So this is fleet policy, not a local edit. It now lives as DATA — one entry per
EXCLUDED upstream — in `config/router-models.json -> provider_exclusions`
(reason + evidence + scope, the same rule `effort.excluded` already carries), and
is projected into each coding agent through that harness's OWN api by
`ops/scripts/manage/provider-policy.py`. A harness with no verified knob is
DECLARED there as a gap rather than guessed at: Hermes is one adapter, not the
policy (docs/design/agent-interop.md). For a MULTI-upstream model, excluding a
reasoning-hostile upstream simply sends the request to a usable one — the
single-upstream case above is the one where an excluded provider leaves nowhere
to go, which is why the entry states its scope. (See the re-anchor cascade in
SKILL.md for the model-level consequences.)

## Picking a replacement

Prefer a model with MANY endpoints — the endpoint count is itself a fragility
signal, since any single upstream owns the model's compatibility. Compare like
with like via the endpoints feed (`pricing` per endpoint), and prove ACCEPTANCE,
not just configuration:

```bash
hermes chat -q 'Reply with exactly: OK'
grep -nE "Fallback activated|reasoning content|Provider returned error" ~/.hermes/logs/agent.log | tail
```

A clean run shows NO `Fallback activated` and NO `400` in that window. Do NOT
read the `conversation turn: session=<id> model=<model>` line as evidence of
what ran: it prints the CONFIGURED model, so a turn that 400'd and rode the
fallback still logs the configured id, which reads as a healthy turn. Positive
proof comes from TWO lines: `Fallback activated: <configured> → <actual>` (that
arrow is UNICODE, `→`, U+2192 — a grep for ASCII `->` finds none of them), and
the per-turn `Turn ended: reason=… model=<SERVED> api_calls=… session=<id>`, which
records which model actually ANSWERED that turn. Pair the `Turn ended` line with
the `conversation turn:` line for the same session: configured != served means
the configured model failed to serve, and the pair's timestamps give the turn's
duration — the per-model latency WE own, since the provider's own percentiles are
visible only to an authenticated call.

## Availability and performance fields (what each one is, what to do with it)

Read from the per-model endpoints feed; only the first group is free.

| field | auth | meaning | how to use it |
|---|---|---|---|
| `status` | no | `0` healthy; NEGATIVE = degraded/deranked (observed 0, -2, -5) | an upstream with a negative status is not usable |
| `uptime_last_5m/30m/1d` | no | share of minutes in which >=80% of provider attempts succeeded, counting only minutes with >=10 attempts; rate-limited and caller-caused failures EXCLUDED | below a floor (e.g. 50%) = not usable; `null` = UNKNOWN, never "down" |
| `latency_last_30m` | YES | p50/p75/p90/p99, ms, TIME TO FIRST TOKEN | ranking by speed; null when unauthenticated |
| `throughput_last_30m` | YES | p50/p75/p90/p99, tokens/s | as above |
| `perf_last_30m_by_workload` | YES | the same stats keyed by workload (text vs image generation) | prefer it over the legacy singular fields where present |

Rules that follow:

- **A model is head-ELIGIBLE only if at least one upstream is usable** (status
  non-negative AND uptime unknown-or-above-floor). Zero usable upstreams -> not
  eligible to head a pool; if it already heads one, that is a MOVE trigger.
- **`null` means UNKNOWN — not zero, not down.** Reporting an unmeasured latency
  as "fast", or a traffic-starved uptime as "down", are both false verdicts.
  Say UNMEASURED and keep it OUT of the gate.
- **Uptime would NOT have caught the reasoning-replay breakage** (that model
  reported uptime 100, status 0) — it is an OUTAGE signal, so it complements the
  acceptance pairing above rather than replacing it.
- **Never read the endpoint COUNT as health** — two endpoints under one provider
  is the same single-provider fragility as one.
- **A speed veto built on provider percentiles must degrade honestly:** measure
  turn durations from the paired log lines we already have, and use the
  percentiles only when the call is authenticated. Reading a key out of the auth
  store to fire such a probe is consent-gated — ask first; read the key from the
  ENVIRONMENT only when the operator has already made it available.

## Gate gap to close when you touch the scanner

The market scan's availability gate keys on PRICE: a model absent from the live
catalog lands in `missing_models` and fails the run closed. A model that is
priced but served only by a reasoning-hostile upstream passes that gate and
stays in the list and in `model.default` indefinitely. If you extend that
gate, keep the same shape as the missing-model one: name the model, fail
closed, and consult the condition in the run's exit ladder — a condition that is
measured but never consulted is a report, not a gate.

The same gap exists at the KEY level: the scan prices the CATALOG and never
probes routability on the account's key, so a model whose endpoints are
filtered by the account's allowed/ignored-providers setting (or that flaps
intermittently) prices clean, stays cheapest, keeps `model.default`, and 404s
into the fallback for every miss — the 2026-11-26 provider cleanup removed
models with all-outside-list endpoints but left the Alibaba-family baseline
in place, and nothing since has re-checked it per key. A key-level routability
probe in the ladder (one `hermes -z` one-shot per pool head on the live key,
failing the head closed on a 404) closes it with the same shape as
`missing_models`.
