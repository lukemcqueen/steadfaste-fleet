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
| 5 | `/stop` ends a running turn | built; live check on the second bot pending | `tests/test_gateway_turns.py::test_stop_ends_the_turn_and_its_children`, real turn | must |
| 6 | A message during a turn is picked up | built (queued, `/stop` acts at once); live check pending | `tests/test_gateway_turns.py::test_a_queued_message_runs_after_the_turn` | must |
| 7 | Approval request you can answer | **no**: a one-off turn that needs approval detaches | `gateway_chat_view._finite_block` | must |
| 8 | Photos and documents reach the agent | **no**: only text and captions | `CommandBackend._base_prompt` | must |
| 9 | Voice messages are transcribed | **no** | same | must |
| 10 | Formatted answers | **no**: `TELEGRAM_PARSE_MODE` unset, Markdown shows literally | `transport.parse_mode` | must |
| 11 | Progress while it works | built; live check pending | `tests/test_gateway_hermes.py::test_a_chat_keeps_one_session_and_shows_progress`, real turn | must |
| 12 | `/model` switches within a conversation | built (a name Hermes lists); live check pending | `tests/test_gateway_hermes.py::test_model_switches_and_resets`, real turn | must |
| 13 | A reaction is not a new request | **no**: starts a turn (Hermes asks Telegram for every update type, and a bot keeps that setting) | `transport.parse` | must |
| 14 | Replying to a message includes what it said | built; live check pending | `tests/test_gateway_turns.py::test_a_reply_carries_what_was_replied_to`, real turn | should |
| 15 | `/compact`, `/new`, `/status`, `/help`, `/restart` | **`/compact` fails** on a chat Hermes has closed once and that is long enough to compress; the bot says to use `/new`. The rest work | real turn, `request_failed` (evidence doc) | should |
| 16 | Hermes's other slash commands | **no** | forwarded as text | list the ones you use |
| 17 | Scheduled job results arrive | from a second bot that Hermes keeps | cron delivery needs a token in Hermes | must |

Rows 8, 9, 10 and 13 are gaps in the shared gateway, so closing them
also improves the Claude and pi bots.

## Plan

Steps 1 to 3 below were written before Build 1, which delivered rows 5, 6, 11,
12 and 14. Rows 7 to 10 and 13 remain.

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

## Build 1: commands, progress and replies (2026-12-11)

Operator request: `/stop`, `/model` and `/compact` on the pi, Claude and Hermes
gateways, progress text while a turn runs, and replying to a message.
Evidence for the Hermes protocol behaviour below, and for checklist rows 1 and
12: `docs/evidence/hermes-acp-probe-2026-12-11.md`.

**Turns leave the poll loop (all three).** A synchronous backend's turn runs in
one worker thread per chat; the production daemon turns this on. Gateway state
(in flight, queue, restart notice) is guarded by one lock. A message sent during
a turn queues as today. `/compact` runs the same way, so messages queue behind
it and `/stop` reaches it; it is refused while a turn is running.

**`/stop`.** Each child agent starts in its own process group. `/stop` marks the
turn stopped, drops the queue, sends SIGTERM to the group and, after a grace
period, SIGKILL to the group and to every descendant seen when the stop began
(Claude Code starts shells in process groups of their own; a first version that
signalled only the group let a real command finish after `/stop`). A stopped turn delivers no answer. It is no longer forwarded to a
command backend as prompt text. The same termination covers timeouts, `/restart`
and the daemon's own SIGTERM, so on macOS and Linux a handled shutdown leaves no agent process behind. The
async bus backend keeps today's forwarding.

**Progress.** One message that is edited: elapsed time and the last five tool
steps, with an elapsed-time heartbeat when an agent reports nothing. When steps
were shown, the answer is sent as a new message (so the phone notifies) and the
progress message becomes "done". Sources: Claude's existing stream; a new
`pi_control.py turn` reading `pi --mode json`; Hermes protocol tool calls.

**Replying.** The envelope carries the replied-to text (or the selected quote),
and the prompt starts with it, marked as quoted material. Replies with no text
(a forum topic's opening service message) add nothing.

**Hermes adapter.** `hermes_control.py` speaks the protocol to `hermes acp`:
- one state file per chat maps the gateway session to the Hermes session id and
  remembers the model it started with; an unknown session starts a new one;
- history replayed while resuming is discarded;
- `/model` uses `session/set_model`, which persists; reset restores the
  remembered model; a name that cannot be resolved fails visibly;
- `/compact` sends Hermes's `/compress` (see the limit below);
- on SIGTERM it sends `session/cancel` before exiting;
- an approval request is refused and the answer says what was refused.

**Existing hosts.** Installed gateway configs are not rewritten. pi progress
needs the new `command` and `stream_stderr` from the example; `/stop`, replies
and the heartbeat work without any config change.

**Known limits.** A message is acknowledged to Telegram when its turn starts, so
a gateway crash mid-turn loses that turn rather than re-running it. Approval
buttons, attachments, voice, formatting and reactions are not in this build.
Windows has no process groups, so `/stop` ends only the direct child there.

### What real turns showed (all three agents, example configs, fake Telegram)

| Step | Claude (haiku) | pi (Claude Haiku 4.5 via OpenRouter) | Hermes (its default) |
|---|---|---|---|
| progress while reading a file | yes | yes | yes |
| answer to a quoted reply | yes | yes | yes |
| `/model` switch and reset | yes | yes | yes |
| `/compact` | 38k to 15k tokens | refused: session too small | **failed**: `request_failed` |
| `/stop` during a shell command; command never completed | yes | yes | yes |

- **pi on the fleet's default model** (`qwen/qwen3-coder-30b-a3b-instruct`) wrote
  its tool calls out as text instead of running them, and one `/compact` never
  answered (300s, and 120s on retry). `/stop` ends it. Neither comes from this
  build; a pi bot needs a model that calls tools.
- **Hermes `/compact`.** Hermes ends a session (`acp_disconnect`) when the
  adapter disconnects and refuses to compress an ended one. Whether Hermes's
  automatic compression fails the same way on a long chat is **not tested**, and
  must be before the cutover.
- **A stopped turn can leave a governance lock** the agent had opened; it expires
  on its own.

