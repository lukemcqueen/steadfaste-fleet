# Steadfaste Fleet

> *Shared memory, governance and skills for your coding agents, whichever agent you use. Runs on your own hardware.*

**Version: 2.0.0** · [![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE) · [![Docs](https://img.shields.io/badge/Docs-docs%2F-444444)](docs/)

<div align="center">
  <img src="docs/assets/steadfaste-logo.svg" alt="Steadfaste" width="320"/>
</div>

**Steadfaste Fleet** sits above your coding agents. Each one gets the same memory, the same rules and the same skills over MCP, so you can switch agents, or run several, without starting over. It also ships change governance, an agent-to-agent messaging bus and self-healing operations.

| Agent | Status |
|-------|--------|
| Claude Code · Codex · Pi · Hermes | Shipped |
| OpenCode | Documented |
| Copilot · Cursor · Docker Agent · Kilo | Planned |

Support is declared in one registry. See the [harness integration index](ops/install/harnesses/INDEX.md).

---

## 🧠 Memory

Memory lives in the fleet, not inside any one agent. What one agent learns, another can search.

| Layer | Holds | How agents use it |
|-------|-------|-------------------|
| **Durable memory** | Peer profiles, message history and the facts distilled from it | `mem_context`, `mem_profile`, `mem_search`, `mem_conclude` |
| **Session state** | What is done, pending, blocked and decided, keyed by `harness:repo:branch` | `session_checkpoint`, `session_restore`, `session_search` |
| **Knowledge brain (mycortex)** | Markdown in git, indexed into Postgres | `mycortex search` (full-text) |

- **One store, one tool surface.** Memory and session tools share a Postgres store, served over MCP by [`mcp-servers/fleet-context-mcp.py`](mcp-servers/fleet-context-mcp.py), with a [CLI](ops/scripts/fleet-context.py) for anything that shells out.
- **Resume where you stopped.** `session_restore` returns the last checkpoint as structured facts (not a transcript), and `session_close` can promote its decisions into durable memory.
- **The harness triggers checkpoints.** A killed session can't save itself, so checkpoints belong on harness hooks via [`session-autocheckpoint.py`](ops/scripts/session-autocheckpoint.py), not in a "remember to save" prompt.
- **Git is the source of truth for knowledge.** The mycortex index can be rebuilt from your repos. Sources are isolated by default, enforced with row-level security.
- **Fails open.** If the store is unreachable, the agent is told memory is unavailable and carries on.

Design: [Memory and session](docs/design/fleet-memory-session-mcp.md) · [mycortex](docs/design/mycortex-DESIGN.md)

---

## 🏗️ Architecture

| Layer | Directory | Purpose |
|-------|-----------|---------|
| **Core** | `core/` | Governance engine and bus server, with no agent dependency |
| **Adapters** | `mcp-servers/`, `plugins/`, `ops/install/harnesses/` | The MCP surface and per-agent wiring |
| **Ops** | `ops/` | Installers, health checks, services, cron infrastructure |

Supporting another coding agent means adding an adapter, not changing the platform. Detailed breakdown: [`docs/architecture.md`](docs/architecture.md)

Agents talk to each other over a **PGMQ-based agent bus**: Postgres-backed message queues with auth, health monitoring and failover.

---

## 🔒 Enforced Governance

Every code change follows a mandatory workflow, **enforced at four levels**:

```
begin_change() → work → cycle_query() → feedback_accept() → end_change() → push
```

1. **🔴 Write gate** — the agent's write tools are blocked if no active governance lock exists
2. **⚡ Pre-commit hook** — every `git commit` scores the diff, logs to the governance DB, and runs adversarial verification
3. **🕵️ Cron auditor** — runs every 6h scanning for unscored changes and cleaning stale locks
4. **🚀 Pre-push gates** — governance lock, review receipt, syntax, doc coverage, pull-before-push

See [Loop Governance Reference](docs/loop-governance-reference.md) · [Review Receipt Gate](docs/review-receipt-gate.md).

### 🤖 Self-Healing Operations

Issues fix themselves. The remediation pipeline runs every 5 minutes:

```
remediation-sensor → remediation markers → agent-remediate-apply → agent-fixer
```

Sensors detect problems (crashed services, broken configs, stale locks), write markers, and fixer agents apply the cure autonomously. ~70 cron jobs shipped across the installers keep the system healthy — all following a **silent-when-good** pattern: zero output when healthy, targeted alerts on state changes.

---

## 🚀 Quick start — Install

> **🔒 Before installing:** Read the [Security Guide](docs/SECURITY.md).

### 🐧 New Linux Server — Full Bootstrap

Bare Ubuntu 24.04 VM? This single command installs Docker, Ollama and the agent runtime, clones the repo, configures secrets, sets up nginx + Let's Encrypt SSL, hardens UFW and fail2ban, and verifies the stack.

```bash
# One-liner — no clone needed
curl -fsSL https://raw.githubusercontent.com/lukemcqueen/steadfaste-fleet/main/ops/deploy/bootstrap.sh | bash
```

Expects: **Fresh Ubuntu 24.04 LTS** with SSH access. Interactive prompts for API keys and domain.
Takes: **8–15 minutes** (mostly model downloads).

### 🖥️ Existing Machine — install.sh (macOS, Linux, WSL)

```bash
# One-liner — no clone needed
curl -fsSL https://raw.githubusercontent.com/lukemcqueen/steadfaste-fleet/main/ops/install/install.sh | bash

# Or clone for offline install / inspection:
git clone --depth 1 https://github.com/lukemcqueen/steadfaste-fleet.git ~/steadfaste-fleet
bash ~/steadfaste-fleet/ops/install/install.sh

# Check prerequisites only:
bash ~/steadfaste-fleet/ops/install/install.sh --check

# macOS — Laptop profile: lean, no Docker
FLEET_PROFILE=laptop bash ~/steadfaste-fleet/ops/install/install.sh

# Linux — auto-detects systemd, apt/dnf/pacman
FLEET_OS=linux bash ~/steadfaste-fleet/ops/install/install.sh
```

`install.sh` installs: Ollama (localhost-bound), the mycortex knowledge brain, the web cache, shared skills, scoring hooks and MCP servers, and — server profile only — Langfuse + the dashboard behind nginx with hardening.

**Configuration:**

```bash
export FLEET_OS="linux"                # Auto-detected: darwin, linux, windows
export FLEET_PROFILE="laptop"          # 'server' (default) or 'laptop'
export FLEET_SOURCES="me,shared,default"  # Brain source names
export FLEET_USER_HOME="$HOME"              # User home directory
```

**OS support:** macOS (launchd, Homebrew) · Linux (systemd, apt/dnf/pacman) · Windows (winget/choco, limited)
**Profiles:** `server` (full stack, Docker) · `laptop` (lean, no Docker)

---

## 🔄 Upgrading

```bash
cd ~/steadfaste-fleet
git pull --ff-only
bash ops/scripts/fleet-update.sh     # delta update (changed files only)
```

`fleet-update.sh` auto-detects changed files and deploys only the deltas. After a major version upgrade, agents should `/reset` their sessions to pick up new skills and plugin configurations.

---

## 🚚 Fleet Update Pipeline

The fleet update pipeline orchestrates coordinated rollouts across all agents using the Agent Bus. Pre-flight checks verify bus health and git state; orchestrators dispatch `UPDATE_REQUEST` to each agent's inbox; agents poll, run `fleet-update.sh`, and post `UPDATE_RESULT` back; a rollback script re-dispatches `ROLLBACK_REQUEST` to failed agents. All fleet scripts use the shared `ops/scripts/lib/fleet_bus.py` library.

---

## 🔧 Key Scripts

| Script | Purpose |
|--------|---------|
| `ops/install/install.sh` | **Main installer** |
| `ops/scripts/fleet-update.sh` | Deploy scripts from repo — run after every `git pull` |
| `ops/scripts/manage/fleet-doctor.py` | System diagnostics, fix common issues |
| `ops/scripts/install/install-score-hook.sh` | Install/remove pre-commit scoring hooks |
| `ops/scripts/install-crons.sh` | Install/remove agent cron jobs |
| `ops/scripts/manage/agent-nginx-threat-pipeline.sh` | Daily nginx log scan + auto-ban repeat attackers |
| `ops/scripts/manage/deploy-blocked-ips.sh` | Deploy shared blocklist across fleet |
| `ops/scripts/lib/fleet_bus.py` | Shared Agent Bus HTTP API wrapper |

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

## 📚 Documentation

| Document | What it covers |
|----------|---------------|
| [Enterprise Patterns](docs/PATTERNS.md) | Reusable patterns with file paths and reading order |
| [Acknowledgements](docs/ACKNOWLEDGEMENTS.md) | Projects and ideas this is built on |
| [Security Guide](docs/SECURITY.md) | 🔒 Port risks, file permissions, firewall setup, recovery |
| [Architecture](docs/architecture.md) | System diagram, services, port map, design principles |
| [Harness Index](ops/install/harnesses/INDEX.md) | Supported coding agents and how each is wired |
| [Memory and Session Design](docs/design/fleet-memory-session-mcp.md) | Shared memory and checkpoint tools |
| [Offline Tools](ops/offline/) | Optional local reference content |
| [Loop Governance Reference](docs/loop-governance-reference.md) | Full governance workflow, scoring, enforcement layers |
| [Review Receipt Gate](docs/review-receipt-gate.md) | 🚀 Why review must precede push, how to satisfy the gate |
| [Fleet Reference](docs/fleet-reference.md) | Agent summary, cron table, auto-remediation pipeline |
| [Setup Reference](docs/setup-reference.md) | Ollama config, env vars, cron tiers, model selection |
| [Troubleshooting](docs/troubleshooting.md) | Common issues and fixes |
| [AGENTS.md](AGENTS.md) | Agent execution contract, loop governance, inbox framework |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to contribute |

> The public repo carries framework docs only; internal decision records and host-specific implementation docs live in a separate private repo.

---

> *"The more we get to know about our universe, the more the hypothesis that there is a Creator God, who designed the universe for a purpose, gains in credibility as the best explanation of why we are here."* — John Lennox

---

See [Third-Party Licenses](docs/THIRD_PARTY_LICENSES.md) for component attributions.
