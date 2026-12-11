# Moving the Telegram bot to `fleet-gateway-hermes`: parity checklist and plan

Status 2026-12-11: **not at parity. The bot stays on Hermes's own gateway.**

[fleet-gateway-parity.md](../design/fleet-gateway-parity.md) closed the transport
gaps (what Telegram can carry). This checks what the person on the phone gets from
a command-line backend, from the code and from real Hermes turns.

## Checklist

The cutover happens when every "must" row passes a test and a live check on a
second bot.

| # | What you get on Hermes's gateway | `fleet-gateway-hermes` today | Evidence | Need |
|---|---|---|---|---|
| 1 | Conversation remembered per chat | yes | two real turns | must |
| 2 | Typing indicator | yes | `_TypingKeeper` | must |
| 3 | Long answers split | yes | `chunk_body` tests | must |
| 4 | Only your user is answered | yes | `TELEGRAM_ALLOWED_USERS` | must |
| 5 | `/stop` ends a running turn | **no**: the poll loop is blocked until the turn ends, then `/stop` is sent to the agent as a message | `daemon._forward`, sync dispatch | must |
| 6 | A message during a turn is picked up | **no**: read after the turn | same | must |
| 7 | Approval request you can answer | **no**: a one-off turn that needs approval detaches | `gateway_chat_view._finite_block` | must |
| 8 | Photos and documents reach the agent | **no**: only text and captions | `CommandBackend._base_prompt` | must |
| 9 | Voice messages are transcribed | **no** | same | must |
| 10 | Formatted answers | **no**: `TELEGRAM_PARSE_MODE` unset, Markdown shows literally | `transport.parse_mode` | must |
| 11 | Progress while it works | **no** | no stream for this backend | must |
| 12 | `/model` switches within a conversation | **no**: refused (Hermes freezes a session's options) | real turn, exit 2 | must |
| 13 | A reaction is not a new request | **no**: starts a turn (Hermes asks Telegram for every update type, and a bot keeps that setting) | `transport.parse` | must |
| 14 | Replying to a message includes what it said | **no**: only its id | `transport.parse` | should |
| 15 | `/compact`, `/new`, `/status`, `/help`, `/restart` | all but `/compact` | `daemon._handle_command` | should |
| 16 | Hermes's other slash commands | **no** | forwarded as text | list the ones you use |
| 17 | Scheduled job results arrive | from a second bot that Hermes keeps | cron delivery needs a token in Hermes | must |

Rows 5, 6, 8, 9, 10, 13 and 14 are gaps in the shared gateway, so closing them
also improves the Claude and pi bots.

## Plan

1. **Hermes adapter over ACP** (`hermes acp`) in place of `hermes chat`. It
   advertises saved sessions (`loadSession`), image prompts, a model list and
   approval modes, and the protocol has permission requests, cancel and streamed
   updates. Covers rows 7, 8 (images), 11, 12, 15. ACP is a published protocol, so
   it should survive Hermes's nightly update better than Hermes's internal RPC.
   Prove each capability with a real turn before building on it.
2. **Run turns off the poll loop** in `daemon.py`: one worker per chat, `/stop`
   cancels it, approval requests become buttons that only an allowed user can
   press, and no answer means refused. Covers rows 5, 6, 7.
3. **Messages in and out:** download attachments to a private per-chat folder with
   a size limit, transcribe voice with Hermes's configured transcription, render
   Markdown with the existing plain-text fallback, ignore reactions, quote the
   replied-to text. Covers rows 8, 9, 10, 13, 14.
4. **Live check on a second bot**, every "must" row, then swap tokens: the current
   bot to the fleet, the second one to Hermes.

## Names

| | Claude Code | Hermes |
|---|---|---|
| config | `gateway-claude.yaml` | `gateway-hermes.yaml` |
| service | `fleet-gateway-claude` | `fleet-gateway-hermes` |
| bot token | `TELEGRAM_BOT_TOKEN_CLAUDE` | `TELEGRAM_BOT_TOKEN_HERMES` |
| adapter | `claude_control.py` | `hermes_control.py` |
| working folder | `CLAUDE_GATEWAY_WORKDIR` | `HERMES_GATEWAY_WORKDIR` |
| session variables | `FLEET_SESSION_{HARNESS,KEY,REPO}` | the same |

pi is the one that differs on this Mac: its token is `PI_TELEGRAM_BOT_TOKEN` and
its service is the unsuffixed `fleet-gateway`. The convention is
`TELEGRAM_BOT_TOKEN_PI` and `fleet-gateway-pi`.

## Known limits

- Hermes keeps one bot of its own for scheduled results; two bots is the end state.
- Hermes's own slash commands are not all reproduced (row 16).
