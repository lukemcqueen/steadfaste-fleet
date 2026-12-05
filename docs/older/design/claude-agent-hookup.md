# Claude Code Agent Hookup — Messaging Gateway recipe (ADR-0005)

> **Provenance (2026-12-04):** this is a RENAME of
> `docs/older/design/titusclaude-hookup.md` (committed 2026-08-24 as part of
> the original gateway wiring). The rename and genericization are part of the
> fleet-wide directive to remove the host-specific agent name from
> documentation; the content is a historical record of the 2026-08-24 hookup.
> The implementation files it references (`cortex-agent-manager.py`,
> `agent-shim.py`, `gateway.yaml`) were committed in that earlier wiring, not
> in the rename range; live-verification claims point at the gateway evidence
> in `docs/evidence/claude-telegram-gateway-2026-12-03/` and the round-3 DM
> exchange with the fleet owner.

**Status:** historical record — the hookup it describes is superseded by the
gateway wiring of 2026-12-03 (see the evidence dir above); kept for the recipe
and queue-contract details.
**Date:** 2026-08-24 · **Author:** Esther · **Live-verified:** gateway
outbound path (round-3 DM confirmed by the fleet owner)

## What was done on the orchestrator side

1. **Agent created** — `cortex-agent-manager.py add claude-agent --role worker`
   (manager SQL-quoting + scoped-ARRAY-ACL bugs fixed in the process;
   the old `add` interpolated bare params and used stale boolean columns).
   - Token: minted, stored hashed, 90-day expiry (auto-rotate via
     `cortex-agent-manager.py rotate claude-agent`)
   - Perms (enumerable, no wildcard, no admin):
     - can_read  = `{inbox_claude-agent}`  (the gateway writes user msgs here)
     - can_write = `{out_claude-agent}`    (the gateway drains → Telegram)
2. **Shim generated** — `agent-shim.py --generate --agent claude-agent`
   → `/tmp/claude-agent-shim.py` (bakes `inbox_claude-agent`/`out_claude-agent`)
3. **Gateway routing row** — gateway.yaml: `routing.default: claude-agent`
   for the Claude agent's bot (or `overrides: {<chat_id>: claude-agent}`)

## The queue contract (corrected 2026-08-24)

```
inbox_claude-agent  = messages FOR the Claude agent  (gateway writes ← shim polls)
out_claude-agent    = messages FROM the Claude agent (shim writes ← gateway drains → DM)
```
The shim MUST poll/ack `inbox_`, and reply to `out_`. (Original shim had
this backwards — polled `out_`, which is the gateway's drain. Fixed.)

## The Claude agent's host-side install (copy-paste)

```bash
# 1. Get the shim onto the agent's host (scp/rsync from Esther, or from repo)
# 2. Create the secrets file (600 perms — NEVER in git or shared env):
mkdir -p ~/.claude-agent
cat > ~/.claude-agent/env <<'EOF'
CORTEX_BUS_URL=http://<bus-host>:8903
CORTEX_BUS_TOKEN=<token from orchestrator>
AGENT_NAME=claude-agent
EOF
chmod 600 ~/.claude-agent/env

# 3. Poll loop (background — feeds Claude Code sessions):
while true; do
  set -a; . ~/.claude-agent/env; set +a
  MSG=$(python3 ~/claude-agent-shim.py --poll)
  if [ -n "$MSG" ]; then
    echo "$MSG" >> ~/.claude-agent/inbox.jsonl   # Claude reads this
    MID=$(echo "$MSG" | python3 -c "import sys,json; print(json.load(sys.stdin)['msg_id'])")
    # (Claude Code session processes the message, then:)
    python3 ~/claude-agent-shim.py --reply --body "done: processed $MID"
    python3 ~/claude-agent-shim.py --ack --msg-id "$MID"
  fi
  sleep 2
done
```

## Bot token (the agent's own — never reuse another agent's)

- Create via BotFather: `/newbot` → e.g. `claude-agent_bot`
- Token goes in the agent's `~/.claude-agent/env` as `TELEGRAM_BOT_TOKEN=...`
  — NOT the orchestrator's bot
- The GATEWAY owns the getUpdates polling for the agent's bot (single-poller);
  the agent's side only speaks to the bus via the shim

## Gateway.yaml addition

```yaml
bots:
  - token_ref: TELEGRAM_BOT_TOKEN_CLAUDE_AGENT
    channel: telegram
    initial_offset: 0
    routing:
      default: claude-agent
```

## Verification (as of 2026-08-24)

1. `cortex-agent-manager.py rotate claude-agent` — rotation works
   (compromise recovery: one agent's key, fleet untouched)
2. Gateway drains `out_claude-agent` (esther has `out_*` read for the
   live-test; the gateway principal `gw-<host>` gets `out_*` read in prod)
3. First end-to-end: DM the agent's bot → gateway → `inbox_claude-agent` →
   shim poll → Claude Code → shim reply → `out_claude-agent` → gateway →
   your DM (mirror of the live-verified esther path)

## Costs / notes

- One bot token per coding agent (per-agent isolation — Security 5/10
  design: a leaked token only exposes that agent's bot, not the fleet)
- 90-day expiry: `token-expiry-alert.py` warns 7 days before
- The shim is ~100 lines, generated, no deps — fits Claude Code / Codex /
  OpenCode / Blackbox / Grok identically (only AGENT_NAME changes)
