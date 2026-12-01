# MCP DeepSeek Adversarial Review Server

**Pattern**: Standard MCP stdio server wrapping DeepSeek's adversarial review capability via OpenRouter. Agents call it as a tool without ever handling the API key.

> **The tool is named `review`.** It was `review_experimental_plan`, which is narrower than
> what it does — it reviews a memo, a plan, or a results summary. The rename is **automated**
> (see [Keeping the name current](#keeping-the-name-current-automated)). This file is
> source-of-record for the fleet copy; edit `mcp-servers/deepseek-review-mcp.py` rather than
> forking yet another server.

---

## What it does

Provides three MCP tools:

| Tool | Purpose |
|---|---|
| `review` | Send a memo, plan, or results summary to DeepSeek for harsh-but-constructive adversarial review |
| `ask_deepseek` | Generic research question (math proofs, lit checks, brainstorming) |
| `list_available_models` | List current DeepSeek model slugs on OpenRouter |

The agent never sees the `OPENROUTER_API_KEY`. The server process reads `.env` directly at startup.

---

## Files (in the project repo)

```
.pi/mcp.json                             # Project-level MCP config (overrides user-level)
scripts/util/mcp_deepseek_server.py      # The MCP stdio server
```

**The fleet owns a copy: `mcp-servers/deepseek-review-mcp.py`** (operator ruling 2026-11-11), registered in `fleet-update.sh` and deployed to `~/.steadfaste-fleet/scripts/deepseek-review-mcp.py`. The same server also lives in a product repo (`~/Developer/AI/steadfaste-s1-model/scripts/util/mcp_deepseek_server.py`), and the pi `deepseek` entry may point at either copy — but this repo no longer depends on a product checkout existing. One model rule for every copy: default `deepseek/deepseek-v4-pro-0813`, never plain `v4-pro` or `chat-v3` (cost ruling 2026-11-11). See `ops/install/harnesses/pi/ADDON-deepseek-mcp.md`.

## .pi/mcp.json (project override)

Keep this minimal — NO secrets:

```json
{
  "mcpServers": {
    "deepseek": {
      "enabled": true,
      "exposure": "direct"
    }
  }
}
```

The full server definition lives in `~/.pi/agent/mcp.json` (user-level, outside the project). If you want the server scoped to one project only, you can put the full definition in the project `.pi/mcp.json` and accept that the key is visible in the file.

## Server behavior

1. **Startup**: reads `.env` directly (not via env var injection) to get `OPENROUTER_API_KEY`
2. **Request**: builds the OpenRouter payload with the key in-memory
3. **Response**: returns DeepSeek's markdown review as `TextContent`

## Agent usage

```
mcp__deepseek__review(
    plan_text="<your full memo here>",
    model="...",   # omitted -> the sanctioned reviewer, resolved live; see below
    focus_questions="Optional: what to focus on"
)
```

## Default model

**Resolved live through the sanctioned reviewer** (`fleet_lib.models.get_reviewer_model()`):
the `ADVERSARIAL_REVIEWER_MODEL` override, else the ROUTED default (2026-11-30: `jev route` +
`config/router-models.json` pool walk → cheapest non-flash pro), else the fail-closed constant
`REVIEWER_MODEL_DEFAULT` (`deepseek/deepseek-v4-pro`). A cheap judge is a weaker judge, and this
server exists to attack a plan before it is built — so the routed pick is the cheapest **pro**
model, never a flash-class one, and a routing failure falls back to the measured constant. Pass
`model=` explicitly to choose something else for a one-off.

## Keeping the name current (automated)

The rename is **not** a documented hand procedure — it is the Pi MCP manager plus a doctor
check, so a host still on the old name is detected and fixed rather than re-derived by each
agent:

```bash
# Detect only; exit 1 when this host still exposes the old name:
bash ~/steadfaste-fleet/ops/scripts/install/install-pi-mcp.sh --check-tools

# Do it (copies the server file to <name>.bak first; idempotent, so a second run is a no-op):
bash ~/steadfaste-fleet/ops/scripts/install/install-pi-mcp.sh --fix-tools

# Then reconnect the client so it picks up the new tool name:
pi mcp list | grep deepseek        # expect the tool named `review`
```

`fleet-doctor.py` reports `DeepSeek MCP tool name`, and its auto-fix runs `--fix-tools`.
`install-pi-mcp.sh` is the ONE file that owns `~/.pi/agent/mcp.json`, so the rename lives
there rather than in a bespoke script — one implementation owns the config, and the check
cannot drift from what a re-install does. Design
notes, so the behaviour is not surprising:

- **The server is resolved from the host's MCP config**, never from a hardcoded path — the path
  differs per host and the config already records the real one.
- **Absence is a PASS.** The entry is host-optional; a host that never registered it is not
  broken, and a check that fails on a healthy host teaches readers to ignore it.
- **Only the exact token is renamed.** A longer identifier that merely starts with the old name
  (`review_experimental_planning`) is left alone, so a substring replace cannot corrupt a
  differently-named tool.
- **Backup first, dry-run by default, idempotent.**

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `Missing Authentication header` | Server started before `.env` was readable | `/mcp reconnect deepseek` or `/reload` |
| `429 rate limited` | Upstream provider throttling | Retry with a different model slug (e.g. `deepseek/deepseek-v4-flash`) |
| Server not in `/mcp` list | Project not trusted | Start `pi` from project root and accept trust prompt |
| Timeout after 60s | Default Pi MCP timeout | Add `"timeout": 300` in `~/.pi/agent/mcp.json` server entry |
| Tool called by its old name | Host has not run the rename yet | `bash ~/steadfaste-fleet/ops/scripts/install/install-pi-mcp.sh --fix-tools` |

## Model slugs

Default: resolved live through `fleet_lib.models.get_reviewer_model()` (env override → routed
default → the `REVIEWER_MODEL_DEFAULT` constant, `deepseek/deepseek-v4-pro`).

`deepseek/deepseek-v4-flash` is the cheap tier where a shallow pass is genuinely enough.

**Do not hardcode a slug list here** — it rots. Call `mcp__deepseek__list_available_models` in-session for the slugs OpenRouter is actually serving.

## Rules

- **Never hardcode the key.** Always read from `.env` or a protected env var.
- **Never log the key.** Sanitize before printing any API response.
- **User-level `~/.pi/agent/mcp.json` is the preferred location** for the server definition with the key.
- **Project `.pi/mcp.json` should only contain overrides** (`enabled`, `exposure`) — no secrets.
- **The fleet copy is source-of-record** (`mcp-servers/deepseek-review-mcp.py`) — change it here and deploy with fleet-update.sh. Its default model is NOT a literal: it calls `fleet_lib.models.get_reviewer_model()` (env override → the routed default → the fail-closed `REVIEWER_MODEL_DEFAULT` constant), so a reviewer change is one edit in fleet_lib, never a pinned slug here.
