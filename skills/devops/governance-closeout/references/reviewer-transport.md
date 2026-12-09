# Reviewer transport — which engine runs the close-gate review

The material contract is in `adversarial-gate-material.md`. This file is the other
half: WHO performs the review, how it is dispatched, and how to tell which engine
actually ran.

## One fleet-wide configuration (canonical, 2026-10-07; updated 2026-12-01)

The default Python consumer backend is `ADVERSARIAL_REVIEW_BACKEND=llm`.

- **Python reviewer selection is centralized in `fleet_lib.models`.** Do not
  describe `REVIEWER_MODEL_DEFAULT` as the current selected reviewer: it is only
  the fail-closed fallback after the routed selection fails. Process env and the
  env-file override come first; then `jev route` and the configured pool. The
  light close tier deliberately uses the routed default without the heavy-tier
  override. Full precedence, pool semantics, consumer map, and tests:
  [`docs/design/reviewer-model-resolution.md`](../../../../docs/design/reviewer-model-resolution.md).
- **The optional Pi agent backend is a separate adapter.**
  `ops/scripts/manage/reviewer-agent-pi.sh` requires an explicit
  `ADVERSARIAL_REVIEWER_MODEL`; it does not import or automatically follow the
  Python resolver.
- Do not reuse a host's worker model for reviews; a model reviewing its own
  output is not a review.
- Endpoint and credential as below (`ADVERSARIAL_REVIEW_BASE_URL` default
  OpenRouter; `ADVERSARIAL_REVIEW_API_KEY_ENV` names a credential when strict
  binding is wanted).

### Changing the reviewer model (fleet-wide)

The shared default is routed, not a single model slug to edit. Change routing
through the configured pools in `config/router-models.json`; preserve the
resolver contract and tests in the canonical guide. `ADVERSARIAL_REVIEWER_MODEL`
is an intentional per-host override; `REVIEWER_MODEL_DEFAULT` remains the
fail-closed fallback, not a replacement for routing. The light tier ignores
the heavy-tier override by design.

**Verification on a fleet update:** after deploying, run
`AGENT_NAME=<host> python3 ~/.steadfaste-fleet/scripts/review-volume-metrics.py --json-summary`
(uses fleet_lib resolution) and the doctor (the "Adversarial reviewer model
config" line should PASS). If you ever see a "cannot read REVIEWER_MODEL_DEFAULT"
WARN, `ops/scripts/fleet_lib/models.py` is missing/stale on that host — restore
it (deploy), don't hand-edit a per-surface copy.

The `agent` transport (a coding agent on stdin — `ADVERSARIAL_REVIEW_AGENT_CMD`)
still exists as the documented **fallback only**: use it when a host must review on
offline/local capacity or must run tests to check the claims. It is an exception,
not a default — deviating from the canonical `llm`/deepseek config requires a
reason in the host's env (or a comment beside the variable). Consequence for the
operator who changes a reviewer: one host must not run a subtly different
reviewer than the fleet, because verdicts and close-gate expectations should be
comparable across hosts.

## Three transports, one contract

`ADVERSARIAL_REVIEW_BACKEND` selects it. Default: `llm`.

| Transport | Key settings |
|---|---|
| `llm` | `ADVERSARIAL_REVIEWER_MODEL` (keep it DIFFERENT from the worker's model), `ADVERSARIAL_REVIEW_BASE_URL` (default OpenRouter — point it at a local or self-hosted endpoint to review offline), `ADVERSARIAL_REVIEW_API_KEY_ENV`, `ADVERSARIAL_REVIEW_TIMEOUT` |
| `agent` | `ADVERSARIAL_REVIEW_AGENT_CMD` (the CLI invocation; the prompt is passed on **stdin**), `ADVERSARIAL_REVIEW_AGENT_NAME`, `ADVERSARIAL_REVIEW_AGENT_TIMEOUT` |
| `claude` | Claude Opus via the `claude` CLI's subscription login — every tier AND the plan review, never OpenRouter, refused unless the CLI reports `apiKeySource=none` (`fleet_lib/claude_reviewer.py`). `CLAUDE_REVIEWER_MODEL` (default `opus`), `CLAUDE_REVIEWER_TOOLS` (default none; subset of `Read,Grep,Glob`), `CLAUDE_REVIEWER_CLI`. A refusal naming `apiKeySource` means this host's `claude` is not logged in with the subscription: run `claude` and `/login` — retrying unchanged is refused the same way. |

Why an agent transport exists at all: an agent can open the repo, run the tests and
check the claims, which a single completion cannot. The recurring finding on this gate
is "a self-report is not execution evidence", so a reviewer that can go and measure is
a genuine upgrade — and it lets the review run on offline/local capacity.

## Rules that hold for EVERY transport

- **Configure the command; never infer it from a per-CLI flag table.** Agent CLIs each
  have their own flags, and a guessed one produces a wiring that exists and does
  nothing. A configured command also makes the transport open-ended: any agent works,
  including one this repo has never heard of.
- **A credential that is explicitly NAMED is honoured strictly.** When a named
  credential is absent the call REFUSES; silently falling back to a different key means
  the reviewer authenticated as something the operator did not choose.
- **Fail closed on every degenerate outcome.** An unknown backend value, a non-zero
  exit, and EMPTY output are each refused. Silence is never CLEAN.
- **No self-review.** The agent's declared name is compared against the change's git
  author — derived from the repo, not supplied by the operator. An author (human or
  agent) must not adjudicate its own work.
- **Read-only is the OPERATOR's responsibility.** The gate cannot revoke what the
  configured command allows, so the command must put the agent in its
  read-only/plan/sandbox mode. A reviewer that can write can edit until its own
  objections disappear.
- **Record which transport ran.** The stored review's reviewer field is `agent:<name>`
  for the agent transport and the model id for the llm transport, so a verdict stays
  re-derivable after the configuration changes.

## The optional triage layer

A fast typed judge ("System One") can CLASSIFY the reviewer's findings so ordinary code
applies policy: **CRITICAL/HIGH block; MEDIUM must be fixed or documented as a `Known limits:`
line in the close note; LOW annotates** (operator 2026-12-09, task_event #471).

- **Enable with `ADVERSARIAL_TRIAGE_MODEL`; UNSET means disabled** — the gate then
  behaves exactly as it did before triage existed, with the reviewer's severities
  unchanged.
- **Annotation, never adjudication.** Triage may lower administrative noise; it may
  NEVER raise a severity, clear a finding, or pass a gate. Thresholds live in the
  caller, not the judge.
- **Entered only when the verdict is NOT CLEAN.** A CLEAN verdict produces no triage
  activity, so NO triage log line is the correct outcome — not a missing step.
- **Fail-safe by construction.** A missing client, a provider error, a non-`ok` status,
  or a reply the client rejects keeps the reviewer's severities. A judge outage can
  therefore never relax enforcement — nor tighten it.
- **Typed questions only**, one triple per finding, with the question ids binding each
  answer to its subject. See the `system-one-judgment` skill for the wire shapes — a
  `choice` question's `criteria` is a DICT, and a list is a failed request.
- **A protocol-compatible judge below the class's accuracy tier must stay INELIGIBLE.**
  Never lower the tier gate to make a local fallback "work": a skipped fallback that
  fails closed is safe, a fallback quietly serving above its measured accuracy is not.

## Verifying which engine actually ran

- **The stored review names it** (the reviewer field) — the authoritative answer for a
  verdict that already exists.
- **The gate logs its own decision** to `~/.hermes/logs/mcp-stderr.log`. Read the LAST
  matching lines: the log is append-only and long, so an unfiltered search returns the
  OLDEST matches and can make a recent review look as though it never ran.
- **"A pass is not evidence of a review."** Distinguish the outcomes — a
  below-threshold `skip`, a `CLEAN` verdict (reviewer ran, found nothing), triage
  or the reviewer leaving nothing critical/high (`stored <verdict> but no critical/high (n
  annotating) — not blocking`), or findings with severities that blocked. Only a log line tells you which of these you got.
- **New transport or triage config is CODE**, so the long-lived MCP daemon must restart
  before it is live. A config VALUE does not need a restart once the gate resolves its
  own env per call — but until the code carrying that resolver is deployed, a value can
  sit correctly in the canonical env file and never arrive.

## When the reviewer is UNAVAILABLE (an auth fault, not a finding)

Symptom: `end_change` refuses with
`Cannot close: adversarial reviewer is UNAVAILABLE … (error: HTTP Error 401: …)`.
That refusal is the gate working — nothing ships unreviewed — and it is an
**environment fault, not a judgement about the change**. Do not start rewriting the
work to appease it; fix the credential path.

- **Probe with an AUTHENTICATED call, never a public endpoint.** Provider catalog
  endpoints (`/models` and friends) commonly answer **200 for a revoked key**, so they
  are a false green that costs a whole diagnosis cycle. The credential's verdict comes
  from a request that actually needs authorization — a small real completion, or a repo
  read as that identity.
- **Resolve the credential the way the COMPONENT does, then check every source in that
  order.** Env-var first, then the env files in the component's documented precedence
  (the fleet repo env outranks the deploy env, which outranks the Hermes env). A
  revoked value sitting in a HIGHER-priority source shadows the corrected one lower
down — so a fresh rotation can appear to "not work" while the component keeps reading
  the old secret. Compare candidate values by hash or length; never print a secret.
- **A long-lived process holds the environment it started with.** Env-first resolution
  means a stale env var outranks a corrected file forever, so a value can be right in
  the file and dead in the process. Unset/replace the variable and restart the consumer;
  a file fix alone is not live until then.
- **A rotation is a fleet-wide breaker until proven otherwise.** After rotating a
  leaked credential, treat EVERY consumer as a suspect and verify each with an authorized
  call — the reviewer refusing is just one symptom of a stale value shared by several
  components, and fixing only the reviewer leaves the others failing silently.

### Diagnose the transport BEFORE touching the tree

A close reporting no work (`reviewed this pass: 0`, or `no blob was SENT this pass … re-reviewing
identical bytes cannot produce a different verdict`) reads like a blob/verdict problem, and agents
respond by editing files or querying the verdict store. When it REPEATS across passes, check the
transport first — the gate log names the fault:

    grep -n 'HTTPError\|401\|reviewer failed' ~/.steadfaste-fleet/logs/loop-governance.log

`reviewer failed on <path> (HTTPError: HTTP Error 401 …)` means every call died at auth: zero blobs
were judged, so no content change can help and the "identical bytes" line is a red herring.

**The OTHER transport fault is a verdict-less reply — and the gate's own message misdiagnoses it.**
Auth is not the only way a pass judges nothing. The gate log also carries:

    ERROR: per-blob review: <path> answered and judged nothing (unparseable or verdict-less reply)

That is a reviewer OUTPUT fault: the call succeeded and the reply carried no verdict. The gate then
reports `no blob was SENT this pass: every blob still outstanding already carries a not-clean verdict
for its exact content` — and that sentence is wrong about the store, so query it before believing it.
`SELECT verdict, ts FROM blob_reviews WHERE blob_sha=?` for every blob the path took in the range
returns NO ROW when nothing was recorded (the table has no not-clean class at all: its verdicts are
CLEAN and FINDINGS). No row means the refusal is held IN-PROCESS by the MCP daemon rather than
persisted, so no number of `end_change` retries in that daemon can resend it. `rereview_change` does
NOT clear it either — it answers CLEAN ("nothing to clear") and the next `end_change` refuses
identically.

Count the fault before deciding it is one-off, then pick an exit that can actually work:

    grep -c "answered and judged nothing" ~/.steadfaste-fleet/logs/loop-governance.log

- **Change the blob's content** when the file has a real change to make — a fresh sha is judged fresh.
- **Take the path out of the range** when the only content the range contributed was a no-op: restore
the file to the upstream revision so the range's diff for it is empty.
- **If neither is available, release the lock** — `advance_task_state(new_state='cancelled',
reason=…)`, with a reason that states the work IS COMMITTED and only the close is blocked. A held
lock past its TTL is purged and leaks a PENDING cycle with no owner, which is a doctor FAIL that
blocks EVERY agent's push on the host — a worse, fleet-wide failure than one unclosed cycle. The next
daemon cycle (a gateway restart from a shell outside the agent runtime) starts with fresh in-process
state and can close the range normally.

**Probe the gate's OWN call — seconds, decisive, and the only probe that reproduces the gate.**
Import the deployed module and call the function the close itself uses; this exercises credential +
backend + model + base URL at once, and it tells you the reviewer is fixed BEFORE spending a whole
close pass on a large range:

    python3 - <<'PY'
    import importlib.util
    p = "<deploy>/tools/loop-governance/loop-gov-mcp.py"
    spec = importlib.util.spec_from_file_location("lg", p)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    print(m._reviewer_backend(), m._reviewer_model(), len(m._reviewer_api_key()))
    print(m._call_reviewer_llm("Reply with exactly: PROBE_OK", timeout=90))
    PY

`PROBE_OK` back means the reviewer works; a raised `HTTPError` tells you the transport is the fault.
Importing the server module is safe (it is what the CLI adapter does) and prints a few MCP/SDK DEBUG
lines to stdout. Prefer this over a bare endpoint probe: a catalog-style endpoint may answer 200 for
a revoked key, while this call needs exactly the authorization the gate does.

**Find WHICH file's value wins — by hash, never by printing the key.** The resolver reads the
PROCESS env, then the fleet repo env, then the deploy root, then the Hermes env, and stops at the
FIRST hit — so a dead value in a HIGH-priority file shadows a good one below it. Enumerate every
carrier and hash each:

    grep -rl --exclude-dir=.git -- '^OPENROUTER_API_KEY=' ~/steadfaste-fleet ~/.steadfaste-fleet ~/.hermes \
      | while read f; do printf '%s  %s\n' "$(grep -m1 -- '^OPENROUTER_API_KEY=' "$f" | md5sum | cut -d' ' -f1)" "$f"; done

Two different hashes across sources IS the shadowing bug — probe each to learn which one works.

**Fix the SHADOWING file, not the fallback.** Correcting a lower-priority copy changes nothing
while the higher-priority value still wins: edit the file the resolver actually reads (back it up
first; assert exactly ONE line matched; keep the value in the form the file already uses). This is
a config VALUE the resolver re-reads on every call, so no daemon restart is needed — then re-probe
the gate's own call above before spending a close pass.
