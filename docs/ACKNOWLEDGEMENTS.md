# Credits and acknowledgements

Steadfaste Fleet is built on other people's work and ideas. This page records what we took and from where.

- **Runs on** means we install or call it.
- **Includes** means files in this repo come from it.
- **Ideas** means it shaped a design. It does not mean we ship its code, or that every idea was built.

Software licenses for installed components are in [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md). Where a skill's own header names an author or license, that header is authoritative.

## Memory

| Source | Relationship | What we took |
|---|---|---|
| [Garry Tan](https://github.com/garrytan)'s open-source Postgres-native knowledge brain (MIT) | Ideas | mycortex is directly inspired by it: git as the source of truth, a Postgres index, the brain source model and the `/brain` query interface. See the [design](design/mycortex-DESIGN.md). |
| [Hermes Agent](https://github.com/NousResearch/hermes-agent) by Nous Research | Runs on, ideas | The memory provider interface, bounded `MEMORY.md` and `USER.md`, and the plugin system our memory plugin first targeted. |
| [memory-engineering](https://github.com/cobusgreyling/memory-engineering) by Cobus Greyling | Ideas | Memory tiers and readiness levels. |

## Loop governance and delivery

| Source | Relationship | What we took |
|---|---|---|
| [loop-engineering](https://github.com/cobusgreyling/loop-engineering) by Cobus Greyling | Ideas | Agent loop patterns, budgets and worktrees ([PRD-001](prd/PRD-001-loop-engineering.md)). |
| [outerloop](https://github.com/cobusgreyling/outerloop) | Ideas | Governance as evidence, verdict and answerability. |
| [fleet-engineering](https://github.com/cobusgreyling/fleet-engineering) | Ideas | Registry, identity, permissions, budgets and the accountability test. |
| [goal-engineering](https://github.com/cobusgreyling/goal-engineering) · [harness-foundry](https://github.com/cobusgreyling/harness-foundry) | Ideas | Run-until-done goals and composable harness runtime ([PRD-005](prd/PRD-005-enterprise-integration-v2.md)). |
| [claude-code-harness](https://github.com/Chachamaru127/claude-code-harness) by Chachamaru127 | Ideas | Spec-first plan, work, review, release ([PRD-002](prd/PRD-002-delivery-harness.md), since superseded). |
| [session-orchestrator](https://github.com/Kanevry/session-orchestrator) by Kanevry | Ideas | Session waves, quality gates and crash recovery ([PRD-003](prd/PRD-003-session-orchestration.md)). |
| [swarm-orchestrator](https://github.com/moonrunnerkc/swarm-orchestrator) by moonrunnerkc | Ideas | Detecting agents that cheat their checks ([PRD-004](prd/PRD-004-cheat-detection.md)). |
| [wshobson/agents](https://github.com/wshobson/agents) | Ideas | The validator pattern behind adversarial review ([PRD-006](prd/PRD-006-adversarial-verifier.md)). |

## Model routing

| Source | Relationship | What we took |
|---|---|---|
| [TypeSafe AI](https://typesafe.ai) Jev | Runs on | The decision model that picks the cheapest model and effort that will do the job. See the [design](design/router-layer.md). |
| [hermes-jev-skills](https://github.com/kerpopule/hermes-jev-skills) by kerpopule (MIT) | Runs on | The Jev skills, Hermes plugin and `jev` command-line tool. |

## Context and ways of working

| Source | Relationship | What we took |
|---|---|---|
| [12-Factor Agents](https://github.com/humanlayer/12-factor-agents) by Dex Horthy / HumanLayer | Ideas | Context engineering, including pre-fetching context for hand-offs. |
| [Andrej Karpathy](https://github.com/karpathy) | Ideas | Explicit constraints for agent reliability, as attributed in the [pipeline reference](pipeline-reference.md). |
| The Bible | Ideas | The twelve behavioral principles are derived from the Ten Commandments and the two great commandments ([template](templates/SOUL.md)). |

## Bundled skills

| Source | Skills |
|---|---|
| [Hermes Agent](https://github.com/NousResearch/hermes-agent), Nous Research and its contributors | Many of the skills in `skills/` |
| [AI-Research-SKILLs](https://github.com/Orchestra-Research/AI-Research-SKILLs) by Orchestra Research (MIT) | ML research and training skills |
| [obra/superpowers](https://github.com/obra/superpowers) by Jesse Vincent (MIT) | Code review, planning and subagent-driven development |
| [mattpocock/skills](https://github.com/mattpocock/skills) by Matt Pocock (MIT) | Codebase design, code review and setup skills |
| MorAlekss | Code review |
| [anthropics/financial-services](https://github.com/anthropics/financial-services) by Anthropic (Apache-2.0), adapted by Nous Research | Finance modelling, Excel and slide skills |
| [cloudflare/security-audit-skill](https://github.com/cloudflare/security-audit-skill) by Cloudflare (MIT) | Codebase security audit |
| [JimLiu/baoyu-skills](https://github.com/JimLiu/baoyu-skills) by 宝玉 (MIT) | Comic and article illustration |
| [pixel-art-studio](https://github.com/Synero/pixel-art-studio) by Synero | Pixel art palettes and animation |
| [OpenPlanter](https://github.com/ShinMegamiBoson/OpenPlanter) (MIT) | OSINT investigation |
| [RAPTOR](https://github.com/gadievron/raptor) | OSS forensics |
| [Shannon](https://github.com/KeygraphHQ/shannon) by Keygraph (AGPL-3.0), concepts only | Web penetration testing |
| [TypeSafe AI](../skills/typesafe-ai/LICENSE) (MIT) | TypeSafe skill |
| [pm-claude-skills](https://mohitagw15856.github.io/pm-claude-skills/skill/email-sequence.html) | Email sequence |

Other individual contributors are named in the `author` field of each `SKILL.md`.

## Infrastructure and protocols

[Model Context Protocol](https://modelcontextprotocol.io) · [Agent2Agent](https://github.com/a2aproject/A2A) · [PGMQ](https://github.com/pgmq/pgmq) · [pgvector](https://github.com/pgvector/pgvector) · [sqlite-vec](https://github.com/asg017/sqlite-vec) · [Ollama](https://github.com/ollama/ollama) · [Langfuse](https://github.com/langfuse/langfuse) · [Kiwix](https://github.com/kiwix/kiwix-tools)

## Missing or wrong?

We have tried to credit everyone, but we may have missed some. If you believe we missed a credit, or got one wrong, please [file a request](https://github.com/lukemcqueen/steadfaste-fleet/issues/new) and we will fix it.
