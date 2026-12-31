# Steadfaste Fleet — Environment Variable Reference

**Naming convention (records the `CORTEX_*` → `FLEET_*` sweep, 2026-11-13):** this
reference uses `FLEET_*` names. Sweep and host-cleanup record:
`docs/runbooks/cortex-to-fleet-env-sweep.md`. The consolidation behaviour (a
surviving retired name converted on deploy; `consolidate-env.sh --check` exits 1
naming it) is asserted by the committed `tests/test-consolidate-env.sh` (Cases 1
& 4). The harness injects `FLEET_SESSION_*` (session identity) and
`FLEET_DEPLOY_HOME`, whose names are recorded below. Resolver read-behaviour is
asserted by that resolver's own tests in this range, not restated here.
Per-host verification and cleanup: `docs/runbooks/cortex-to-fleet-env-sweep.md`.

All env variables used across the nginx deploy pipeline
and related scripts. New variables should be added here with all fields.

---

## Env File

The env file lives at `~/steadfaste-fleet/.env` (gitignored) — the single source of truth
for all Fleet environment variables. It's auto-sourced by deploy scripts and `fleet-update.sh`.
Every reference now points here. The deploy dir carries a **sanctioned back-compat symlink**,
`~/.steadfaste-fleet/.env → ~/steadfaste-fleet/.env`, so legacy readers resolving the deploy-dir
path keep working; the old `~/.steadfaste-fleet/fleet-bus.conf` name was retired 2026-10-17
(`consolidate-env.sh` migrates it to the `.env` symlink). A **real file** (not a symlink) at
`~/.steadfaste-fleet/.env` is unowned — a doctor FAIL. `~/.hermes/.env` is **Hermes-owned** —
provider keys, Telegram, browser/terminal settings — and is never merged here.

These claims are pinned by committed tests (run them to verify): the doctor check's
sanctioned-symlink / real-file-FAIL / missing-symlink behaviour is exercised by
`tests/test_fleet_doctor_env.py`; the migration / idempotence / real-file-refusal /
`--check` behaviours of `consolidate-env.sh` by `tests/test-consolidate-env.sh`.

```bash
# Copy the template, then edit
cp ~/steadfaste-fleet/.env.example ~/steadfaste-fleet/.env
# Edit with your settings:
vim ~/steadfaste-fleet/.env
# Consolidate the bus conf into the single file (idempotent):
bash ~/.steadfaste-fleet/scripts/consolidate-env.sh
```

## Variable Reference

| Variable | Default | Scripts | Purpose |
|----------|---------|---------|---------|
| `FLEET_PYTHON` | `~/.steadfaste-fleet/venv/bin/python3` (declared in `~/.steadfaste-fleet/agent.env` by `fleet-update.sh`) | `python-with-module.sh`, every caller that needs "the fleet python" | **The ONE named fleet interpreter.** Callers read this instead of re-deriving a path, so a wrong one is visible in one place instead of seven. `python-with-module.sh` consults it first (after `PYTHON=`) and still requires the CAPABILITY to import the module it was asked for — a declaration that cannot import is NAMED, not silently skipped. Never overwritten by a deploy: an operator may legitimately point a host elsewhere. |
| `FLEET_REPO` | `$HOME/steadfaste-fleet` | `fleet-update.sh`, `hermes-services-apply.py` | Path to the hermec-fleet repo. Multiple scripts source templates and configs from here. |
|| `FLEET_SKIP_NGINX` | _(unset)_ | `fleet-update.sh`, `hermes-services-apply.py` | When set to any value, skip nginx config deploy, test, and reload. ||
|| `FLEET_FORCE_DEPLOY` | _(unset)_ | `fleet-update.sh`, `hermes-services-apply.py` | When set to `1`, re-resolve SSL certs and port prefix from env/auto-detect instead of preserving existing values from the live config. |
|| `FLEET_NGINX_PORT_PREFIX` | `13` | `fleet-update.sh`, `hermes-services-apply.py` | Two-digit port prefix for nginx server blocks. Template ships as `13xxx`; set to `12` (Joseph), `14` (Esther), etc. |
|| `FLEET_SSL_CERT_PATH` | *(auto-detect)* | `hermes-services-apply.py`, `fleet-update.sh` | Explicit SSL certificate path. Overrides all auto-detection. |
|| `FLEET_SSL_CERT_KEY_PATH` | *(auto-detect)* | `hermes-services-apply.py`, `fleet-update.sh` | Explicit SSL certificate key path. Overrides all auto-detection. |
|| `FLEET_SSL_DOMAIN` | *(auto-scan)* | `hermes-services-apply.py`, `fleet-update.sh` | Domain name for Let's Encrypt cert lookup at `/etc/letsencrypt/live/<domain>`. When unset, scans all directories under `/etc/letsencrypt/live/`. |
| `FLEET_SERVICES` (old name `HERMES_SERVICES` still read) | _(unset ⇒ auto)_ | `hermes-services-apply.py`, `install-nginx-full.sh` | Comma-separated nginx service opt-ins: `dashboard,langfuse,health,grafana,bus,metrics` (or `all` / `extra`). The extras bundle is grafana (xx003) + bus (xx004). **Unset is the default**: extras stay off, while the push-metrics sink (xx005, `metrics-sink.conf`) deploys automatically wherever a local VictoriaMetrics answers — that default exists because the push client is universal but the sink used to be opt-in and defaulted off. Set it explicitly to override; a list without `metrics` keeps xx005 off. |
| `FLEET_VM_HEALTH_URL` | `http://127.0.0.1:8428/-/healthy` | `hermes-services-apply.py`, `install-nginx-full.sh` | Backend health probe behind the push-metrics auto-detect gate. Repoint it if VictoriaMetrics runs on a non-default address. |
| `FLEET_VM_QUERY_URL` | _(derived)_ | `fleet-doctor` (Metrics arrival age) | Pin the sink the arrival check queries. Unset, it derives from this host's `VICTORIA_METRICS_URL`/`_FALLBACK_URL` in push order (local backend last), so it asks the sink that actually receives. |
| `FLEET_METRICS_STALE_MINUTES` | `30` | `fleet-doctor` (Metrics arrival age) | Warn when an agent that has pushed before has not been seen at the sink for this long (6 missed 5m ticks). |
| `FLEET_COST_DAILY_TARGET_USD` | `10` | `orch-weekly-cost-report.py` | Weekly fleet cost report: alert (non-zero exit + `⚠️ FLEET COST ABOVE TARGET`) when the measured daily average exceeds this. The average covers MEASURED hosts only — the report prints a COVERAGE block naming what it does not cover, and a missing spend source prints `NO DATA` and never alerts. |
| `FLEET_VM_FRESHNESS_METRIC` | `node_uptime_seconds` | `fleet-doctor` (Metrics arrival age) | Series used to measure arrival age per agent. Pick a metric every pushing agent reports. |

### Agent-side metrics push (read by `agent-push-metrics.sh`, set in `~/steadfaste-fleet/.env`)

| Variable | Default | Purpose |
|----------|---------|---------|
| `VICTORIA_METRICS_URL` | _(unset = push disabled)_ | Prometheus-compatible import endpoint on the sink host (the xx005 proxy). Unset ⇒ the cron exits 0 with "metrics push disabled (this is optional)". |
| `VICTORIA_METRICS_FALLBACK_URL` | _(unset)_ | Second sink tried after the primary exhausts its retries. Must point at the peer's **xx005** port (e.g. `14005` on a `14xxx` host) — pointing it at a grafana port (xx003) makes a working primary look broken. |
| `PUSH_METRICS_STATE_FILE` | `~/.steadfaste-fleet/state/push-metrics.state` | Outage bookkeeping (consecutive failures, last alert). |
| `PUSH_METRICS_RETRY_DELAY_S` | `2` | Seconds between two attempts at a sink that does not answer. Tests set `0`. |
| `CI_RUN_TESTS_WORKERS` | `3` | pytest workers in `ops/scripts/ci-run-tests.sh` for the full suite and for a selection of 20 files or more; never more than the CPUs. `1` = one process. |
| `CI_OFFLOAD_START_POLL_SECONDS` | `5` | Seconds between two looks for the CI run that a `ci-offload.sh` push started. |
| `LOOP_RETENTION_BUSY_MS` | `30000` | How long `loop-retention.py` waits for a locked database. Tests lower it. |
| `STEADFASTE_HEAVY_TICK` | `1.0` | Seconds between two looks at the heavy-slot queue (0.02 to 1.0; it can only be shortened). For tests. |
| `PUSH_METRICS_ALERT_COOLDOWN_S` | `21600` (6h) | How long the client stays quiet after the first alert of an outage, so a root-blocked sink yields one alert per 6h instead of one error per 5m tick. |

### Identity, model & fleet variables (`~/steadfaste-fleet/.env`)

**NAMES ONLY — values live in the gitignored env file.** An agent needing a
value reads it from the env file, never from this doc or from memory. These
names are the contract — never invent a new name without checking here first
(SOUL.md Principle 11, "Do It the Right Way" — never invent config or env names).

| Variable | Purpose |
|---|---|
| `AGENT_NAME` | Agent identity (esther/moses/titus/…) — identity is env-derived ONLY, never hostname/USER fallback |
| `CODING_MODEL` | Coding task model |
| `CREATIVE_MODEL` | Creative/content model | Read by `agent-daily-bible-reading.py` (the fleet's creative-text path), guarded by `fleet_lib.models.qualify_model()` |
| `JUDGE_MODEL` | Governance judge model |
| `ADVERSARIAL_TRIAGE_MODEL` | Faster "System One" model for the close-gate's finding triage. **Unset = triage DISABLED** — the gate then behaves exactly as it did before triage existed, with the reviewer's severities unchanged. It is **not** a chat-completions model: see `docs/runbooks/review-triage-system-one.md` |
| `JUDGMENT_CONFIG_PATH` | Optional override for the judgment client's provider/routing config. Default: `judgment-providers.yaml` beside `judgment.py`. Set per host to route triage to your own judge |
| `TYPESAFE_API_KEY` | Credential for the Jev judge (`typesafe/jev-router`). **Name only — the value lives in the gitignored env file.** Without it the `review-triage` class cannot run and triage stays off (fail-safe) |
| `FLEET_ENV_FILE` | Explicit path to the env file the **gate** reads for its own config (reviewer backend/model, triage switch, credentials). Unset ⇒ it resolves `$FLEET_REPO/.env` (default `~/steadfaste-fleet/.env`), then the deploy root, and only **last** `~/.hermes/.env` |
| `FLEET_REPO` | Fleet repo root, used to locate the canonical env when `FLEET_ENV_FILE` is unset |
| `ADVERSARIAL_REVIEW_BACKEND` | Selects the reviewer for complex changes. `llm` is the default fleet route. `agent` is the coding-agent fallback. `claude` uses Claude Code's subscription login for every review tier and plan review and requires `apiKeySource=none`. `codex` uses the Codex CLI's ChatGPT login for the same reviews. See [reviewer transport](runbooks/review-triage-system-one.md). |
| `CODEX_REVIEWER_MODEL` | _codex backend._ Optional GPT model ID that pins every Codex review to that model and disables escalation. Leave it unset for automatic Sol/Astra selection. The selected model must be available to the signed-in ChatGPT account. |
| `CODEX_REVIEWER_CLI` | _codex backend._ Codex executable name or absolute path. Defaults to `codex`. Requires app-server support for isolated dynamic tools. The backend checks that the ephemeral thread has no environments or loaded instruction sources before sending a review prompt. |
| `ADVERSARIAL_REVIEWER_MODEL` | _llm backend._ Per-host reviewer-model override. Without it, reviewer selection is routed by `fleet_lib.models`; routing failures fall back to `REVIEWER_MODEL_DEFAULT`. The shared implementation contract, consumers, tests, and the light-tier override exception are documented in [`docs/design/reviewer-model-resolution.md`](design/reviewer-model-resolution.md). Use a model DIFFERENT from the worker's — a model reviewing its own output is not a review (Waived on the `claude` backend by the 2026-12-03 operator directive — Opus reviews in a fresh, tool-less session; see docs/design/reviewer-model-resolution.md.) |
| `ADVERSARIAL_REVIEW_LIGHT_MODEL` | _llm backend._ Explicit model override for the light-but-complex transport tier. Unset uses `fleet_lib.models.get_reviewer_default()` (routed default, deliberately ignoring `ADVERSARIAL_REVIEWER_MODEL`); see [`docs/design/reviewer-model-resolution.md`](design/reviewer-model-resolution.md) and `docs/runbooks/review-triage-system-one.md` |
| `ADVERSARIAL_REVIEW_BASE_URL` | _llm backend._ Chat-completions base URL (default OpenRouter). Point it at a local/self-hosted endpoint to review without a remote provider |
| `ADVERSARIAL_REVIEW_API_KEY_ENV` | _llm backend._ NAME of the credential variable to read. When set it is honoured **strictly** — no silent fallback to another credential. Never the value |
| `OPENROUTER_API_KEY` | _llm backend._ The reviewer's credential (OpenRouter) — used when `ADVERSARIAL_REVIEW_API_KEY_ENV` is unset (the default). Resolved by the close gate from the repo `.env` first, then the deploy root, then `~/.hermes/.env`. **Name only — the value lives in the gitignored env file; it is never documented here.** A revoked value here silently takes the reviewer down (HTTP 401). |
| `ADVERSARIAL_REVIEW_AGENT_CMD` | _agent backend._ The coding-agent CLI invocation for reviews; the prompt is passed on **stdin**. Must put the agent in its read-only mode — a reviewer that can write can fix its own objections |
| `ADVERSARIAL_REVIEW_AGENT_NAME` | _agent backend._ The agent's identity, used to refuse **self-review** when it matches the change's git author |
| `ADVERSARIAL_REVIEW_AGENT_TIMEOUT` | _agent backend._ Seconds to wait for the reviewing agent (default 900). **Clamped to `REVIEWER_TIMEOUT_CEILING` (240s), like every reviewer budget** — a budget at or above the MCP client's 300s call window is an unobservable hang, not a longer wait. To wait longer, raise the client's own ceiling (`mcp_servers.<name>.timeout`) instead. See `docs/runbooks/review-triage-system-one.md` |
| `EMBEDDING_MODEL` | Embedding model (local Ollama: `nomic-embed-text:v1.5`) |
| `LLM_CRON_MODEL` | Cron LLM model. Controls **installer pinning only** — an unpinned cron RUNS on the main model (`model.default`), not on this value. Provider-specific id form (`deepseek/deepseek-v4.1-flash` on openrouter) |
| `LLM_CRON_PROVIDER` | Cron LLM provider (`openrouter`), same scope as above. Never a free tier that can stop resolving — a dead free pin falls through to a PAID route while reporting `ok` |
| `HERMES_CRON_TIMEOUT` | Cron timeout budget |
| `TASKS_VERIFIER_ROLES` | **tasks v018: designated verifier roles** — comma-separated reader role names (e.g. `mycortex_reader_titus`) the host GRANTs `tasks_verifier` to on EVERY fleet-update (convergent: a migration applies once, so the grant lives in the deploy step). A designated verifier may verify any review slice EXCEPT ones it created itself; own work still closes via `task-db.py verify-grant`. Absent roles warn + skip. Recorded revocation: `REVOKE tasks_verifier FROM <role>` |
| `HERMES_TIMEZONE` | Fleet timezone (Asia/Seoul, KST) |
| `IS_ORCHESTRATOR` | Orchestrator flag (host-derived) |
| `IS_SERVER` | Server-mode flag |
| `FLEET_BASE` | Cortex base path |
| `FLEET_DOMAIN` | Fleet public domain (values never in repo) |
| `FLEET_BASIC_AUTH` | Basic-auth credential pair |
| `FLEET_BUS_URL` | Bus primary endpoint (env-first — see ADR history) |
| `FLEET_BUS_FALLBACK_URL` | Bus fallback endpoint |
| `FLEET_BUS_TOKEN` | Bus bearer token |
| `FLEET_BUS_PG_*` (HOST/PORT/DB/USER/PASS) | Bus Postgres connection |
| `FLEET_INBOX_URL` | Agent inbox v2 API base |
| `FLEET_NGINX_PORT_PREFIX` | Nginx port prefixing |

For Fleet Codex reviews, set `ADVERSARIAL_REVIEW_BACKEND=codex` in the reviewing process or Fleet env file and use the Codex CLI's existing ChatGPT sign-in. Set `CODEX_REVIEWER_CLI` if the executable is outside `PATH`.

- Range and bulk closeout use `gpt-6.2-sol` for light, low-risk reviews. Heavy changes and risk class C use `gpt-6.3-astra`. Bulk closeout also classifies the actual file paths in the batch.
- Plan reviews, plan re-reviews, and sweeps default to Astra. Use `adversarial-review.py --review-depth routine` for mechanical checks such as coverage or ledger consistency. Use the default deep review to judge whether a numbered Hebrew or Greek source word maps to the cited Arabic phrase.
- Automatic Sol can explicitly abstain and trigger one Astra attempt within the original review deadline. A supported blocking verdict ends routing. Range reviews retain deterministic evidence checks and use Codex as their sole model judge. A model or transport failure reports the selected model. A bulk attempt still requires verdicts for every exact path and blob SHA in the submitted batch. Retries reuse admissible verdicts under the existing coverage rules.
- The `review_calls` ledger records each Codex attempt with the requested model in `reviewer_model` and the routing reason in `reviewer_id`. It records the reason for escalation and carries no review prompt text. The app-server confirms the selected model before receiving review material.

Interactive Codex sessions use their own model selection. The candor probe measures the configured reviewer or routine default without escalating, so its score belongs to one model.

### Health-probe variables (`~/.hermes/.env` — the file the gateway/cron reads)

| Variable | Purpose |
|---|---|
| `ORCH_HEALTH_URLS` | Active orchestrator's health probe targets (failover watchdog) |
| `BACKUP_ORCH_HEALTH_URLS` | Standby orchestrator's health probe targets (failover watchdog) |

### Hermes agent variables (`~/.hermes/.env`)

Hermes-owned — never merged into the Fleet env.

| Variable | Purpose |
|---|---|
| `DEEPSEEK_API_KEY` | DeepSeek API credential |
| `TELEGRAM_BOT_TOKEN` | Telegram bot credential |
| `TELEGRAM_ALLOWED_USERS` | Allowed Telegram user IDs |
| `TELEGRAM_HOME_CHANNEL` | Default delivery channel (Esther: Luke DM) |
| `TELEGRAM_API_BASE` | Telegram Bot API base URL for the messaging gateway (`msg-gateway.py`) |

### Telegram bot tokens — ONE family, N bots (`~/steadfaste-fleet/.env`)

`TELEGRAM_BOT_TOKEN` is the **primary** bot — the name Hermes itself uses, and the bot
`hermes-gateway.service` polls. Every ADDITIONAL bot extends that name:

| Variable | Purpose |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Primary bot (live; Hermes polls it — do not re-point) |
| `TELEGRAM_BOT_TOKEN_<NAME>` | An additional bot. `<NAME>` = uppercase `[A-Z0-9_]`, e.g. `TELEGRAM_BOT_TOKEN_ESTHER0001`, `TELEGRAM_BOT_TOKEN_PI` |

**Why a prefix family and not `<NAME>_BOT_TOKEN`:** every Telegram bot token is then
enumerable by ONE prefix scan (`^TELEGRAM_BOT_TOKEN`), so a gate can assert "every
Telegram bot token on this host has a distinct VALUE" without a hand-maintained list.
The repo carried three ad-hoc spellings for this one concept
(`ESTHER0001_BOT_TOKEN`, `PI_TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_TOKEN_1`); the family
replaces all of them.

**How the bots coexist.** A config names the variable in `bots[].token_ref`; the VALUE
lives only in the env. `ops/scripts/fleet_gateway/guard_distinct_token.py` runs as
`ExecStartPre` and refuses to start a gateway when ANY configured bot is the primary name
or resolves to the primary's value — so a second and third bot run alongside Hermes with
no Telegram 409. One poller per token, enforced at unit start rather than documented in a
comment.

### Rules

1. **Never hardcode a value that has an env var.** The bus URLs were
   over-scrubbed in the 2026-08-24 history rewrite because they were
   hardcoded in scripts — the fix moved them to env (commit `9a95ceb8`).
2. **Never invent a name** — survey this registry first.
3. **Auth-gated liveness** uses `FLEET_BUS_URL` + token; `/health` alone
   is insufficient.

---

## SSL Cert Discovery & Preservation

By default, all three deploy scripts **preserve** the port prefix and SSL cert
paths from the existing deployed config. They only auto-discover new values if
the existing config has placeholders (`__SSL_CERT__`) or if `FLEET_FORCE_DEPLOY=1`
is set (or `--force` passed to the Python script).

To force re-evaluation on the next deploy:

```bash
# Re-resolve SSL certs and port prefix from scratch (Python script, primary)
python3 ~/steadfaste-fleet/ops/install/deploy/nginx/hermes-services-apply.py --force

# Or with the legacy bash script (not recommended)
# FLEET_FORCE_DEPLOY=1 sudo install-nginx-full.sh
```

### Discovery Order (when not preserved)

All three scripts follow the same priority:

1. **Explicit env var** — `FLEET_SSL_CERT_PATH` and `FLEET_SSL_CERT_KEY_PATH` both set. Paths are trusted directly (no user-level readability check — certs are often in root-protected `/etc/letsencrypt/`). `nginx -t` catches invalid paths at deploy time.
2. **Let's Encrypt by domain** — `FLEET_SSL_DOMAIN` set → `/etc/letsencrypt/live/<domain>/fullchain.pem` + `privkey.pem`
3. **Let's Encrypt scan** — scan all directories in `/etc/letsencrypt/live/` for valid certs
4. **Self-signed** — `$HOME/certs/fullchain.pem` + `privkey.pem` (or `cert.pem` + `privkey.pem`)
5. **System fallback** — `/etc/ssl/certs/` and `/etc/ssl/private/`

If nothing is found, `__SSL_CERT__` and `__SSL_CERT_KEY__` placeholders are left
unchanged in the deployed config. nginx will fail to validate and reload until
valid cert paths are provided — this is intentional. SSL is mandatory, not opt-in.

---

## Deploy Script Comparison

||| Feature | `fleet-update.sh` | `install-nginx-full.sh` | `hermes-services-apply.py` |
||---------|-------------------|------------------------|---------------------------|
|| Language | Bash | Bash **(legacy, deprecated)** | **Python (primary — use this)** |
| Run by | `fleet-update.sh` (auto-update) | sudo / cron | Manual or script pipeline |
| OS-aware paths | ✓ (via `os-config.sh`) | ✓ (inline) | ✓ (inline) |
| `__NGINX_CONFIG_DIR__` | ✓ | ✓ | ✓ |
| `__NGINX_LOG_DIR__` | ✓ | ✓ | ✓ |
| `__HTPASSWD_FILE__` | ✓ | ✓ | ✓ |
| `__FLEET_USER_HOME__` | ✓ | ✗ | ✓ |
| `__SSL_CERT__` / `__SSL_CERT_KEY__` | ✓ | ✓ | ✓ |
| Port prefix translation | ✓ (sed) | ✗ **no** | ✓ (re) |
| Live port range preserve | ✓ | ✗ **no** | ✓ |
| `allow-ips-manual.conf` support | ✓ (via template) | ✓ (via template + strip logic) | ✓ (via template) |
| Deploys to correct path | ✓ | ✗ writes to `/etc/nginx/servers/` instead of `sites-available/` | ✓ |
| Dry-run mode | ✗ | ✗ | ✓ |
| nginx -t before reload | ✓ | ✓ | ✓ |
| `FLEET_SKIP_NGINX` | ✓ | ✗ | ✓ |

---

## Script Usage

### fleet-update.sh (auto-deploy)

```bash
# Defaults — auto-detects everything
bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh

# With custom SSL and port prefix
FLEET_SSL_CERT_PATH=/etc/letsencrypt/live/mydomain.com/fullchain.pem \
FLEET_SSL_CERT_KEY_PATH=/etc/letsencrypt/live/mydomain.com/privkey.pem \
FLEET_NGINX_PORT_PREFIX=12 \
bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh

# Skip nginx entirely (scripts-only update)
FLEET_SKIP_NGINX=1 bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh
```

> ⚠ **Legacy script:** `install-nginx-full.sh` is deprecated. Use `hermes-services-apply.py` above instead.
>
> ```bash
> sudo install-nginx-full.sh
> ```

### hermes-services-apply.py (Python deploy)

```bash
# Auto-detect
python3 ~/steadfaste-fleet/ops/install/deploy/nginx/hermes-services-apply.py

# Dry-run (no files changed)
python3 ~/steadfaste-fleet/ops/install/deploy/nginx/hermes-services-apply.py --dry-run

# Explicit domain
python3 ~/steadfaste-fleet/ops/install/deploy/nginx/hermes-services-apply.py --domain mydomain.com

# Validate only
python3 ~/steadfaste-fleet/ops/install/deploy/nginx/hermes-services-apply.py --validate
```

---

## Template Placeholders

These placeholders in `ops/install/deploy/nginx/hermes-services.conf` are substituted at
deploy time by all three scripts above:

| Placeholder | Substituted with | Example value |
|-------------|-----------------|---------------|
| `__NGINX_CONFIG_DIR__` | OS-aware nginx root directory | `/etc/nginx` |
| `__NGINX_LOG_DIR__` | OS-aware nginx log directory | `/opt/homebrew/var/log/nginx` |
| `__HTPASSWD_FILE__` | htpasswd file path | `/opt/homebrew/etc/nginx/.htpasswd` |
| `__FLEET_USER_HOME__` | User home directory | `/Users/luke` |
| `__SSL_CERT__` | SSL certificate file | `/etc/letsencrypt/live/example.com/fullchain.pem` |
| `__SSL_CERT_KEY__` | SSL certificate key | `/etc/letsencrypt/live/example.com/privkey.pem` |
