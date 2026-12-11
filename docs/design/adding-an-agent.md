# Adding an agent to the gateway — it's config, not code

The gateway's `poll → dispatch → reply` loop is agent-agnostic. An agent is a **backend
spec** in `gateway.yaml`; the spec names a **kind**, and a kind is one implementation of the
`BackendAdapter` seam (`ops/scripts/fleet_gateway/backend.py`).

```
human → Telegram → transport → envelope → [ BACKEND ] → reply envelope → transport → human
                                              │
                        kind=hermes  (the bus: inbox_<agent> in, out_<agent> out)
                        kind=command (any CLI coding agent, spawned per turn)
                        kind=<yours> (register_kind — a new protocol, one class)
```

## Add an agent of an existing kind (no code)

```json
"backends": [
  {"name": "esther", "kind": "hermes"},

  {"name": "pi", "kind": "command",
   "command": ["pi", "--model", "openrouter/deepseek/deepseek-flash-latest"],
   "prompt_template": "{body}",
   "timeout_s": 300,
   "reply_mode": "sync",
   "capabilities": ["code", "review"],
   "model": "openrouter/deepseek/deepseek-flash-latest"}
]
```

Spec fields (`AgentSpec`, `ops/scripts/fleet_gateway/agents.py`):

| field | meaning |
|---|---|
| `name` | the agent name — becomes the queue names `inbox_<name>` / `out_<name>`; must be unique |
| `kind` | `hermes` (bus) · `command` (CLI) · anything you register |
| `command` | kind=command: argv list; the prompt is appended as the final argument |
| `prompt_template` | how the inbound message becomes the prompt: `{body}` `{agent}` `{channel}` `{user}` `{model}` |
| `timeout_s` | per-turn wall clock; a timeout is a logged no-reply, never a crash |
| `reply_mode` | `sync` (return the reply now) · `bus` (write it to `out_<name>`, gateway drains) |
| `session` | `none` · `per_chat` — the agent keeps one session per chat, so a conversation has memory |
| `session_args` | how to pass that session: `["--session-id", "{session_id}"]` (must contain `{session_id}`) |
| `stream` | `true` — show the turn's output as it arrives, by editing ONE message (the gateway owns delivery) |
| `capabilities` | free-form, for operators and `health()` — this is what "different functions" looks like |
| `model` | informational, and available to `prompt_template` |
| `subject` | kind=hermes: the UPPER_CASE bus subject for inbound human messages |

`commands` (kind=command) declares operations that are not messages — the gateway
runs the argv and relays the verdict. Every command backend should define a
`commands.doctor` self-check that proves the backend CLI can actually run (e.g.
`claude_control.py doctor` runs `claude --version`). `install-gateway-agent.sh
--check` runs every backend's doctor and REFUSES a backend whose CLI cannot run —
a broken CLI (a mise shim with no activated version, a deleted brew install)
passes every token check yet can never answer a message (measured 2026-12-07),
so runnability is validated before the bot is loaded, not discovered at the
first message.

## Worked example: a Telegram bot answered by pi (verified live)

```json
"backends": [
  {"name": "pi", "kind": "command",
   "command": ["~/.pi/agent/bin/pi", "--model", "openrouter/deepseek/deepseek-flash-latest"],
   "output": "last_line",
   "timeout_s": 300,
   "reply_mode": "sync",
   "capabilities": ["code", "review"],
   "model": "openrouter/deepseek/deepseek-flash-latest"}
],
"bots": [{"token_ref": "TELEGRAM_BOT_TOKEN", "channel": "telegram",
          "routing": {"default": "pi", "overrides": {}}}],
"routing": {"default": "pi", "overrides": {}}
```

Copy: `ops/scripts/gateway-pi.example.yaml`. Three things the live rehearsal taught, all of
which are now spec fields rather than gotchas to rediscover:

- **Absolute path to the binary.** pi's linuxbrew symlink is not on a service PATH; a
  relative command in a systemd context is an agent that answers nothing.
- **`output: last_line`.** pi prints its own session/status line before the answer, so
  `raw` would send that to the human.
- **`timeout_s` sized for a real turn.** A coding turn is not a chat reply.

Verified end to end on a second bot token: the bot's message → the command backend spawned
pi → pi's last line became the reply → Telegram returned `message_id 12`.

## Several coding agents on Telegram: one bot each (2026-12-03)

The pi example above serves ONE bot. To put another coding agent (Claude Code, Codex,
OpenCode, …) on Telegram, give it its **own bot and its own gateway process**. One
daemon serves one bot (`bots[0]`), so you never route two agents through one bot.

| | Pi | Claude Code | Hermes | your agent |
|---|---|---|---|---|
| bot | @TitusPiBot | @TitusCBot | its bot, moved off Hermes's gateway | BotFather `/newbot` |
| config | `~/.steadfaste-fleet/gateway.yaml` | `gateway-claude.yaml` | `gateway-hermes.yaml` | `gateway-<agent>.yaml` |
| token env (`~/steadfaste-fleet/.env`) | `PI_TELEGRAM_BOT_TOKEN` | `TELEGRAM_BOT_TOKEN_CLAUDE` | `TELEGRAM_BOT_TOKEN_HERMES` | `TELEGRAM_BOT_TOKEN_<AGENT>` |
| `state_namespace` | none (original filenames) | `claude` | `hermes` | `<agent>` (**required**) |
| launchd job | `com.fleet.fleet-gateway` | `com.fleet.fleet-gateway-claude` | `com.fleet.fleet-gateway-hermes` | `com.fleet.fleet-gateway-<agent>` |
| adapter | `fleet_gateway/pi_control.py` | `fleet_gateway/claude_control.py` | `fleet_gateway/hermes_control.py` | only if the CLI needs one |

**Steps** (worked example: `ops/install/harnesses/claude-code/ADDON-telegram-gateway.md`):

1. Copy the closest example (`ops/scripts/gateway-claude.example.yaml` or
   `gateway-pi.example.yaml`) to `~/.steadfaste-fleet/gateway-<agent>.yaml`. Set a
   unique `state_namespace`, `bots[0].token_ref`, absolute paths, and `models:`/`menu:`.
2. Put the token in `~/steadfaste-fleet/.env` (mode 600, never in git).
3. `bash ~/.steadfaste-fleet/scripts/install-gateway-agent.sh <agent> --check`, then the
   same command without `--check`. The installer renders the launchd job from the
   gateway plist template and verifies that it loaded. It refuses the config when:
   - it has no namespace, or the namespace is already taken;
   - the token is unset;
   - the token is the Hermes bot or another gateway's bot (two pollers on one bot get a 409);
   - a sibling config it cannot read.
4. `fleet-update.sh` restarts every LOADED per-agent job with the primary gateway.
   A job you unloaded stays unloaded.
5. `fleet-doctor.py` reports one line per gateway config: whether the daemon accepts it,
   the token and CLI checks above, leftover `<placeholders>`, missing files or env names,
   and whether the job is running. `--fix` and `fleet-update.sh` apply the safe repairs
   (`config_repair.py`: a missing `commands.doctor`; a pi config still on the shipped bare
   `pi` command, kept as `<name>.before-repair`). Neither ever starts a stopped bot or
   rewrites a command you customised.

**Hermes.** Hermes has a gateway of its own, which keeps serving Hermes. A Telegram bot
moves to the fleet by being listed in exactly one place: put its token in the fleet env
as `TELEGRAM_BOT_TOKEN_HERMES`, remove it from `~/.hermes/.env`, restart Hermes's
gateway, then install `hermes` as above (example: `gateway-hermes.example.yaml`).
Anything Hermes itself sends to Telegram (cron deliveries, notifications) needs its
own gateway to hold a bot, so check that before moving the only one. Turns run
`hermes chat -Q`, one named Hermes session per Telegram chat, with Hermes's own model
(`default`) and approval settings. There is no `/compact` for this backend.

**Why `state_namespace` is required.** Every bot sees the SAME chat id for one person.
With shared books, `/new` on the Claude bot rotated Pi's session, and `/model opus`
switched Pi's model. `daemon.state_paths()` gives each namespace its own
`gateway-<ns>-{sessions,models,restarts}.json` and `paired_chats-<ns>.json`.

**Commands come free.** Every bot gets the gateway's `/new /stop /status /model
/compact /restart /help` and a Telegram `/` menu (`setMyCommands`). `menu:` adds
agent-native commands, which are forwarded to the agent as prompts. Names must be
`[a-z0-9_]`; one invalid name makes Telegram reject the whole menu, so invalid names
are dropped with a warning.

**Writing an adapter (`<agent>_control.py`) — the checklist the Claude one had to meet.**
Write one when the CLI's flags do not fit `session_args`/`model_args`, or when
`/compact` and model checks are not plain prompts. Measure the CLI first; record the
measurements under `docs/evidence/`, as in
`docs/evidence/claude-telegram-gateway-2026-12-03/claude-cli-session-probes.txt`.

- **Session ids.** The gateway's id is `fleet-<agent>-<chat>[-gN]`. If the CLI wants a
  UUID, map it deterministically (uuid5 with a fixed namespace), or every restart
  starts a new conversation.
- **Create vs continue.** Check whether reusing the create flag fails. Claude's
  `--session-id` refuses an id already in use, so the adapter resumes when a
  transcript exists. Check whether resume crosses work dirs (Claude's does).
- **The prompt is the LAST argv element.** Never parse it as an option, so a message
  like `--help me` stays text.
- **Exit codes:** 0 ok · 1 a genuine negative answer (an unknown model, ran but did
  nothing) · 3 could not run (missing binary, timeout, the CLI exited non-zero or was
  killed). A failed run is never reported as "refused".
- **Prove `/compact` happened.** Claude prints nothing for it, so the adapter counts
  `compact_boundary` records before and after the run. A boundary that already
  existed must not pass for a new one.
- **Hooks.** Mark gateway turns in the child env (Claude: `CLAUDE_GATEWAY_TURN=1`) so
  the operator's hooks can tell them from desk sessions.
- **Permissions.** A headless turn cannot prompt, so choose a mode deliberately and
  record who chose it. Claude uses `auto`, by operator decision.
- Register the adapter in `fleet-update.sh` and cover it with a stub CLI that records
  argv (`tests/test_gateway_multi_agent.py`).

## Add a new KIND (one class, one line)

A different protocol (a hosted API, a websocket agent, an agent that answers on a callback
URL) is a class with the four seam methods, plus registration:

```python
from fleet_gateway.agents import register_kind, AgentSpec, reply_from_origin
import gateway_envelope as env

class HttpAgent:
    """An agent reachable over HTTP. dispatch() returns the reply, or None if silent."""
    def __init__(self, spec: AgentSpec, ctx: dict):
        self.spec, self.endpoint = spec, spec.extra.get("endpoint", "")

    def start(self): pass
    def stop(self): pass
    def poll_replies(self, max_n=5): return []          # sync kind
    def health(self): return {"ok": bool(self.endpoint), "backend": "http"}

    def dispatch(self, envelope: dict):
        inbound = env.validate(envelope)
        text = call_my_api(self.endpoint, inbound["body"])     # your transport
        if not text:
            return None                                        # silent turn is legitimate
        return env.validate(reply_from_origin(inbound, text, agent=self.spec.name))

@register_kind("http")
def _build_http(spec, ctx):
    return HttpAgent(spec, ctx)
```

That is the whole extension: the gateway, transport, routing table, daemon and tests need no
change. `register_kind` exists so the extension point is obvious in a diff.

## The one rule every backend obeys

**Routing comes from the origin envelope, never from the agent.** `reply_from_origin()`
copies `channel`, `channel_user_id` and `thread_id` from the inbound message, because only
the gateway saw the human. An agent decides *what* to say; it never decides *where* it goes.
A backend that wants to choose its own routing is a security bug, not a feature.

## Why validation happens at BUILD time

Every spec is validated before any backend is built, and a bad one is a startup error that
names the entry: unknown kind (with the list of known kinds), `kind=command` with no
command, a duplicate name, an unknown key (a typo'd `comand:` must not silently mean "no
command"), a lowercase `subject` (the bus rejects those), a bad `reply_mode`, a missing
`GATEWAY_SECRET` for a hermes backend.

This is not politeness. The cutover rehearsal lost real messages because a placeholder agent
name (`hermes`, from the example config) had **no queue**: dispatch failed, nothing was
logged, and the offset advanced anyway. A gateway that starts up healthy while silently
dropping every message is the failure this validation exists to prevent.

## Verifying a new agent

1. `python3 -m pytest tests/test_gateway_agent_registry.py -q` — the registry, specs, and
   the command backend (including the failure paths).
2. A **live** turn on a second bot token. Fakes accept whatever you hand them, so a kind
   that "passes the unit tests" can still be a wire mismatch — every fault on this path was
   silent until it met the real bus (docs/design/gateway-reply-path.md).
3. `health()` for the new backend via `/status`, which reports the declared spec.

## Capabilities are declared, not coded

The point of the spec is that adding a coding agent — or giving one a new behaviour — is a
CONFIG change:

| You want | You declare |
|---|---|
| Keep a conversation | `"session": "per_chat"` (the id is deterministic: `fleet-<agent>-<chat>`, so it survives a restart) |
| Show progress while it works | `"stream": true` (the gateway builds the sink; the backend only reports text) |
| Only the agent's answer matters | `"output": "last_line"` |
| The agent writes its own reply to the bus | `"reply_mode": "bus"` (needs `out_<name>` to exist and to be granted) |
| A brand-new kind of agent (HTTP, another CLI shape) | `register_kind(name, cls)` in `fleet_gateway/agents.py` — the daemon never learns what it is talking to |

A backend that can stream advertises `supports_stream = True`; the daemon feature-detects it,
so a backend that cannot stream is not broken by the flag. Streaming is a courtesy: if the
transport cannot edit, or an edit is refused, the answer still arrives through the ordinary
reply path (`tests/test_gateway_streaming.py`).

Unknown spec keys are REFUSED at build time. That is deliberate: a typo (`"streem"`) would
otherwise silently disable the behaviour you asked for, and you would debug the wrong layer.
