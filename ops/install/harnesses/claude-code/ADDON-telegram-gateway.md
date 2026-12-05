# Optional add-on: Telegram chat for Claude Code (and any other coding agent)

**Audience:** an operator or agent putting a coding agent on its own Telegram bot
through the fleet gateway. Claude Code is the worked example; Pi is
`../pi/ADDON-telegram-gateway.md`.

## The model: one bot per coding agent, one gateway process per bot

| | Pi | Claude Code | agent N |
|---|---|---|---|
| Bot | @TitusPiBot | @TitusCBot | its own bot (BotFather `/newbot`) |
| Config | `~/.steadfaste-fleet/gateway.yaml` | `~/.steadfaste-fleet/gateway-claude.yaml` | `gateway-<agent>.yaml` |
| launchd job | `com.hermes.fleet-gateway` | `com.hermes.fleet-gateway-claude` | `com.hermes.fleet-gateway-<agent>` |
| Token env (in `~/steadfaste-fleet/.env`) | `PI_TELEGRAM_BOT_TOKEN` | `TELEGRAM_BOT_TOKEN_CLAUDE` | `TELEGRAM_BOT_TOKEN_<AGENT>` |
| `state_namespace` | none (the original filenames) | `claude` | `<agent>` (**required**) |
| Adapter | `pi_control.py` | `claude_control.py` | only if its CLI needs one |

All of them run the same daemon code. They also share the same allowlist
(`TELEGRAM_ALLOWED_USERS`) and the same gateway commands.

**`state_namespace` is not optional for a second bot.** Every bot sees the same
chat id for one person. Before namespaces, `/new` on the Claude bot rotated the
Pi chat's session, and `/model opus` switched Pi's model. Each namespace gets its
own `gateway-<ns>-{sessions,models,restarts}.json` and `paired_chats-<ns>.json`.

## Commands (every bot)

The gateway publishes the Telegram `/` menu at startup (`setMyCommands`) and
handles these commands itself, for every agent:

`/new` (fresh session, old one archived) · `/stop` · `/status` · `/model` (picker,
or `/model <name>`, or `/model reset`) · `/compact` · `/restart` · `/help`

Anything else, including other `/commands`, goes to the agent as the message. For
Claude Code, that means its own slash commands and skills run. Add those to the menu
with `menu:` in the bot's config. Names must be `[a-z0-9_]`; an invalid name is left
out with a warning, because Telegram would otherwise reject the whole menu.

## Claude Code specifics (`claude_control.py`)

- **Sessions.** The gateway's id `fleet-claude-<chat>[-gN]` is mapped to a UUID with
  uuid5, because `claude` needs one. The first turn uses `--session-id`; later turns
  use `--resume`. `claude` refuses `--session-id` for an id that already exists, so
  the adapter first looks for the transcript under `~/.claude/projects/*/<uuid>.jsonl`.
- **Work dir and permissions.** `CLAUDE_GATEWAY_WORKDIR` (default `~/steadfaste-fleet`)
  and `CLAUDE_GATEWAY_PERMISSION_MODE` (default `auto`; operator decision,
  2026-12-03). A headless turn cannot prompt. In `auto`, routine reads, edits and
  commands are approved, and risky or outward-facing actions are refused.
- **`/compact`** runs `claude -p --resume <id> /compact`. The adapter counts the
  `compact_boundary` records before and after. Only a new boundary counts as success,
  and the reply shows its token counts.
- **The notify hook.** Every turn runs with `CLAUDE_GATEWAY_TURN=1`.
  `~/.claude/scripts/telegram-notify.sh` (the Stop hook) skips when it is set.
  Otherwise each Telegram reply would be followed by "Claude session … finished".
- **Long turns.** `timeout_s: 1800`. A turn blocks this bot's poll loop until it ends,
  which is the documented asymmetry for sync backends. `/stop` drops queued messages
  but cannot interrupt a running turn. Other bots are separate processes and are
  not affected.
- **Streaming (2026-12-04).** With `stream: true` + `stream_stderr: true` +
  `CLAUDE_GATEWAY_STREAM=1` (the shipped example), a turn is NOT silent: claude runs
  `--verbose --output-format stream-json`, the adapter translates each `tool_use`
  event into a one-line progress message (`🔧 Bash: date -u`) and streams the answer
  text; the gateway shows ONE message, edited in place and throttled, and the final
  answer lands on that same message. Progress never pollutes the reply — stdout
  stays the answer, stderr carries the progress.

## Install

```bash
# 1. token (never in git). For Claude it was already in ~/.claude/telegram.env.
echo 'TELEGRAM_BOT_TOKEN_CLAUDE=<token>' >> ~/steadfaste-fleet/.env   # chmod 600
# 2. config: copy the example, then replace /Users/<user> with absolute paths
cp ~/.steadfaste-fleet/gateway-claude.example.yaml ~/.steadfaste-fleet/gateway-claude.yaml
# 3. validate, then render + load the job
bash ~/.steadfaste-fleet/scripts/install-gateway-agent.sh claude --check
bash ~/.steadfaste-fleet/scripts/install-gateway-agent.sh claude
# macOS (launchd):  tail -f ~/Library/Logs/com.hermes.fleet-gateway-claude.log
# Linux (systemd):  journalctl --user -u fleet-gateway-claude.service -f
```

The installer picks its runner by capability — `launchctl` present means launchd
(macOS), otherwise `systemctl` present means systemd (Linux) — and renders the
same config against the right template. On Linux the unit is
`fleet-gateway-<agent>.service` in `~/.config/systemd/user/`; on macOS it is the
`com.hermes.fleet-gateway-<agent>` launchd job. If the `claude` CLI is not on the
unit's PATH (e.g. a mise/nix wrapper), set `CLAUDE_BIN` to its absolute path in
the config's `backends[0].env` — the adapter looks there first.

The installer refuses to load the job (exit 1) in any of these cases:
- the config is missing, or has no `state_namespace`;
- the token is unset;
- the token is the same bot as Hermes or any other `gateway*.yaml` (two pollers on one bot get a 409);
- the namespace is already taken.

`fleet-update.sh` restarts every per-agent gateway (launchd jobs and systemd
units alike) together with the primary gateway.

## Security notes

- The allowlist (`TELEGRAM_ALLOWED_USERS`) and pairing are the boundary. Anyone who
  controls an allowlisted Telegram account can drive Claude Code in the work dir under
  `auto`. Content Claude reads during a turn can also steer it, within what `auto` allows.
- The Claude bot token is in two files: `~/.claude/telegram.env` (the notify hook)
  and `~/steadfaste-fleet/.env` (the gateway). **When you rotate the token, update both.**
