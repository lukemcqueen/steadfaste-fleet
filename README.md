# Steadfaste Fleet

> *A metaharness for coding agents: one governance, context and skills layer that any agent harness plugs into.*

**Version 2.0.0** · [MIT License](LICENSE) · [Docs](docs/)

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/steadfaste-logo-light.svg">
    <img src="docs/assets/steadfaste-logo.svg" alt="Steadfaste" width="320"/>
  </picture>
</div>

Steadfaste Fleet sits **above** your coding agents (Claude Code, Codex, Pi, OpenCode, and more). Each one gets the same rules, the same memory and the same skills, through the integration that harness already supports. You don't replace your agent. You wire it in. Everything runs on your own hardware.

---

## What it gives every agent

| Capability | What it does | Where |
|---|---|---|
| 🔒 **Enforced governance** | Every change runs `begin_change → work → review → end_change`. Writes without a lock are blocked, and every commit is scored and logged. | [`core/governance/`](core/governance/), [`mcp-servers/loop-gov-mcp.py`](mcp-servers/loop-gov-mcp.py) |
| 🔌 **Fleet MCP surface** | One set of MCP servers (context, tasks, governance, review, bus, executors) that the fleet owns and wires into each harness with `fleet install <harness>`. `fleet mcp list` and `fleet mcp verify` check the deployed surface. | [`ops/scripts/install/mcp-surface.inc.sh`](ops/scripts/install/mcp-surface.inc.sh), [`ops/scripts/fleet/mcp_manifest.py`](ops/scripts/fleet/mcp_manifest.py) |
| 🧠 **Shared context** | Memory and session checkpoints live in one store. A session that is killed resumes where it stopped, in any harness. | [`mcp-servers/fleet-context-mcp.py`](mcp-servers/fleet-context-mcp.py), [`ops/services/mycortex-mem/`](ops/services/mycortex-mem/) |
| 📋 **Task board** | A shared task lifecycle (add, claim, report, verify) that agents and humans both use. | [`mcp-servers/task-mcp.py`](mcp-servers/task-mcp.py) |
| 🤝 **Agent bus** | Postgres (PGMQ) messaging and task hand-off between agents. | [`core/fleet_bus/`](core/fleet_bus/), [`mcp-servers/fleet-bus-mcp.py`](mcp-servers/fleet-bus-mcp.py) |
| ⚙️ **Executors** | One MCP contract for sending work to another agent or runtime. | [`mcp-servers/executor-mcp.py`](mcp-servers/executor-mcp.py) |
| 🕵️ **Adversarial review** | A recorded, independent model review of plans and diffs before they ship. | [`mcp-servers/deepseek-review-mcp.py`](mcp-servers/deepseek-review-mcp.py) |
| 🧭 **Decision-model routing** | A small decision model (TypeSafe Jev) picks the model and reasoning effort each turn needs, which skills to load, and which search results or passages to read. It answers typed questions and never writes text. Routing is on by default and refuses to arm on a host where the decision model is unreachable. | [`docs/design/router-layer.md`](docs/design/router-layer.md), [`ops/scripts/manage/install-router-layer.sh`](ops/scripts/manage/install-router-layer.sh) |
| 📚 **Skills** | About 400 skills, plus a curated always-loaded set defined in one manifest. | [`skills/`](skills/), [`skills.yaml`](skills.yaml) |
| 💬 **Telegram gateway** | Each coding agent can run on its own Telegram bot. | [`ops/scripts/install/install-gateway-agent.sh`](ops/scripts/install/install-gateway-agent.sh) |

---

## Supported harnesses

Harness support is declared in one registry: [`ops/install/harnesses/registry.yaml`](ops/install/harnesses/registry.yaml). Each harness's README is generated from that file, so the docs can't drift apart.

| Harness | Status | Wire it in |
|---|---|---|
| **Claude Code** | shipped | `bash ops/scripts/install/install-claude-governance.sh` |
| **Codex** | shipped | `bash ops/scripts/install/install-codex-mcp.sh` |
| **Pi** | shipped | `bash ops/scripts/install/install-pi-mcp.sh && bash ops/scripts/install/install-pi-integration.sh` |
| **Hermes** | shipped | `bash ops/scripts/install/install-hermes-mcp.sh` |
| **OpenCode** | documented | `bash ops/scripts/install/install-opencode-mcp.sh` |
| Copilot · Cursor · Docker Agent | planned | Declared in the registry but not wired yet |
| Steadfaste TUI | blocked | Declared, with no integration layer available |

Full coverage, integration layers and verify steps: [`ops/install/harnesses/INDEX.md`](ops/install/harnesses/INDEX.md).

Two rules shape every integration:

1. **One implementation, many transports.** Each harness reaches the same tool code, over MCP where the harness supports it and through a small CLI shim where it doesn't.
2. **The harness owns lifecycle, not the model.** Checkpoints and write gates hang off harness hooks such as Claude Code's `PreToolUse` and Pi's `turn_end` and `tool_call`. A "remember to save" line in a prompt is not a mechanism.

---

## Governance

```
begin_change() → work → cycle_query() → feedback_accept() → end_change() → push
```

It's enforced at the boundaries a model can't argue with:

- **Harness write gate.** Write tools are refused when no governance lock is held.
- **Git hooks.** Pre-commit checks the diff for PII, secret leaks, identity and fence balance, then scores and logs it. Pre-push requires the lock, a review receipt, syntax and doc checks, and a pull before push.
- **No bypass.** Git hook skips (`--no-verify` and similar) are detected and refused.

Reference: [Loop Governance](docs/loop-governance-reference.md) · [Review Receipt Gate](docs/review-receipt-gate.md) · [Git Enforcement](docs/git-enforcement.md) · [AGENTS.md](AGENTS.md) (the agent execution contract)

---

## Model routing

Most of what an agent spends frontier tokens on is a decision, not thinking: which model a turn needs, which of about 400 skills to load, which passages matter. A decision model (TypeSafe Jev, via [hermes-jev-skills](https://github.com/kerpopule/hermes-jev-skills)) answers those from typed questions (yes/no, choice, score), so hard work gets a strong model and routine work stays cheap.

- **Model lanes.** `jev lane classify --task "<work>"` names the lowest sufficient lane: `small` (Haiku, low effort), `medium` (Sonnet), `high` (Opus, medium effort) or `escalate` (Opus, high effort). Agents delegate to the matching `jev-lane-*` subagent.
- **Check, then escalate.** After each cycle the toolchain answers first (tests, compiler, linter, `git diff`). `jev lane step` runs them and returns continue, retry, verify, escalate or complete. A lane escalates one step at a time, only on evidence: two failures in the same lane, security-sensitive code, or real design doubt.
- **Per-turn effort.** The same difficulty answer sets the turn's reasoning effort, with no second call.
- **Safe by default.** Routing is on after install, fails closed when the decision model is missing, and falls back to the current model if Jev is unavailable. The key comes from `TYPESAFE_API_KEY` or `jev setup-key` and is never printed.

Install with `ops/scripts/manage/install-router-layer.sh` (run it with `--check` first, which changes nothing; the rollout runbook has the steps). Reference: [Router layer design](docs/design/router-layer.md) · [Rollout runbook](docs/runbooks/router-layer-rollout.md) · [Environment variables](docs/env-vars.md)

---

## Quick start

```bash
git clone https://github.com/lukemcqueen/steadfaste-fleet.git ~/steadfaste-fleet
bash ~/steadfaste-fleet/ops/install/quick-start.sh   # deploy to ~/.steadfaste-fleet, set git hooks, wire detected harnesses, run the doctor
```

Or in one line: `curl -fsSL https://raw.githubusercontent.com/lukemcqueen/steadfaste-fleet/main/ops/install/install.sh | bash` clones into `~/steadfaste-fleet` (or reuses an existing clone) and also installs the full host stack (Ollama, knowledge brain, offline corpus, nginx). Install from a git clone; a ZIP download is not supported.

Day to day, use the `fleet` CLI (deployed at `~/.steadfaste-fleet/scripts/fleet`):

| Command | Does |
|---|---|
| `fleet install [harness…]` | Wire harnesses (default: every detected one), git hooks and the update job |
| `fleet update` | Upgrade: `git pull --ff-only` the clone, then deploy it (`--delta` deploys only changed files) |
| `fleet uninstall [harness…\|--all [--purge]]` | Unwire one harness, everything, or also remove services and the deploy dir; `--dry-run` shows what it would do |
| `fleet doctor` | Verify the install; fix anything it reports |

- **macOS:** installation and updates support the system Bash 3.2 or newer; `--check` on either installer reports what is missing without changing anything.
- **Reconnect after `fleet uninstall`:** run `fleet install` once; it restores the hooks, the update job and every harness you did not opt out of.

Read the [Security Guide](docs/SECURITY.md) before exposing any service. Details: [Setup Reference](docs/setup-reference.md).

---

## Repo layout

| Path | Contents |
|---|---|
| `core/` | Governance engine and bus server, with no harness dependency |
| `mcp-servers/` | The MCP surface every harness connects to |
| `ops/install/harnesses/` | Harness registry, generator and per-harness adapters |
| `ops/scripts/` | Installers, git hooks, the `fleet` CLI, health checks and the gateway |
| `ops/services/` | Long-running services (context store, dashboard, inbox) |
| `skills/` | Skill library (manifest: `skills.yaml`) |
| `docs/` | Current reference docs, ADRs, runbooks and evidence; superseded material lives in `docs/older/` |
| `tests/` · `evals/` | Test suite and golden evals |

---

## 🙏 Credits

Much of this is built on other people's work and ideas, including:

- **Memory:** [Garry Tan](https://github.com/garrytan)'s knowledge brain (mycortex)
- **Loop governance:** [Cobus Greyling](https://github.com/cobusgreyling/loop-engineering)'s loop and fleet engineering, [swarm-orchestrator](https://github.com/moonrunnerkc/swarm-orchestrator), [wshobson/agents](https://github.com/wshobson/agents)
- **Model routing:** [TypeSafe Jev](docs/design/router-layer.md) and [hermes-jev-skills](https://github.com/kerpopule/hermes-jev-skills), for model efficiency
- **Context and skills:** [12-Factor Agents](https://github.com/humanlayer/12-factor-agents), [Hermes Agent](https://github.com/NousResearch/hermes-agent), [superpowers](https://github.com/obra/superpowers), [Matt Pocock's skills](https://github.com/mattpocock/skills)

Full list: [Acknowledgements](docs/ACKNOWLEDGEMENTS.md)

We have tried to credit everyone, but we may have missed some. If you believe we missed a credit, please [file a request](https://github.com/lukemcqueen/steadfaste-fleet/issues/new).

---

## Docs

[Docs index](docs/DOCS-INDEX.md) · [Architecture](docs/architecture.md) · [Patterns](docs/PATTERNS.md) · [Context integration runbook](docs/runbooks/context-integration.md) · [Glossary](docs/GLOSSARY.md) · [Troubleshooting](docs/troubleshooting.md) · [Contributing](CONTRIBUTING.md) · [Third-party licenses](docs/THIRD_PARTY_LICENSES.md)

---

> *"The more we get to know about our universe, the more the hypothesis that there is a Creator God, who designed the universe for a purpose, gains in credibility as the best explanation of why we are here."* — John Lennox
