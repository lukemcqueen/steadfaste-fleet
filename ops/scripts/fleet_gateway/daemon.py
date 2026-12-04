"""fleet_gateway.daemon — the standalone gateway daemon (CR3).

Wires the two seams into the full poll → dispatch → reply loop:

    Telegram poll (transport) → parse → route → BackendAdapter.dispatch
        → sync reply → transport.send
    drain_outbound: BackendAdapter.poll_replies → transport.send  (async)

This is `msg-gateway.py`'s `Gateway.poll_bot()` + `drain_outbound()` pattern
with the dispatch/reply step inserted between poll and drain — the difference
is that agent dispatch now goes through the BackendAdapter seam instead of
being hard-wired to the bus. hermes is the first backend; pi and steadfaste
plug in via `backends={name: BackendAdapter}` with zero changes here.

Invariants kept from msg-gateway.py (party-converged):
  - enqueue-then-ack: offset advances ONLY after a turn completes (send or
    silent), never on a failed dispatch.
  - routing lives here (channel_user_id → agent), never in transport/backend.
  - gateway is the ONLY getUpdates consumer per bot (bot_locks on run_locked).

Parity slice 2 (G5/G6/G7, 2026-10-02) — the incumbent's daemon-side behaviour:
  - G5 slash commands: /stop and /status are handled here; /stop is ALSO
    forwarded so the agent can stop the work it started; every other command is
    forwarded with tg_kind="command" rather than becoming prompt prose.
  - G6 busy/interrupt: one in-flight turn per chat, arrivals queue behind it
    (bounded), and /stop clears the queue and suppresses that chat's pending
    replies until the next human message.
  - G7 polling recovery: transient poll errors back off exponentially instead of
    spinning; a conflict stands by, and only PERSISTENT conflicts exit (a real
    second poller must not have its updates stolen).

Slash-command parity for a CLI agent (2026-10-08). Four commands are the ones a
human actually reaches for, and NONE of them can be forwarded to a `kind: command`
agent: pi handles its built-in slash commands only in the interactive/RPC surfaces,
so `/new`, `/model`, `/compact` and `/restart` as prompt text become four
characters of conversation and nothing more. They are therefore gateway-level:

  - `/new`      rotation of the session id (archive, never delete) — sessions.py
  - `/model`    per-chat model override, published on the envelope the backend
                builds its argv from — models.py
  - `/compact`  a session operation, run through the backend's declared control
                command (`commands.compact` in gateway.yaml) — pi speaks RPC
  - `/restart`  exit + the SUPERVISOR's own restart policy: `Restart=always` under
                systemd (exit 0), and a non-zero exit under a launchd job whose plist
                says `SuccessfulExit=false` — read from the job's own plist, never
                assumed. Refused when nothing would bring the process back, naming
                which half is missing. The chat is MARKED (restarts.py) so the
                first reply after the restart carries a one-line confirmation and the
                agent is told the same fact with its prompt — otherwise the only
                available answer to "did you restart?" comes from an agent whose
                session survived, and it says no. Measured 2026-10-08.
"""
from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import sys
import threading
import time
import urllib.error
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:                      # runtime import stays lazy (pairing is opt-in)
    from .models import ModelBook
    from .pairing import PairingStore
    from .restarts import RestartBook
    from .sessions import SessionBook

if __package__ in (None, ""):
    # Run as a script (python3 daemon.py / systemd ExecStart): make the
    # package importable so the relative imports below resolve. Imported as a
    # module (python3 -m fleet_gateway.daemon / from fleet_gateway.daemon)
    # this branch is skipped.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "fleet_gateway"

from .transport import (DEFAULT_POLL_SECONDS, BotConfig, PollingConflict,
                        TransportAdapter, TelegramAdapter)

DEFAULT_BACKEND_AGENT = "hermes"

# The post-restart confirmation. Wording chosen by the operator (Luke, 2026-10-08):
# short, in the chat's voice, and it answers the two questions the restart raises —
# did it work, and did I lose the conversation. Sent by the NEW process at startup
# (so it arrives without the human having to say anything), and used as the footer
# on the first reply when that send could not be delivered.
RESTART_CONFIRMATION = "♻ Gateway restarted successfully. Your session continues."

# The exit code that makes a launchd job start us again. launchd.plist(5) defines a
# handful of KeepAlive conditions, and `SuccessfulExit=false` means the job is
# "restarted in the INVERSE condition" of success — i.e. after a NON-zero exit. So
# the clean exit(0) that systemd's `Restart=always` wants would PARK a launchd job
# with the bot down. 75 is EX_TEMPFAIL, the code the Hermes gateway hands off with on
# macOS (launchd records it as LastExitStatus 19200 = 75 << 8).
LAUNCHD_RELAUNCH_EXIT_CODE = 75

# The KeepAlive conditions launchd actually defines. Anything else in a KeepAlive
# dict — e.g. the `CrashedOrAbnormalExit` the fleet's plists used to carry — is not a
# condition, which leaves launchd with no reason to restart the job at all.
LAUNCHD_KEEPALIVE_CONDITIONS = frozenset(
    {"SuccessfulExit", "NetworkState", "PathState", "OtherJobEnabled", "Crashed"})

# The Telegram `/` menu (setMyCommands). Before 2026-12-03 no fleet-gateway bot
# registered one, so a coding-agent bot showed an empty menu while Hermes showed 60.
# These are the commands THIS daemon handles itself, for EVERY coding agent; agent-
# native commands (forwarded to the agent as prompts — e.g. Claude Code skills) are
# added per bot with `menu:` in that bot's gateway config.
GATEWAY_MENU = (
    ("new", "start a fresh session (the old one is archived)"),
    ("stop", "stop: drop queued messages for this chat"),
    ("status", "gateway status"),
    ("model", "show or switch this chat's model"),
    ("compact", "compact this chat's context"),
    ("restart", "restart the gateway (your session continues)"),
    ("help", "list commands"),
)
# Telegram's rule for a command name. ONE name outside it makes setMyCommands refuse
# the whole list, so entries are filtered (and named) instead of sent.
_TG_COMMAND_NAME = re.compile(r"^[a-z0-9_]{1,32}$")
# A gateway config's `state_namespace` becomes part of state filenames.
_STATE_NAMESPACE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

# ── slice 1a (telegram-agents): lock backend, conflicts, kit config ────────────
# `lock:` — which mechanism makes this process the ONLY getUpdates consumer of its bot.
# Absent = postgres (the fleet's advisory lock, today's behaviour).
LOCK_BACKENDS = ("file", "postgres")
# `on_conflict:` — what a PERSISTENT 409 does. Absent = exit (exit 4 after 3, today).
ON_CONFLICT_MODES = ("exit", "standby")
# The file lock's standby retry. Fixed (not configurable, not a test flag): a second
# local poller retries a non-blocking flock this often until the holder exits.
FILE_LOCK_RETRY_S = 5.0
# After the conflict threshold, `on_conflict: standby` probes Telegram this often.
CONFLICT_PROBE_S = 300.0
# The postgres lock's outage standby: retry cadence and the re-log interval. Both are
# fixed in production and injectable only in-process (run_locked's arguments).
PG_OUTAGE_RETRY_S = 5.0
PG_OUTAGE_RELOG_S = 600.0
PG_OUTAGE_LINE = "⏸️  lock database unreachable — standby until it returns"
# SQLSTATEs that mean "the server is going away / not accepting connections yet".
PG_UNREACHABLE_SQLSTATES = frozenset({"57P01", "57P02", "57P03"})
FILE_LOCK_HELD_LINE = ("⏸️  another telegram-agents process holds this bot — standby, "
                       f"retrying every {FILE_LOCK_RETRY_S:.0f}s")
CONFLICT_STANDBY_LINE = ("⏸️  another program is polling this bot — standing by, "
                         "probing every {probe:.0f}s (on_conflict: standby)")
# The per-user lock directory, below the uid's passwd home (never $HOME/$XDG_*).
_LOCK_DIR_PARTS = (".local", "state", "telegram-agents", "locks")

# `kit: true` (telegram-agents) contract.
_KIT_NAMESPACE = re.compile(r"^(claude|codex|opencode|pi|hermes)-[0-9a-f]{12}$")
_KIT_ENV_KEY = re.compile(r"^TGA_(CLAUDE|CODEX|OPENCODE|PI|HERMES)_[0-9A-F]{12}_[A-Z0-9_]+$")
# The private module name the kit's tga_homes.py is loaded under (by file path).
_TGA_HOMES_MODULE = "_fleet_gateway_tga_homes"


def resolve_user_home(injected=None) -> str:
    """The uid's home from the passwd database — never $HOME, never $XDG_STATE_HOME.

    `injected` (the in-process `user_home` argument / `--test-user-home`) wins.
    """
    if injected:
        return str(injected)
    import pwd
    uid = os.getuid()
    try:
        return pwd.getpwuid(uid).pw_dir
    except Exception:  # noqa: BLE001 — KeyError (no passwd entry) and friends
        raise SystemExit(f"cannot resolve the home directory of uid {uid}")


def _lock_dir_refusal(path: str) -> SystemExit:
    return SystemExit(f"lock dir {path} is not a directory owned by this user")


def _checked_dir_fd(name: str, parent_fd: int, path: str) -> int:
    """Open `name` (relative to `parent_fd`) as a directory WITHOUT following a symlink,
    prove by DESCRIPTOR that it is a directory this uid owns, and correct its mode to
    0700 through the descriptor (never a chmod by path)."""
    import stat as _stat
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError:
        raise _lock_dir_refusal(path)
    try:
        st = os.fstat(fd)
        if not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise _lock_dir_refusal(path)
        os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_lock_dir(user_home: str) -> tuple:
    """`<user_home>/.local/state/telegram-agents/locks` → (descriptor, path).

    Missing components are created ONE AT A TIME with mode 0700 relative to their
    parent's descriptor, then checked and corrected by descriptor. Pre-existing
    PARENTS are trusted as the user's own (followed, left as they are); the LEAF
    `locks` dir is always checked: opened O_NOFOLLOW, owner and type proven with
    fstat, mode corrected with fchmod.
    """
    path = str(user_home)
    try:
        parent_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        raise _lock_dir_refusal(path)
    try:
        last = len(_LOCK_DIR_PARTS) - 1
        for i, name in enumerate(_LOCK_DIR_PARTS):
            path = os.path.join(path, name)
            created = False
            try:
                os.mkdir(name, 0o700, dir_fd=parent_fd)
                created = True
            except FileExistsError:
                pass
            except OSError:
                raise _lock_dir_refusal(path)
            if created or i == last:
                fd = _checked_dir_fd(name, parent_fd, path)
            else:
                try:   # a pre-existing parent: trusted, followed
                    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent_fd)
                except OSError:
                    raise _lock_dir_refusal(path)
            os.close(parent_fd)
            parent_fd = fd
        return parent_fd, path
    except BaseException:
        try:
            os.close(parent_fd)
        except OSError:
            pass
        raise


def file_lock_name(token: str) -> str:
    import hashlib
    return f"bot-{hashlib.sha256(token.encode()).hexdigest()[:16]}.lock"


def acquire_file_lock(token: str, user_home: str):
    """Try the per-bot file lock once (non-blocking). → the held descriptor, or None
    when another process holds it. The descriptor must stay open for the process
    lifetime; the kernel releases the lock on exit or crash."""
    import fcntl
    import stat as _stat
    dir_fd, dir_path = open_lock_dir(user_home)
    name = file_lock_name(token)
    path = os.path.join(dir_path, name)
    try:
        try:
            fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
                         dir_fd=dir_fd)
        except OSError:
            raise SystemExit(f"lock file {path} is not a regular file owned by this user")
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise SystemExit(f"lock file {path} is not a regular file owned by this user")
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd


def lock_unreachable(exc: BaseException, connected_once: bool) -> bool:
    """True when `exc`, raised by the postgres LOCK's own operations, means the lock
    database is unreachable (stand by) rather than broken (propagate, as today).

    Only a psycopg OperationalError qualifies: SQLSTATE 57P01/57P02/57P03, or no
    SQLSTATE at all (refused/reset/lost) — the latter only once this process has
    connected successfully at least once, so a first-connect config error still crashes.
    """
    try:
        import psycopg
    except ImportError:
        return False
    if not isinstance(exc, psycopg.OperationalError):
        return False
    state = getattr(exc, "sqlstate", None)
    if state in PG_UNREACHABLE_SQLSTATES:
        return True
    return state is None and connected_once


def validate_test_api_base(url: str) -> str:
    """`--test-api-base` accepts only an http(s) URL whose host is a LOOPBACK IP
    literal (127.0.0.0/8 or ::1). No name is accepted, not even `localhost`."""
    import ipaddress
    import urllib.parse as _up
    parsed = _up.urlsplit(url)
    host = parsed.hostname or ""
    ok = parsed.scheme in ("http", "https")
    try:
        ip = ipaddress.ip_address(host)
        ok = ok and (ip in ipaddress.ip_network("127.0.0.0/8")
                     or ip == ipaddress.ip_address("::1"))
    except ValueError:
        ok = False
    if not ok:
        raise SystemExit(f"--test-api-base {url}: only a loopback IP literal "
                         "(127.0.0.0/8 or ::1) is accepted")
    return url.rstrip("/")


def build_menu(extra=None) -> list:
    """GATEWAY_MENU + the config's `menu:` → [(name, description)], Telegram-valid only.

    `extra` accepts {"name": "description"}, [{"command":, "description":}] or
    ["name", ...]. An invalid or duplicate name is dropped WITH a warning naming it.
    """
    items = list(GATEWAY_MENU)
    if isinstance(extra, dict):
        raw = list(extra.items())
    elif isinstance(extra, list):
        raw = [((e.get("command") or e.get("name")), e.get("description"))
               if isinstance(e, dict) else (e, None) for e in extra]
    else:
        raw = []
    for name, desc in raw:
        name = str(name or "").strip().lstrip("/")
        if not _TG_COMMAND_NAME.match(name):
            print(f"⚠️  gateway menu: {name!r} is not a valid Telegram command "
                  "name ([a-z0-9_], 1-32 chars) — left out of the / menu",
                  file=sys.stderr)
            continue
        items.append((name, (str(desc or "").strip() or f"/{name}")[:256]))
    out, seen = [], set()
    for name, desc in items:
        if name in seen:
            print(f"⚠️  gateway menu: /{name} listed twice — kept the first",
                  file=sys.stderr)
            continue
        seen.add(name)
        out.append((name, desc))
    return out


def state_paths(state_dir: Path, deploy_home: Path, namespace: str = "") -> dict:
    """Where this gateway keeps per-chat state.

    One gateway process serves one bot, and several coding agents each get their own
    bot (pi, claude, ...). Every one of those bots sees the SAME chat id for one human,
    so per-chat state must not be shared: on a shared book, `/new` on the Claude bot
    rotated the Pi chat's session and `/model opus` switched Pi's model. The empty
    namespace keeps the exact filenames used before namespaces existed, so the
    original gateway needs no migration.
    """
    if namespace and not _STATE_NAMESPACE.match(namespace):
        raise SystemExit(
            f"gateway config: state_namespace {namespace!r} must match "
            f"{_STATE_NAMESPACE.pattern} (it becomes part of state filenames)")
    tag = f"-{namespace}" if namespace else ""
    return {
        "sessions": state_dir / f"gateway{tag}-sessions.json",
        "models": state_dir / f"gateway{tag}-models.json",
        "restarts": state_dir / f"gateway{tag}-restarts.json",
        "pairing": deploy_home / f"paired_chats{tag}.json",
    }


def _as_chat_id(chat):
    """A marker's chat key back to the id type the transport expects.

    The book is JSON, so keys are strings; Telegram wants the int. A non-numeric
    key is passed through rather than dropped — the transport knows its own ids.
    """
    try:
        return int(str(chat))
    except ValueError:
        return chat


def _answers_async(backend) -> bool:
    """True when this backend's reply arrives LATER (poll_replies), not in dispatch.

    Declared by the backend (`async_replies`), never inferred from a None reply:
    a synchronous CLI agent returns None when it had nothing to say, and treating
    that as "still waiting" wedges the chat permanently.

    A backend whose attribute RAISES (a property touching uninitialised state) is
    reported and read as synchronous: sync is the safe direction — it frees the chat
    instead of leaving it waiting forever — whereas letting the exception out would
    kill the poll loop and take every chat with it.
    """
    try:
        return bool(getattr(backend, "async_replies", False))
    except Exception as e:  # noqa: BLE001 — never let one backend's attribute stop the loop
        print(f"⚠️  backend {type(backend).__name__}.async_replies raised ({e}); "
              f"treating it as synchronous", file=sys.stderr)
        return False


class _TypingKeeper(threading.Thread):
    """Keep the "typing…" prompt alive while the poll loop is BLOCKED in a turn.

    The loop is single-threaded, so a synchronous backend (a CLI agent) blocks
    inside dispatch for the whole turn and ``Gateway._refresh_typing()`` — called
    once per poll cycle — never runs. Telegram clears a chat action after ~5s, so
    on the second bot a long pi turn showed NO typing prompt at all, while the
    hermes backend (async, returns immediately) kept it alive. UX only: every call
    is best-effort and a failure can never affect delivery.
    """

    def __init__(self, gateway, interval_s: float = 4.0):
        super().__init__(daemon=True, name="fleet-gateway-typing")
        self.gateway = gateway
        self.interval_s = interval_s
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                self.gateway._refresh_typing()
            except Exception as e:  # noqa: BLE001 — UX must never kill the loop
                print(f"⚠️  typing keeper: {e}", file=sys.stderr)

    def stop(self) -> None:
        self._stop.set()


class _Streamer:
    """Show a turn's progress by editing ONE message (never a message per partial).

    Throttled because Telegram rate-limits edits: a partial every line would be rejected and
    would also be unreadable. On any failure it gives up (failed=True) and the final text is
    delivered normally — streaming is a courtesy, never the delivery path.
    """

    MIN_INTERVAL_S = 1.5

    def __init__(self, gateway, chat, envelope):
        self.gw = gateway
        self.chat = chat
        self.thread_id = (envelope or {}).get("thread_id")
        self.message_id = None
        self.last_sent = ""
        self.last_at = 0.0
        self.failed = False

    @property
    def streamed(self) -> bool:
        return self.message_id is not None and not self.failed

    def partial(self, text: str) -> None:
        if self.failed or not text or text == self.last_sent:
            return
        now = time.time()
        if now - self.last_at < self.MIN_INTERVAL_S:
            return
        self.last_at = now
        self.last_sent = text
        tr = self.gw.transport
        if self.message_id is None:
            send_text = getattr(tr, "send_text", None)
            if not send_text:
                self.failed = True
                return
            self.message_id = send_text(self.chat, text, self.thread_id)
            if self.message_id is None:
                self.failed = True
        elif not tr.edit_message(self.chat, self.message_id, text):
            self.failed = True

    def finish(self, final_text: str) -> bool:
        """True when the streamed message already carries the final text (do not resend)."""
        if not self.streamed:
            return False
        if not final_text or final_text == self.last_sent:
            return True
        return bool(self.gw.transport.edit_message(self.chat, self.message_id, final_text))


class Gateway:
    """The decoupled gateway daemon. Transport ↔ BackendAdapter."""

    def __init__(self, transport: TransportAdapter, backends: dict,
                 default_agent: str = DEFAULT_BACKEND_AGENT,
                 routing_overrides: dict | None = None,
                 allowed_users: set | None = None,
                 pairing: "PairingStore | None" = None,
                 sessions: "SessionBook | None" = None,
                 models: "ModelBook | None" = None,
                 restarts: "RestartBook | None" = None,
                 model_menu: list | None = None,
                 model_page_size: int = 6):
        self.transport = transport
        self.backends = backends          # agent_name -> BackendAdapter
        self.default_agent = default_agent
        self.routing_overrides = routing_overrides or {}
        # Sender allowlist (TELEGRAM_ALLOWED_USERS). None means "not gated
        # here" — build_gateway requires it, so production is never None.
        self.allowed_users = allowed_users
        # DM pairing (opt-in): an unknown sender can request enrolment, but their message
        # is NEVER dispatched until an already-allowed user approves the code.
        self.pairing = pairing
        # Per-chat session generations (/new). None = rotation not configured, in
        # which case a chat keeps one session forever (the behaviour before /new).
        self.sessions = sessions
        # Per-chat model overrides (/model). None = switching not configured, in
        # which case every chat runs the backend's configured default.
        self.models = models
        # Unseen /restart markers: the gateway cannot tell a human it restarted
        # AFTER it restarted, so the first reply once it is back does.
        self.restarts = restarts
        # The `/model` PICKER's list (2026-10-12). Gateway-owned, not backend-owned: a
        # menu is a UI decision, and a backend's raw model list can run to hundreds of
        # entries (pi lists every OpenRouter model) — an operator curates the handful
        # worth switching between, in gateway.yaml. Empty = the text-only `/model`.
        raw_menu = list(model_menu or [])
        self.model_menu = [str(m).strip() for m in raw_menu if str(m).strip()]
        # Say so when an entry vanishes: a blank line in the YAML config silently
        # shortening the picker is a config error the operator cannot see otherwise.
        if len(self.model_menu) != len(raw_menu):
            print(f"⚠️  gateway.yaml models: {len(raw_menu) - len(self.model_menu)} "
                  f"blank entr{'y' if len(raw_menu) - len(self.model_menu) == 1 else 'ies'} "
                  f"ignored ({len(self.model_menu)} usable)", file=sys.stderr)
        self.model_page_size = max(1, int(model_page_size or 6))
        # A menu is only meaningful where a backend can TAKE a model (2026-10-12). On a
        # host whose backend is a shim — no model_args — a selection would be stored and
        # never applied, so the menu would look live and do nothing. Say so at startup.
        if self.model_menu and not any(
            getattr(getattr(b, "spec", None), "model_args", None) for b in self.backends.values()
        ):
            print("⚠️  gateway.yaml configures models: for the /model picker, but no backend "
                  "declares model_args — a selection would be stored and never applied: the "
                  "menu is a no-op on this host until a backend takes {model}.", file=sys.stderr)
        # offset tracks the transport's own offset (transport owns the truth).
        self.offset = getattr(transport, "offset", 0)

        # ── per-chat turn state (G5/G6: slash dispatch, busy/interrupt) ────
        # A turn is IN FLIGHT from dispatch until its reply is drained. The
        # incumbent serializes turns per chat and lets /stop interrupt; the
        # target fired every message straight at the agent with no state at
        # all. Now: one in-flight turn per chat, arrivals queue behind it, and
        # /stop clears both the pending replies and the queue.
        self.inflight: dict = {}      # chat_id -> {"ts": float, "envelope": dict}
        self.queues: dict = {}        # chat_id -> [envelope, ...]
        self.suppressed: set = set()  # chat_id -> drop replies until next user msg
        self.max_queue = int(os.environ.get("GATEWAY_MAX_QUEUE_PER_CHAT", "5") or 5)

        # ── poll health (G7: recovery) ──────────────────────────────
        self.consecutive_failures = 0
        self.consecutive_conflicts = 0
        self.max_conflicts = int(os.environ.get("GATEWAY_MAX_POLL_CONFLICTS", "3") or 3)
        # ── slice 1a: set by build_gateway from the config (defaults = today) ──
        self.lock = "postgres"            # `lock:` file | postgres
        self.on_conflict = "exit"         # `on_conflict:` exit | standby
        self.conflict_episode = False     # standby: logged once per episode
        self.test_probe_s = None          # --test-intervals: every poll wait
        self.user_home = None             # --test-user-home / in-process injection
        self.lock_token = None            # the bot token the file lock is keyed on

    # ── routing ────────────────────────────────────────────────
    def route(self, chat_id) -> str:
        if chat_id is not None and str(chat_id) in self.routing_overrides:
            return str(self.routing_overrides[str(chat_id)])
        return self.default_agent

    # ── one inbound poll cycle ─────────────────────────────────
    def poll_once(self) -> None:
        """getUpdates → parse → route → (command | dispatch) → reply."""
        try:
            updates = self.transport.get_updates(timeout=30)
        except (urllib.error.HTTPError, PollingConflict) as e:
            code = getattr(e, "code", None)
            if isinstance(e, PollingConflict) or code == 409:
                self._note_conflict(e)
                return
            self.consecutive_failures += 1
            print(f"⚠️  getUpdates HTTP {code} ({self.consecutive_failures} in a "
                  f"row) — backing off {self._poll_delay():.0f}s", file=sys.stderr)
            return
        except Exception as e:
            self.consecutive_failures += 1
            print(f"⚠️  poll error ({self.consecutive_failures} in a row): {e} "
                  f"— backing off {self._poll_delay():.0f}s", file=sys.stderr)
            return

        self.consecutive_failures = 0
        self.consecutive_conflicts = 0
        self.conflict_episode = False     # a successful getUpdates ends the episode
        for upd in updates:
            uid = upd.get("update_id")
            if uid is None:
                continue
            self._turn(upd)
            self.offset = max(self.offset, uid + 1)
            # Persist through the transport when it supports it (Telegram does), so a
            # restart resumes at the last CONSUMED update instead of re-reading from
            # initial_offset. Falls back to the bare attribute for a transport that
            # has an offset but nowhere to keep it.
            _set_offset = getattr(self.transport, "set_offset", None)
            if _set_offset is not None:
                _set_offset(self.offset)
            elif hasattr(self.transport, "offset"):
                self.transport.offset = self.offset

    def _turn(self, raw: dict) -> None:
        """One app event → parse → route → (command | dispatch) → reply."""
        envelope = self.transport.parse(raw)
        if envelope is None:
            return
        if self.allowed_users is not None:
            sender = str(envelope.get("channel_user_id"))
            if not self._sender_allowed(sender):
                if self.pairing is not None:
                    # Enrolment path: reply with a code, tell the owner, and DISPATCH
                    # NOTHING. The agent must never see an unpaired sender's text.
                    self._pair_request(envelope, sender)
                    return
                print(f"⛔ dropped sender {sender} — not in "
                      "TELEGRAM_ALLOWED_USERS", file=sys.stderr)
                return
        chat = envelope.get("channel_user_id")
        # Publish the chat's session generation BEFORE any dispatch, so the backend
        # derives the right session id. `/new` bumps it (see _handle_new) and this is
        # read per message, so every later turn picks up the new generation while an
        # envelope already queued keeps the one it was sent under.
        if self.sessions is not None:
            envelope["session_generation"] = self.sessions.generation(chat)
        # Publish the chat's MODEL override the same way, and for the same reason: the
        # backend builds the argv, so "which model answers this chat" has to travel with
        # the envelope. Empty string = the backend's configured default.
        if self.models is not None:
            envelope["model_override"] = self.models.get(chat)
        # If this chat pressed /restart and has not been told yet, hand the FACT to
        # the agent as well: the session survived the restart, so an agent asked
        # "did you restart?" otherwise answers "no" — truthfully about the session,
        # wrongly about the gateway, and it is the only answer the human can get.
        if self.restarts is not None and envelope.get("tg_kind") == "message":
            notice = self.restarts.pending(chat)
            if notice:
                envelope["restart_notice"] = notice.get("ts")
                # Only when the gateway could NOT announce it at startup does the
                # first reply have to carry the news itself.
                if not notice.get("announced"):
                    envelope["restart_footer"] = notice.get("ts")
        # A new human message lifts a previous /stop suppression.
        if envelope.get("tg_kind") == "message":
            self.suppressed.discard(chat)
        # A button press: clear its spinner immediately. The agent decides what the choice
        # MEANS; the gateway only acknowledges that it was received (best-effort). Ours
        # (the /model picker) is handled here and never becomes prompt prose — a menu
        # button forwarded to the agent would arrive as the verbatim string
        # "[callback: mdl:sel:2]" and be answered in words.
        if envelope.get("tg_kind") == "callback":
            self._answer_callback(envelope)
            if self._handle_model_callback(chat, envelope):
                return
        envelope["to_agent"] = self.route(chat)
        backend = self.backends.get(envelope["to_agent"])
        if backend is None:
            print(f"⚠️  no backend for agent {envelope['to_agent']}",
                  file=sys.stderr)
            return

        command = self._command_of(envelope)
        if command is not None and self._handle_command(command, envelope, backend):
            return

        self._dispatch_or_queue(chat, envelope, backend)

    # ── slash commands (G5) ────────────────────────────────────
    @staticmethod
    def _command_of(envelope: dict):
        """`/stop`, `/stop@MyBot `, or None. Only a leading token counts."""
        body = (envelope.get("body") or "").strip()
        if not body.startswith("/") or len(body) < 2:
            return None
        return body.split()[0].split("@")[0].lower()

    def _handle_command(self, command: str, envelope: dict, backend) -> bool:
        """Handle a gateway-level command. True = consumed (do not dispatch again)."""
        chat = envelope.get("channel_user_id")
        if command in ("/approve", "/deny") and self.pairing is not None:
            return self._handle_pair_command(command, envelope)
        if command == "/stop":
            dropped = self._interrupt(chat)
            # ALSO forward it: the gateway can drop a pending reply, but only the
            # agent can stop work it has already started. tg_kind marks it as a
            # command so it is never mistaken for a prompt.
            self._forward(envelope, backend)
            self._reply(chat, f"🛑 /stop sent to {envelope.get('to_agent')}; "
                              f"dropped {dropped} queued message(s)")
            return True
        if command == "/status":
            self._reply(chat, self._status_line())
            return True
        if command == "/help":
            menu = getattr(self, "menu", None) or build_menu()
            lines = "\n".join(f"/{n} — {d}" for n, d in menu)
            self._reply(chat, f"{lines}\n\nAnything else (including other /commands) "
                              "is sent to the agent.")
            return True
        if command == "/new":
            return self._handle_new(chat, envelope, backend)
        if command == "/model":
            return self._handle_model(chat, envelope, backend)
        if command == "/compact":
            return self._handle_compact(chat, envelope, backend)
        if command == "/restart":
            return self._handle_restart(chat)
        # Unknown command → forward, so the agent (or a later backend) owns it
        # instead of the text silently becoming part of a prompt.
        self._forward(envelope, backend)
        return True

    def _forward(self, envelope: dict, backend) -> None:
        """Send a command envelope straight through — never queued behind a turn."""
        envelope["tg_kind"] = "command"
        reply = backend.dispatch(envelope)
        if reply is not None:            # synchronous backend answers immediately
            self.transport.send(reply)

    def _annotate_restart(self, reply: dict, chat) -> None:
        """Fallback path: append the confirmation to the first reply, and consume it.

        The PRIMARY path is `announce_restarts()` at startup, which tells the chat
        without waiting for it to speak. This runs when that could not happen (the
        send failed, or the marker was written by a process whose successor could
        not reach the chat). Either way the marker is consumed here, after the agent
        has been told the same fact with its prompt.
        """
        if self.restarts is None or not isinstance(reply, dict):
            return
        notice = self.restarts.pending(chat)
        if not notice:
            return
        if not notice.get("announced"):
            body = str(reply.get("body") or "")
            reply["body"] = f"{body}\n\n{RESTART_CONFIRMATION}"
        self.restarts.clear(chat)

    def announce_restarts(self) -> int:
        """Tell every chat that waited on a /restart that the gateway is back.

        Called ONCE at startup, before polling: the restart happened while the only
        process that knew about it was exiting, so a chat has no way to see it —
        earlier today a genuinely restarted gateway (NRestarts=1) left Luke asking
        the agent whether it had restarted, and the agent said no. Returns how many
        chats were told; a failed send leaves the marker so the reply path retries.
        """
        if self.restarts is None:
            return 0
        told = 0
        for chat, _mark in self.restarts.unannounced():
            try:
                self.transport.send({"channel_user_id": _as_chat_id(chat),
                                     "body": RESTART_CONFIRMATION})
            except Exception as e:  # noqa: BLE001 — a notice must never stop startup
                print(f"⚠️  could not announce the restart to chat {chat}: {e} "
                      f"(the next reply there will carry it)", file=sys.stderr)
                continue
            self.restarts.mark_announced(chat)
            told += 1
        if told:
            print(f"♻ announced the restart to {told} chat(s)", file=sys.stderr)
        return told

    def _reply(self, chat, text: str) -> None:
        if chat is None:
            return
        self.transport.send({"channel_user_id": chat, "body": text})

    def _status_line(self) -> str:
        busy = ",".join(str(c) for c in self.inflight) or "none"
        queued = sum(len(q) for q in self.queues.values())
        return (f"gateway ok · backends: {','.join(sorted(self.backends))} · "
                f"in flight: {busy} · queued: {queued}")

    # ── /model: which model answers THIS chat ──────────────────
    def _handle_model(self, chat, envelope: dict, backend) -> bool:
        """Show, switch, or clear this chat's model.

        Handled here rather than forwarded, for the same reason as `/new`: the
        model lives in the argv the BACKEND builds, and the gateway is the only
        component that persists per-chat state. Forwarded, `/model x` is prompt
        prose — pi answers it in words (and keeps running the old model), which is
        exactly the silent no-op this replaces.

        Scope is one chat (the incumbent's session-scoped `/model <name>`): a
        switch here never moves another chat, and a chat that never switches keeps
        running the configured default.
        """
        if self.models is None:
            self._reply(chat, "Model switching is not configured on this gateway — "
                              "this chat uses the backend's default model.")
            return True
        args = (envelope.get("body") or "").split()
        want = " ".join(args[1:]).strip() if len(args) > 1 else ""
        default = str(getattr(getattr(backend, "spec", None), "model", "") or "").strip()
        current = self.models.get(chat)

        if not want or want.lower() in ("status", "show"):
            if self.model_menu:
                self._send_model_menu(chat, 0)
                return True
            where = f"this chat: {current}" if current else \
                    f"this chat: {default or '(backend default)'}"
            tail = f" · default: {default}" if current and default else ""
            self._reply(chat, f"🧠 {where}{tail}\n"
                              "/model <name> to switch · /model reset for the default")
            return True
        if want.lower() in ("reset", "default", "clear"):
            had = self.models.clear(chat)
            self._reply(chat, (f"↩️ model reset to the default ({default or 'backend default'})."
                               if had else
                               "This chat was already on the default model."))
            return True

        # Optional validation: a spec may declare a `check_model` command. Without
        # it we accept the name and say so — a typo then surfaces on the next turn
        # (the backend reports a failed turn rather than going silent).
        check = None
        controller = getattr(backend, "control", None)
        if controller is not None and "check_model" in (getattr(backend.spec, "commands", {}) or {}):
            rc, out, err = controller("check_model", envelope, model=want)
            if rc == 1:
                self._reply(chat, f"❌ {want} is not a model this agent can use.\n"
                                  f"{err or out}")
                return True
            if rc == 3:
                check = (" (could not verify it against the agent's model list — "
                         "if the next turn reports a model error, use /model reset)")
            elif out:
                check = f" ({out})"
        self.models.set(chat, want)
        self._reply(chat, f"🧠 model for this chat set to {want}{check or ''}.\n"
                          "Applies from your next message · /model reset restores "
                          f"{default or 'the default'}.")
        return True

    # ── /model picker: the inline menu behind the same command ──
    # The text form (`/model <name>`, `/model reset`) is unchanged; this is the same
    # contract with a UI a phone can use. Everything here is re-rendered from current
    # state, so a stale button can only ever be out of range — never a different model
    # than the one it showed.
    PICKER_PREFIX = "mdl:"

    def _backend_default_model(self, chat) -> str:
        """The model this chat runs with no override — the backend's configured one."""
        backend = self.backends.get(self.route(chat)) if chat is not None else None
        spec = getattr(backend, "spec", None)
        return str(getattr(spec, "model", "") or "").strip()

    def _model_menu_view(self, chat, page: int = 0):
        """(text, buttons) for one page. Pure: no send, no state change."""
        names = self.model_menu
        size = self.model_page_size
        pages = max(1, (len(names) + size - 1) // size)
        page = max(0, min(int(page), pages - 1))
        current = (self.models.get(chat) if self.models is not None else "") or ""
        default = self._backend_default_model(chat)
        # The model IN FORCE, which is the backend's default until this chat switches.
        # Marking only an override would show an unmarked list to every chat that never
        # switched — i.e. to everyone, most of the time.
        effective = current or default

        rows = []
        for idx in range(page * size, min(len(names), (page + 1) * size)):
            name = names[idx]
            mark = "✅ " if name == effective else ""
            rows.append([{"text": f"{mark}{name}",
                          "data": f"{self.PICKER_PREFIX}sel:{idx}"}])
        nav = []
        if page > 0:
            nav.append({"text": "◀ prev", "data": f"{self.PICKER_PREFIX}pg:{page - 1}"})
        if page < pages - 1:
            nav.append({"text": "next ▶", "data": f"{self.PICKER_PREFIX}pg:{page + 1}"})
        if current:
            nav.append({"text": "↩︎ default", "data": f"{self.PICKER_PREFIX}rst"})
        if nav:
            rows.append(nav)

        head = f"🧠 model for this chat: {current or default or '(backend default)'}"
        if pages > 1:
            head += f" · page {page + 1}/{pages}"
        return head + "\nTap a model to switch · /model <name> still works", rows

    def _send_model_menu(self, chat, page: int = 0) -> None:
        """Post the picker as a NEW message (what a bare `/model` does)."""
        if chat is None:
            return
        text, buttons = self._model_menu_view(chat, page)
        self.transport.send({"channel_user_id": chat, "body": text, "buttons": buttons})

    def _handle_model_callback(self, chat, envelope: dict) -> bool:
        """A press on the picker. True = consumed (never dispatched to the agent).

        The callback data is an INDEX rather than the model name: Telegram caps
        `callback_data` at 64 bytes and a model id can run to 40+, and re-rendering from
        current state means an out-of-range button can never apply a model that is no
        longer in the list.
        """
        body = str(envelope.get("body") or "")
        if not body.startswith(f"[callback: {self.PICKER_PREFIX}"):
            return False
        parts = body[len("[callback: "):-1].split(":")
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""
        is_index = arg.isdigit()

        if action == "sel":
            if not is_index or int(arg) >= len(self.model_menu):
                # The list moved under the button (config edit, restart). Say so rather
                # than guess: applying "index N" of a NEW list switches someone to a
                # model they never picked.
                self._reply(chat, "⚠️ That model is no longer in the list — send /model again.")
                return True
            idx = int(arg)
            if self.models is not None:
                self.models.set(chat, self.model_menu[idx])
            chosen = self.model_menu[idx]
            text = (f"🧠 model for this chat set to {chosen}.\n"
                    "Applies from your next message · /model reset restores the default.")
            page = idx // self.model_page_size
        elif action == "rst":
            if self.models is not None:
                self.models.clear(chat)
            text = (f"↩︎ model reset to the default "
                    f"({self._backend_default_model(chat) or 'backend default'}).")
            page = 0
        else:                                   # "pg", and anything else under our prefix
            text, page = "", (int(arg) if is_index else 0)

        menu_text, buttons = self._model_menu_view(chat, page)
        self._edit_menu(chat, envelope, (text + "\n\n" if text else "") + menu_text, buttons)
        return True

    def _edit_menu(self, chat, envelope: dict, text: str, buttons) -> None:
        """Rewrite the picker in place; a transport without edit_message still answers."""
        edit = getattr(self.transport, "edit_message", None)
        msg_id = envelope.get("tg_msg_id")
        if edit is None or msg_id is None or chat is None:
            self._reply(chat, text)
            return
        try:
            edit(chat, msg_id, text, buttons)
        except Exception as e:  # noqa: BLE001 — UX must never break the turn
            print(f"⚠️  could not rewrite the /model menu: {e}", file=sys.stderr)

    # ── /compact: ask the agent to compact ITS session ─────────
    def _handle_compact(self, chat, envelope: dict, backend) -> bool:
        """Compact this chat's agent-side context.

        Compaction is a session operation, not a message: pi handles `/compact`
        only in its interactive/RPC surfaces, so forwarding the text would just
        add the four characters to the conversation. The backend declares HOW
        (`commands.compact` in gateway.yaml); the gateway only decides WHEN.

        The interim line matters: a real compaction is an LLM call over the whole
        session (measured ~1m46s on a 71-message pi session) and this call blocks
        the turn, so silence for two minutes reads as a hung bot.
        """
        controller = getattr(backend, "control", None)
        if controller is None:
            self._reply(chat, "⚠️ /compact is not supported by this agent backend.")
            return True
        self._reply(chat, "🗜️ compacting this chat's context — this can take a minute…")
        rc, out, err = controller("compact", envelope)
        if rc == 0:
            self._reply(chat, f"🗜️ {out or 'context compacted.'}")
        elif rc == 3:
            self._reply(chat, f"⚠️ /compact could not run: {err or out}")
        elif rc == 2:
            self._reply(chat, "⚠️ /compact is not supported by this agent backend.")
        else:
            self._reply(chat, f"⚠️ /compact: {err or out or 'the agent refused it'}")
        return True

    # ── /restart: bring the gateway back with fresh code ───────
    RESTART_EXIT_DELAY_S = 1.5

    def _own_unit_name(self) -> str:
        """The systemd unit THIS process runs under, from its own cgroup, or "".

        INHERITED-ENV TRAP: systemd exports INVOCATION_ID into the unit's whole
        process tree, so a daemon started by hand from a shell that lives inside
        another service (an agent session, say) sees it too and would believe a
        restart was survivable. The cgroup names the unit we are actually in.
        """
        try:
            cgroup = Path("/proc/self/cgroup").read_text()
        except OSError:
            return ""
        for line in cgroup.splitlines():
            tail = line.rsplit(":", 1)[-1].rstrip("/").rsplit("/", 1)[-1]
            if tail.endswith(".service"):
                return tail
        return ""

    def _supervised_by_systemd(self) -> bool:
        """Will systemd bring THIS process back if it exits?

        Three checks, because each one alone is fooled: the unit env must be
        present, our cgroup must name a unit, and OUR PID must be that unit's
        MainPID (so being a child of someone else's service does not count).
        Anything unverifiable returns False — refusing costs a manual restart,
        while a wrong True silently takes the bot down.
        """
        if not (os.environ.get("INVOCATION_ID") or os.environ.get("JOURNAL_STREAM")):
            return False
        unit = self._own_unit_name()
        if not unit:
            return False
        try:
            done = subprocess.run(["systemctl", "--user", "show", "--property=MainPID",
                                   "--value", unit],
                                  capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return False
        return done.returncode == 0 and done.stdout.strip() == str(os.getpid())

    def _launchd_label_for_our_pid(self) -> str:
        """The launchd job whose RUNNING pid is ours, or "".

        The PID column is the whole point: XPC_SERVICE_NAME is inherited by every
        child process (exactly as systemd's INVOCATION_ID is), so the environment
        cannot prove that launchd started THIS process — a daemon hand-started from
        a shell inside some other job would read it too and believe a restart was
        survivable. launchd's own table can only name us if launchd is running us.
        """
        try:
            done = subprocess.run(["launchctl", "list"],
                                  capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return ""
        if done.returncode != 0:
            return ""
        mine = str(os.getpid())
        for line in done.stdout.splitlines():
            cols = line.split()          # PID <tab> Status <tab> Label
            if len(cols) >= 3 and cols[0] == mine:
                return cols[2]
        return ""

    def _supervised_by_launchd(self) -> bool:
        """Is THIS process a launchd job? Whether launchd would RESTART us is the
        separate question `_launchd_keepalive_exit_code` answers."""
        return bool(self._launchd_label_for_our_pid())

    def _launchd_keepalive_exit_code(self, label: str) -> int | None:
        """Which exit this job's plist is RESTARTED after, or None if never.

        The job's OWN plist is read rather than guessed, because the two conditions
        that cover a deliberate exit disagree about which exit that is: with
        `SuccessfulExit=false` launchd relaunches on a NON-zero exit, with
        `KeepAlive=true` or `SuccessfulExit=true` on a clean one. A dict of keys
        launchd does not define leaves it with no reason at all. An unreadable or
        unrecognised policy returns None — refusing costs a manual restart, while a
        wrong exit code silently takes the bot down.
        """
        try:
            home = Path.home()                       # launchd may not set HOME
        except (RuntimeError, OSError):
            home = Path("/nonexistent")
        for path in (home / "Library" / "LaunchAgents" / f"{label}.plist",
                     Path("/Library/LaunchDaemons") / f"{label}.plist"):
            try:
                cfg = plistlib.loads(path.read_bytes())
            except FileNotFoundError:
                continue
            except Exception as e:     # noqa: BLE001 — unreadable != "unsupervised"
                print(f"⚠️  could not read {path}: {e}", file=sys.stderr)
                return None
            keepalive = cfg.get("KeepAlive") if isinstance(cfg, dict) else None
            if keepalive is True:
                return 0                             # any exit comes back
            if not isinstance(keepalive, dict):
                continue                             # absent/False: no reason
            unknown = set(keepalive) - LAUNCHD_KEEPALIVE_CONDITIONS
            if unknown:
                print(f"⚠️  {path}: KeepAlive keys launchd does not define "
                      f"({', '.join(sorted(unknown))}) — no restart condition",
                      file=sys.stderr)
            if keepalive.get("SuccessfulExit") is True:
                return 0                             # only a clean exit returns
            if keepalive.get("SuccessfulExit") is False:
                return LAUNCHD_RELAUNCH_EXIT_CODE
            return None
        return None

    def _restart_exit_code(self) -> int | None:
        """The exit code that makes OUR supervisor start this process again.

        None means nothing would: exiting is then a kill, not a restart.
        """
        if self._supervised_by_systemd():
            return 0                                 # Restart=always → any exit
        label = self._launchd_label_for_our_pid()
        if not label:
            return None
        return self._launchd_keepalive_exit_code(label)

    def _restart_refusal(self) -> str:
        """Name the half that is missing — and never say "systemd" on a Mac.

        Titus reported this from a launchd host (2026-10-12): the daemon WAS
        supervised, so "not running under systemd" told him nothing about what to
        fix.
        """
        label = self._launchd_label_for_our_pid()
        if label:
            return (f"⚠️ launchd runs this gateway as {label}, but its plist gives "
                    "launchd no reason to start it again — so /restart would only stop "
                    "it. Set KeepAlive to <key>SuccessfulExit</key><false/> (the "
                    "daemon then exits 75) or to <true/> (any exit comes back), "
                    "reload the job, and try /restart again.")
        return ("⚠️ This gateway is not supervised by a service manager — no systemd "
                "unit and no launchd job lists this process — so /restart cannot "
                "bring it back. Stop it and start it by hand instead.")

    def _handle_restart(self, chat) -> bool:
        """Restart the gateway so a code/config change goes live.

        Exiting is the mechanism, not `systemctl restart`: the daemon runs under
        `NoNewPrivileges=true`, so it cannot ask systemd to restart it — but it does
        not have to. The EXIT CODE is derived from the supervisor
        (`_restart_exit_code`): `Restart=always` brings the unit back on any exit,
        while a launchd job with `SuccessfulExit=false` is restarted only after a
        NON-zero one.

        Refusing when nothing would bring the process back is deliberate: without a
        supervisor, exiting is a kill, and a slash command that silently takes the
        bot down is worse than no command at all.

        The reply says what will happen to the CONVERSATION, because "restart" reads
        like "fresh start" and this is not one: sessions survive (that is `/new`).
        Without that, a human reasonably concludes nothing restarted when the next
        answer still remembers everything — measured 2026-10-08, on a restart that
        had genuinely happened.
        """
        code = self._restart_exit_code()
        if code is None:
            self._reply(chat, self._restart_refusal())
            return True
        # Mark BEFORE the reply: the reply is the last thing sent by THIS process,
        # and the marker has to outlive it (it lives in a file, not in memory).
        if self.restarts is not None:
            self.restarts.mark(chat, pid=os.getpid())
        self._reply(chat, "🔄 Restarting the gateway — back in a few seconds.\n"
                          "This conversation continues (send /new for a fresh "
                          "session); I'll confirm as soon as I'm back.")
        threading.Thread(target=self._exit_for_restart, args=(code,),
                         daemon=True).start()
        return True

    def _exit_for_restart(self, code: int = 0) -> None:
        """Let the reply land, then exit with the code OUR supervisor restarts on."""
        time.sleep(self.RESTART_EXIT_DELAY_S)
        os._exit(code)

    # ── /new: start a fresh session, ARCHIVING the old one ─────
    def _handle_new(self, chat, envelope: dict, backend) -> bool:
        """Rotate this chat's session. The previous conversation is KEPT.

        Handled here rather than forwarded, because the gateway is the only
        component that owns the session id: the agent cannot rotate its own — the
        gateway pins `--session-id` per chat. Forwarded, `/new` is just four
        characters the agent answers as prose (which is what used to happen:
        `pi "/new"` replies "New task. What are we doing?" and keeps all context).

        Archive, not delete (Luke, 2026-10-03). The previous transcript stays on
        disk under its own session id, which is DETERMINISTIC (fleet-<agent>-<chat>-g<N>),
        so every archived conversation is findable after the fact. Nothing here
        removes, truncates or renames anything.
        """
        if self.sessions is None:
            self._reply(chat, "Session rotation is not configured on this gateway — "
                              "keep talking to continue this conversation.")
            return True
        # Name the OUTGOING session BEFORE rotating: the envelope still carries the
        # pre-rotation generation, so the backend reports the id we are archiving.
        previous = ""
        namer = getattr(backend, "session_id_for", None)
        if namer is not None:
            try:
                previous = namer(envelope) or ""
            except Exception as e:          # noqa: BLE001 — naming is cosmetic
                print(f"⚠️  could not name the archived session: {e}",
                      file=sys.stderr)
        generation = self.sessions.rotate(chat)
        archived = (f" Previous conversation archived as `{previous}`."
                    if previous else " Previous conversation archived.")
        self._reply(chat, f"🆕 New session (generation {generation}).{archived} "
                          "Your next message starts fresh.")
        return True

    # ── busy / interrupt (G6) ──────────────────────────────────
    # ── typing indicator (parity: "typing…" while a turn runs) ──
    TYPING_REFRESH_S = 4.0        # Telegram shows the action for ~5s

    def _typing(self, chat, envelope=None) -> None:
        """Best-effort: feature-detected, so a transport without typing still works."""
        fn = getattr(self.transport, "send_typing", None)
        if not fn or chat is None:
            return
        try:
            fn(chat, thread_id=(envelope or {}).get("thread_id"))
        except Exception as e:  # noqa: BLE001 — UX must never break a turn
            print(f"⚠️  typing indicator failed: {e}", file=sys.stderr)
        # .get() + mutate the dict we got: the typing keeper thread calls this while the
        # poll loop may be finishing the turn and popping the chat, and an `in`-check
        # followed by item assignment is a real KeyError window between the two threads.
        st = self.inflight.get(chat)
        if st is not None:
            st["typing_ts"] = time.time()

    def _refresh_typing(self) -> None:
        """Keep the indicator alive for every in-flight turn (refreshed, not once)."""
        now = time.time()
        for chat, st in list(self.inflight.items()):
            if now - st.get("typing_ts", 0) >= self.TYPING_REFRESH_S:
                self._typing(chat, st.get("envelope"))

    # ── DM pairing (parity: unknown senders can enrol, with the owner's consent) ──
    def _sender_allowed(self, sender: str) -> bool:
        """Env allowlist ∪ persisted approvals. One place decides who may talk."""
        if self.allowed_users is None:
            return True
        return sender in self.allowed_users or bool(
            self.pairing and self.pairing.is_approved(sender))

    def _is_owner(self, sender: str) -> bool:
        """Only an ENV-allowed user may approve — an approved guest is not an owner."""
        return self.allowed_users is not None and sender in self.allowed_users

    def _notify_owner(self, text: str) -> None:
        """Tell the owner via the home channel (the transport's own fallback)."""
        try:
            self.transport.send({"body": text})
        except Exception as e:  # noqa: BLE001 — a failed notice must not break the loop
            print(f"⚠️  could not notify the owner: {e}", file=sys.stderr)

    def _pair_request(self, envelope: dict, sender: str) -> None:
        """Offer a code and tell the owner. Silent when rate limited (no amplification)."""
        code = self.pairing.request(sender)
        if code is None:
            print(f"⏳ pairing rate limit hit for {sender}", file=sys.stderr)
            return
        self._reply(envelope.get("channel_user_id"),
                    "This bot is not paired with you yet, so your message was not "
                    f"delivered. Ask the owner to approve pairing code {code} "
                    "(it expires shortly).")
        self._notify_owner(
            f"🔐 Pairing request from chat {sender}. Approve with: /approve {code} "
            f"(or /deny {code}). Approving lets that chat talk to the agent.")
        print(f"🔐 pairing requested by {sender} (code issued)", file=sys.stderr)

    def _handle_pair_command(self, command: str, envelope: dict) -> bool:
        """/approve <code> · /deny <code> — owner only."""
        sender = str(envelope.get("channel_user_id"))
        parts = (envelope.get("body") or "").split()
        code = parts[1] if len(parts) > 1 else ""
        if not self._is_owner(sender):
            # An approved guest must not be able to enrol anyone else.
            self._reply(sender, "Only the bot owner can approve or deny pairing requests.")
            return True
        if command == "/deny":
            ok = self.pairing.deny(code)
            self._reply(sender, f"Pairing code {code.upper()} denied." if ok
                        else f"No pending request with code {code.upper()}.")
            return True
        chat = self.pairing.approve(code)
        if chat is None:
            self._reply(sender, f"No valid pending request with code {code.upper()} "
                                "(it may have expired or already been used).")
            return True
        self._reply(sender, f"Approved — chat {chat} can now talk to the agent.")
        try:
            self.transport.send({"channel_user_id": int(chat),
                                 "body": "You are paired. Send your message again and the "
                                         "agent will answer."})
        except Exception as e:  # noqa: BLE001 — approval stands even if the notice fails
            print(f"⚠️  could not notify the newly paired chat: {e}", file=sys.stderr)
        print(f"🔐 paired chat {chat}", file=sys.stderr)
        return True

    def _answer_callback(self, envelope: dict) -> None:
        """Clear a pressed button's spinner. Feature-detected and best-effort."""
        fn = getattr(self.transport, "answer_callback", None)
        if not fn:
            return
        try:
            fn(envelope.get("tg_query_id"))
        except Exception as e:  # noqa: BLE001 — UX must never break a turn
            print(f"⚠️  answering the callback failed: {e}", file=sys.stderr)

    def _interrupt(self, chat) -> int:
        """Forget the in-flight turn and drop what was queued behind it."""
        queued = len(self.queues.pop(chat, []) or [])
        self.inflight.pop(chat, None)
        self.suppressed.add(chat)
        return queued

    def _dispatch_or_queue(self, chat, envelope: dict, backend) -> None:
        """One in-flight turn per chat; arrivals wait their turn (two-level guard)."""
        if chat in self.inflight:
            q = self.queues.setdefault(chat, [])
            if len(q) >= self.max_queue:
                print(f"⚠️  queue full for chat {chat} — dropping oldest",
                      file=sys.stderr)
                q.pop(0)
            q.append(envelope)
            return
        self._start_turn(chat, envelope, backend)

    def _start_turn(self, chat, envelope: dict, backend) -> None:
        """Dispatch one turn. A SYNCHRONOUS backend reply frees the chat at once.

        The hermes backend is async (bus enqueue → None, reply arrives via
        poll_replies), but the seam also allows a backend that returns a reply
        directly — the original daemon sent it, and dropping it here was a
        regression caught by test_fleet_gateway_daemon.py.

        A None reply is ambiguous on its own, so the BACKEND declares which it is
        (`async_replies`). For a synchronous backend None means the turn ENDED with
        nothing to say, and the chat must be freed: leaving it in flight made every
        later message queue behind a turn that could never complete, so the agent
        went permanently silent after one empty turn (measured live with pi).
        """
        self.inflight[chat] = {"ts": time.time(), "envelope": envelope}
        self._typing(chat, envelope)
        streamer = None
        if getattr(backend, "supports_stream", False) and hasattr(self.transport, "edit_message"):
            streamer = _Streamer(self, chat, envelope)
            reply = backend.dispatch(envelope, sink=streamer.partial)
        else:
            reply = backend.dispatch(envelope)
        if reply is not None:
            self._annotate_restart(reply, chat)
            if streamer is not None and streamer.finish(reply.get("body") or ""):
                pass                      # already on screen, updated in place
            else:
                self.transport.send(reply)
            self._next_from_queue(chat)
        elif not _answers_async(backend):
            self._next_from_queue(chat)

    def _next_from_queue(self, chat) -> None:
        """The chat is free → run queued turns until one is async or the queue empties.

        Iterative rather than recursive: a synchronous backend would otherwise
        recurse once per queued message.

        A turn ENDS when a synchronous backend returns (with a reply, or with None
        meaning the agent had nothing to say). It ends LATER only for an async
        backend, whose reply arrives through drain_outbound — so only that case may
        leave the chat in flight.
        """
        self.inflight.pop(chat, None)
        while True:
            q = self.queues.get(chat) or []
            if not q:
                return
            nxt = q.pop(0)
            backend = self.backends.get(nxt.get("to_agent"))
            if backend is None:
                return
            self.inflight[chat] = {"ts": time.time(), "envelope": nxt}
            reply = backend.dispatch(nxt)
            if reply is None and _answers_async(backend):
                return                   # async backend → wait for its reply
            if reply is not None:
                self._annotate_restart(reply, chat)
                self.transport.send(reply)   # sync backend → the chat is free again
            self.inflight.pop(chat, None)

    # ── outbound drain (async replies) ─────────────────────────
    def drain_outbound(self) -> None:
        """poll_replies from every backend → transport.send."""
        for backend in self.backends.values():
            for reply in backend.poll_replies():
                chat = reply.get("channel_user_id")
                if chat in self.suppressed:
                    # /stop dropped this turn: deliver nothing, but free the chat
                    # so the next queued message can run.
                    print(f"🛑 suppressed a reply for chat {chat} (after /stop)",
                          file=sys.stderr)
                    self._next_from_queue(chat)
                    continue
                self._annotate_restart(reply, chat)
                self.transport.send(reply)
                self._next_from_queue(chat)

    # ── polls (G7: recovery) ───────────────────────────────────
    def _poll_delay(self) -> float:
        """Normal cadence when healthy; exponential backoff while polls fail.

        The target used to `return` on any poll error and immediately poll again —
        an error loop that spins a CPU and floods the log — and treated a
        transient conflict as fatal. Backoff bounds both, capped at a minute.
        """
        # --test-intervals PROBE_S: EVERY poll wait — healthy cadence, pre-threshold
        # conflict backoff and the post-threshold probe — is PROBE_S, so a subprocess
        # test's run time is bounded (≈ cycles × PROBE_S). Test-only, flag-only.
        if self.test_probe_s is not None:
            return float(self.test_probe_s)
        if (self.on_conflict == "standby"
                and self.consecutive_conflicts >= self.max_conflicts):
            return CONFLICT_PROBE_S
        bad = max(self.consecutive_failures, self.consecutive_conflicts)
        if bad <= 0:
            return DEFAULT_POLL_SECONDS
        return min(60.0, DEFAULT_POLL_SECONDS * (2 ** min(bad, 6)))

    def _note_conflict(self, err) -> None:
        """A second getUpdates consumer. Transient → stand by; persistent → exit.

        Holding the bot lock should make this impossible. If it persists, another
        process genuinely owns the bot and polling on would STEAL its updates —
        so give it a few cycles to clear, then refuse to continue.
        """
        self.consecutive_conflicts += 1
        if (self.consecutive_conflicts >= self.max_conflicts
                and self.on_conflict == "standby"):
            # `on_conflict: standby` (the kit): never exit. One line per EPISODE — it
            # starts here, at the threshold, and ends at the next successful
            # getUpdates (poll_once resets it); continued 409s log nothing more.
            if not self.conflict_episode:
                self.conflict_episode = True
                print(CONFLICT_STANDBY_LINE.format(probe=self._poll_delay()),
                      file=sys.stderr, flush=True)
            return
        if self.consecutive_conflicts >= self.max_conflicts:
            print(f"⛔ {self.consecutive_conflicts} consecutive poll conflicts — "
                  "another poller owns this bot", file=sys.stderr)
            raise SystemExit(4)
        print(f"⏸️  poll conflict {self.consecutive_conflicts}/{self.max_conflicts}: "
              f"{err} — standing by {self._poll_delay():.0f}s", file=sys.stderr)

    # ── run loops ──────────────────────────────────────────────
    def run_once(self) -> None:
        self.poll_once()
        self._refresh_typing()
        self.drain_outbound()

    def run_outbound_only(self) -> None:
        """Drain async replies only (another poller owns inbound)."""
        while True:
            self.drain_outbound()
            time.sleep(DEFAULT_POLL_SECONDS)

    def run(self) -> None:
        keeper = _TypingKeeper(self, self.TYPING_REFRESH_S)
        keeper.start()
        while True:
            self.run_once()
            time.sleep(self._poll_delay())

    def run_locked(self, user_home=None, retry_s: float = PG_OUTAGE_RETRY_S,
                   relog_s: float = PG_OUTAGE_RELOG_S) -> None:
        """run() holding the per-bot lock (no double-poll on cutover).

        `lock: file` — a per-user fcntl.flock held for the process lifetime; never
        imports bot_locks or psycopg. `lock: postgres` (default) — the fleet's
        advisory lock, taken per cycle, with an outage standby. `user_home`,
        `retry_s` and `relog_s` are in-process injection points (tests); production
        uses the passwd home, 5 s and 600 s.
        """
        # The typing keeper is REQUIRED here, not a nicety: a synchronous backend
        # blocks this loop for the whole turn, so nothing else can refresh the
        # indicator. Without it a long CLI-agent turn shows no typing prompt at all.
        if self.lock == "file":
            self._acquire_file_lock(user_home)
            keeper = _TypingKeeper(self, self.TYPING_REFRESH_S)
            keeper.start()
            try:
                while True:
                    self.run_once()
                    time.sleep(self._poll_delay())
            finally:
                keeper.stop()
        import bot_locks
        key = bot_locks.bot_key(
            getattr(self.transport, "token_ref",
                    getattr(self.transport, "token", "bot")),
            getattr(self.transport, "channel", "telegram"))
        keeper = _TypingKeeper(self, self.TYPING_REFRESH_S)
        keeper.start()
        state = {"connected_once": False, "outage_start": None, "relogs": 0}
        try:
            while True:
                result = self._pg_locked_cycle(bot_locks, key, state)
                if result == "outage":
                    now = time.monotonic()
                    if state["outage_start"] is None:
                        state["outage_start"], state["relogs"] = now, 0
                        print(PG_OUTAGE_LINE, file=sys.stderr, flush=True)
                    else:
                        # Anchored to the OUTAGE START (monotonic), not to the
                        # previous line, so cycle drift cannot shift it.
                        k = int((now - state["outage_start"]) // relog_s)
                        if k > state["relogs"]:
                            state["relogs"] = k
                            print(PG_OUTAGE_LINE, file=sys.stderr, flush=True)
                    time.sleep(retry_s)
                    continue
                state["outage_start"] = None       # re-arms the once-per-outage log
                if result == "held":
                    print("⏸️  lock held by another gateway — standby",
                          file=sys.stderr)
                self._refresh_typing()
                self.drain_outbound()
                time.sleep(self._poll_delay())
        finally:
            keeper.stop()

    def _acquire_file_lock(self, user_home=None) -> int:
        """Block (non-blocking flock retried every 5 s) until this process holds the
        bot's file lock. Logs ONCE per standby episode."""
        held = getattr(self, "_file_lock_fd", None)
        if held is not None:
            return held
        home = resolve_user_home(user_home or self.user_home)
        token = self.lock_token or getattr(self.transport, "token", "")
        if not token:
            raise SystemExit("lock: file needs the bot token to key the lock")
        announced = False
        while True:
            fd = acquire_file_lock(token, home)
            if fd is not None:
                self._file_lock_fd = fd           # held for the process lifetime
                if announced:
                    print("▶️  bot lock acquired — polling", file=sys.stderr, flush=True)
                return fd
            if not announced:
                announced = True
                print(FILE_LOCK_HELD_LINE, file=sys.stderr, flush=True)
            time.sleep(FILE_LOCK_RETRY_S)

    def _pg_locked_cycle(self, bl, key, state) -> str:
        """One postgres-locked cycle → "polled" | "held" | "outage".

        The lock's OWN operations (connect, try-lock, unlock, close) are done
        explicitly here — the BotLock steps — so an outage in them can be told apart
        from everything else. Only lock_unreachable() errors stand by; any other
        error propagates exactly as BotLock did (and unlock/close errors that BotLock
        swallowed are still swallowed). The cycle body (poll_once) is never
        classified: its errors propagate, with an unlock/close error only chained.
        """
        try:
            conn = bl._connect()
        except Exception as e:  # noqa: BLE001 — classified, else re-raised
            if lock_unreachable(e, state["connected_once"]):
                return "outage"
            raise
        state["connected_once"] = True
        try:
            acquired = bl._try_lock(conn, key)
        except Exception as e:  # noqa: BLE001
            # __exit__ would never run: close the lock connection HERE, so a long
            # outage leaks no connections.
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            if lock_unreachable(e, True):
                return "outage"
            raise
        try:
            if acquired:
                self.poll_once()
        except BaseException:
            # The body is raising: release best-effort (as BotLock's finally did) and
            # let the BODY's error propagate; a lock error here is never classified.
            if acquired:
                try:
                    bl._unlock(conn, key)
                except Exception:  # noqa: BLE001
                    pass
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        outage = False
        if acquired:
            try:
                bl._unlock(conn, key)
            except Exception as e:  # noqa: BLE001
                outage = lock_unreachable(e, True)   # else swallowed, as BotLock did
        try:
            conn.close()
        except Exception as e:  # noqa: BLE001
            outage = outage or lock_unreachable(e, True)
        if outage:
            return "outage"
        return "polled" if acquired else "held"


# ── config → wiring (env + gateway.yaml) ───────────────────────────────────

def _build_backends(cfg: dict, getenv=None, kit_secret=None) -> dict:
    """Build BackendAdapters from config through the agent registry (agents.py).

    `getenv` resolves env-style settings (default: the process env; build_gateway
    passes one that also consults a fleet `env_file`). `kit_secret`, when given, is
    the ONLY source of the HMAC secret (a kit config's secret_ref, from its env_file).
    """
    getenv = getenv or (lambda k, d="": os.environ.get(k, d))
    bus_url = cfg.get("bus_url") or getenv("FLEET_BUS_URL", "")
    bus_token = getenv("FLEET_BUS_TOKEN", "")
    bus_auth = (cfg.get("bus_auth") or getenv("FLEET_BUS_AUTH", "")
                or getenv("FLEET_BASIC_AUTH", ""))
    if kit_secret is not None:
        secret = kit_secret
    else:
        secret = cfg.get("secret") or getenv("GATEWAY_SECRET", "")
    names = cfg.get("backends", [DEFAULT_BACKEND_AGENT])
    if names and not secret:
        raise SystemExit(
            "fleet-gateway: GATEWAY_SECRET is not set. Every inbound "
            "envelope is HMAC-signed so agents can verify it came from the "
            "gateway; an empty key makes those signatures forgeable by "
            "anyone. Set GATEWAY_SECRET (e.g. `openssl rand -hex 32`) in the "
            "env, or 'secret' in gateway.yaml.")
    headers = _bus_headers(bus_token, bus_auth, bus_url)
    # The registry validates every entry and fails closed on an unknown kind, so a typo in
    # gateway.yaml is a startup error naming the entry instead of a silent no-backend drop.
    from .agents import build_backends
    return build_backends(cfg.get("backends", [DEFAULT_BACKEND_AGENT]),
                          {"bus_url": bus_url, "bus_headers": headers, "secret": secret})


def _bus_headers(bus_token: str, bus_auth: str, bus_url: str = "") -> dict:
    """Auth header for a PGMQ bus request.

    The external bus is nginx-fronted: nginx validates Basic auth and sets
    X-Forwarded-User, and IGNORES a Bearer header (401 for missing Basic).
    The raw local bus (127.0.0.1:8903) instead REQUIRES the Bearer token.
    Pick the scheme by whether the target is loopback — mirroring how every
    other fleet script reaches the bus (external peer = Basic).
    """
    import base64
    host = ""
    if bus_url:
        host = bus_url.split("://", 1)[-1].split("/", 1)[0].lower()
    loopback = (not host or host.startswith("127.")
                or host.split(":", 1)[0] in ("localhost", "127.0.0.1", "::1"))
    if not loopback and bus_auth:
        return {"Authorization": "Basic "
                + base64.b64encode(bus_auth.encode()).decode()}
    if bus_token:
        return {"Authorization": f"Bearer {bus_token}"}
    return {"Authorization": "Basic "
            + base64.b64encode(bus_auth.encode()).decode()}


def _parse_allowed_users(raw: str) -> set:
    """TELEGRAM_ALLOWED_USERS → a set of chat/user ids (comma or space)."""
    return {tok.strip() for tok in raw.replace(",", " ").split() if tok.strip()}


def tga_homes_path(daemon_dir=None) -> Path:
    """Where the kit's tga_homes.py must be, by a LAYOUT SWITCH on the directory that
    holds daemon.py (`<dd>`) — never a $HOME- or repo-root-relative guess:

      REPO layout (the last three path components of <dd> are ops/scripts/fleet_gateway
      AND <dd>/../../../.git exists) → ONLY <dd>/../../telegram-agents/tga_homes.py
      otherwise (DEPLOYED layout)    → ONLY <dd>/../tga_homes.py
    """
    dd = Path(daemon_dir) if daemon_dir else Path(os.path.dirname(os.path.abspath(__file__)))
    if dd.parts[-3:] == ("ops", "scripts", "fleet_gateway") and (dd / ".." / ".." / ".." / ".git").exists():
        cand = dd / ".." / ".." / "telegram-agents" / "tga_homes.py"
    else:
        cand = dd / ".." / "tga_homes.py"
    return Path(os.path.normpath(str(cand)))


def load_tga_homes(daemon_dir=None, who: str = "kit config"):
    """Import tga_homes.py BY FILE PATH under a private module name. LAZY: called only
    for a config that needs it (kit, or a config with env_file), never at import."""
    path = tga_homes_path(daemon_dir)
    cached = sys.modules.get(_TGA_HOMES_MODULE)
    if cached is not None and getattr(cached, "__file__", None) == str(path):
        return cached
    if not path.is_file():
        raise SystemExit(f"{who}: cannot load tga_homes.py ({path})")
    import importlib.util
    spec = importlib.util.spec_from_file_location(_TGA_HOMES_MODULE, str(path))
    if spec is None or spec.loader is None:
        raise SystemExit(f"{who}: cannot load tga_homes.py ({path})")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_TGA_HOMES_MODULE] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:  # noqa: BLE001 — a half-written helper is "cannot load"
        sys.modules.pop(_TGA_HOMES_MODULE, None)
        raise SystemExit(f"{who}: cannot load tga_homes.py ({path})")
    return mod


def bot_secret_ref(data: dict) -> str:
    """A kit config's gateway-secret key: `bots[0].secret_ref` (beside token_ref)."""
    return str(((data.get("bots") or [{}])[0] or {}).get("secret_ref") or "")


def _read_fleet_env_file(env_file: str) -> dict:
    """A FLEET config's env_file → a separate mapping (never os.environ), parsed with
    the kit's own tga_homes parser — one implementation of the KEY=VALUE rule. Loaded
    lazily, only when a fleet config actually sets env_file."""
    mod = load_tga_homes(who="env_file")
    try:
        text = Path(env_file).read_text()
    except OSError as e:
        raise SystemExit(f"gateway config: env_file {env_file} cannot be read: "
                         f"{e.strerror or e}")
    return dict(mod.parse_env(text))


def _config_choice(data: dict, field: str, allowed: tuple, default: str) -> str:
    value = data.get(field, default)
    if value not in allowed:
        raise SystemExit(f"gateway config: {field} must be one of "
                         f"{', '.join(allowed)} (got {value!r})")
    return value


def _kit_env(data: dict, user_home: str) -> dict:
    """Validate a `kit: true` config and return its env_file mapping.

    The kit contract (plan P0.4), checked in this order: one bot, one backend and it is
    `kind: command`; lock file; on_conflict standby; state_dir; state_namespace shape;
    env_file present and named `env`; the kit-home lookup (tga_homes.py); token_ref /
    secret_ref names; the env_file's keys; both refs present IN the env_file.

    secret_ref lives on the bot, beside token_ref: `bots[0].secret_ref`.
    """
    bots = data.get("bots") or []
    if len(bots) != 1:
        raise SystemExit("kit config: bots must hold exactly one bot (one bot and one "
                         f"backend per kit config; got {len(bots)})")
    backends = data.get("backends") or []
    if not isinstance(backends, list) or len(backends) != 1:
        n = len(backends) if isinstance(backends, list) else "?"
        raise SystemExit("kit config: backends must hold exactly one backend (one bot "
                         f"and one backend per kit config; got {n})")
    b = backends[0]
    kind = str(b.get("kind", "hermes")).strip().lower() if isinstance(b, dict) else "hermes"
    if kind != "command":
        raise SystemExit(f"kit config: backends[0].kind must be command (got {kind!r}); "
                         "a kind: hermes bus backend is not allowed in a kit")
    if data.get("lock") != "file":
        raise SystemExit(f"kit config: lock must be file (got {data.get('lock')!r})")
    if data.get("on_conflict") != "standby":
        raise SystemExit("kit config: on_conflict must be standby "
                         f"(got {data.get('on_conflict')!r})")
    if not isinstance(data.get("state_dir"), str) or not data.get("state_dir").strip():
        raise SystemExit("kit config: state_dir is required")
    ns = data.get("state_namespace")
    if not isinstance(ns, str) or not _KIT_NAMESPACE.match(ns):
        raise SystemExit(f"kit config: state_namespace must match {_KIT_NAMESPACE.pattern} "
                         f"(got {ns!r})")
    env_file = data.get("env_file")
    if not isinstance(env_file, str) or not env_file.strip():
        raise SystemExit("kit config: env_file is required")
    if os.path.basename(env_file) != "env":
        raise SystemExit(f"kit config: env_file {env_file} must be named env")
    mod = load_tga_homes()
    try:
        env_map = dict(mod.lookup_kit_env_file(env_file, user_home))
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 — KitConfigError / HomeLookupError carry the literal
        raise SystemExit(str(e))
    prefix = "TGA_" + ns.upper().replace("-", "_")
    want_token, want_secret = f"{prefix}_BOT_TOKEN", f"{prefix}_GATEWAY_SECRET"
    token_ref = (bots[0] or {}).get("token_ref") if isinstance(bots[0], dict) else None
    secret_ref = (bots[0] or {}).get("secret_ref") if isinstance(bots[0], dict) else None
    if token_ref != want_token:
        raise SystemExit(f"kit config: token_ref must be {want_token} (got {token_ref!r})")
    if secret_ref != want_secret:
        raise SystemExit(f"kit config: secret_ref must be {want_secret} (got {secret_ref!r})")
    for key in env_map:
        if not _KIT_ENV_KEY.match(key):
            raise SystemExit(f"kit config: env_file {env_file} holds a key not allowed in "
                             f"a kit env: {key} (allowed: {_KIT_ENV_KEY.pattern})")
    for field, key in (("token_ref", want_token), ("secret_ref", want_secret)):
        if not env_map.get(key, ""):
            raise SystemExit(f"kit config: {field} {key} is not set in env_file {env_file} "
                             "(a kit reads it ONLY from its env_file, never the process env)")
    return env_map


def build_gateway(config_path: Path, user_home=None, test_probe_s=None) -> Gateway:
    """gateway.yaml + env → a wired Gateway (transport + backends + routing).

    Uses the SAME Telegram env vars Hermes uses — no invented names:
      TELEGRAM_BOT_TOKEN      the bot (via bots[].token_ref)
      TELEGRAM_ALLOWED_USERS  sender allowlist (required, fail-closed)
      TELEGRAM_HOME_CHANNEL   default delivery target (required)

    Slice 1a fields: `lock` (file|postgres, absent=postgres), `on_conflict`
    (exit|standby, absent=exit), `env_file`, `kit: true`, `state_dir` (absent =
    $FLEET_DEPLOY_HOME/state). env_file values go into a SEPARATE mapping and are
    NEVER written into os.environ (child CLIs inherit os.environ). Precedence:
      fleet config — the process env wins; env_file only fills keys it lacks.
      kit config   — env_file wins, and the bot token / gateway secret come ONLY
                     from it (bots[0].token_ref, bots[0].secret_ref). The kit's
                     allowlist and home channel are the env_file keys
                     TGA_<NS>_ALLOWED_USERS and TGA_<NS>_HOME_CHANNEL (the only names
                     the kit env-key rule admits), read ONLY from the env_file.
    `user_home` (in-process / --test-user-home) replaces the passwd home everywhere.
    """
    data = json.loads(config_path.read_text())
    if not isinstance(data, dict):
        raise SystemExit("gateway.yaml: the config must be a mapping")
    lock = _config_choice(data, "lock", LOCK_BACKENDS, "postgres")
    on_conflict = _config_choice(data, "on_conflict", ON_CONFLICT_MODES, "exit")
    kit = data.get("kit", False)
    if not isinstance(kit, bool):
        raise SystemExit(f"gateway config: kit must be true or false (got {kit!r})")
    if "state_dir" in data and (not isinstance(data["state_dir"], str)
                                or not data["state_dir"].strip()):
        raise SystemExit("gateway config: state_dir must be a non-empty path")
    if "env_file" in data and (not isinstance(data["env_file"], str)
                               or not data["env_file"].strip()):
        raise SystemExit("gateway config: env_file must be a non-empty path")

    env_map: dict = {}
    if kit:
        env_map = _kit_env(data, resolve_user_home(user_home))
        ns_prefix = "TGA_" + data["state_namespace"].upper().replace("-", "_")

        def getenv(key, default=""):
            # Kit: the env_file is the single source of truth and WINS.
            if key in env_map:
                return env_map[key]
            return os.environ.get(key, default)
    else:
        if data.get("env_file"):
            env_map = _read_fleet_env_file(data["env_file"])

        def getenv(key, default=""):
            # Fleet: the process env WINS; env_file only fills keys it lacks.
            if key in os.environ:
                return os.environ[key]
            return env_map.get(key, default)

    bots = [BotConfig.from_dict(b) for b in data.get("bots", [])]
    if not bots:
        raise SystemExit("gateway.yaml: no bots configured")
    bot = bots[0]
    if kit:
        token = env_map.get(bot.token_ref, "")        # ONLY from the env_file
    else:
        token = getenv(bot.token_ref, "")
    if not token:
        raise SystemExit(f"gateway.yaml: {bot.token_ref} not set in env")

    if kit:
        allowed_raw = env_map.get(f"{ns_prefix}_ALLOWED_USERS", "")
        home = env_map.get(f"{ns_prefix}_HOME_CHANNEL", "").strip()
    else:
        allowed_raw = getenv("TELEGRAM_ALLOWED_USERS", "")
        home = getenv("TELEGRAM_HOME_CHANNEL", "").strip()
    allowed = _parse_allowed_users(allowed_raw)
    if not allowed and kit:
        raise SystemExit(
            f"kit config: {ns_prefix}_ALLOWED_USERS is unset or empty in env_file "
            f"{data['env_file']} — without an allowlist any Telegram user who finds "
            "the bot could talk to the agent.")
    if not allowed:
        raise SystemExit(
            "fleet-gateway: TELEGRAM_ALLOWED_USERS is unset or empty — "
            "without an allowlist any Telegram user who finds the bot could "
            "talk to the agent. Set it to the allowed chat/user ids "
            "(comma-separated); this is the same var Hermes uses.")
    if not home and kit:
        raise SystemExit(
            f"kit config: {ns_prefix}_HOME_CHANNEL is unset in env_file "
            f"{data['env_file']} — it is the default delivery target.")
    if not home:
        raise SystemExit(
            "fleet-gateway: TELEGRAM_HOME_CHANNEL is unset — it is the "
            "default delivery target for agent-initiated messages (the same "
            "var Hermes uses).")

    # The poll offset is persisted NEXT TO the deploy and keyed by token_ref, so two
    # gateways on one host never share a resume point (and a deploy never clobbers it).
    # `state_dir` (slice 1a) relocates ALL of this gateway's state, pairing included;
    # absent, it is $FLEET_DEPLOY_HOME/state exactly as before.
    if data.get("state_dir"):
        _state_dir = Path(data["state_dir"])
        _deploy_home = _state_dir
    else:
        _deploy_home = Path(os.environ.get(
            "FLEET_DEPLOY_HOME", str(Path.home() / ".steadfaste-fleet")))
        _state_dir = _deploy_home / "state"
    _paths = state_paths(_state_dir, _deploy_home,
                         str(data.get("state_namespace") or "").strip())
    transport = TelegramAdapter(
        token=token, initial_offset=bot.initial_offset, home_channel=home,
        state_path=_state_dir / f"gateway-offset-{bot.token_ref}.json")
    if kit:
        backends = _build_backends(data, getenv=getenv,
                                   kit_secret=env_map[bot_secret_ref(data)])
    else:
        backends = _build_backends(data, getenv=getenv)
    routing = data.get("routing", {})
    # Per-chat session generations for `/new`. Persisted NEXT TO the deploy so a
    # rotation survives a restart (the unit comes back after any crash) — an
    # in-memory counter would silently resume the archived conversation.
    from . import sessions as _sessions
    sessions = _sessions.SessionBook(_paths["sessions"])
    # Per-chat model overrides for `/model`, persisted for the same reason: the unit
    # is Restart=always, and a switch that evaporates on restart is one a human will
    # (correctly) stop trusting.
    from . import models as _models
    models = _models.ModelBook(_paths["models"])
    # The picker's list. Curated on purpose: `pi --list-models` prints hundreds of
    # entries, and a menu of hundreds is worse than a text command. Either form works:
    #     "models": ["openrouter/a/b", "openrouter/c/d"]
    #     "models": {"list": [...], "page_size": 6}
    # Omitting it keeps `/model` in its text-only form.
    _menu_cfg = data.get("models") or []
    if isinstance(_menu_cfg, dict):
        menu_list = [str(m).strip() for m in (_menu_cfg.get("list") or []) if str(m).strip()]
        menu_page_size = int(_menu_cfg.get("page_size", 6) or 6)
    else:
        menu_list = [str(m).strip() for m in (_menu_cfg if isinstance(_menu_cfg, list) else [])
                     if str(m).strip()]
        menu_page_size = 6
    # Unseen /restart markers, for the confirmation the chat gets once the gateway
    # is back. Persisted for the same reason: the process that marks it exits.
    from . import restarts as _restarts
    restarts = _restarts.RestartBook(_paths["restarts"])
    # Pairing is opt-in and its approvals persist NEXT TO the deploy, not in the repo.
    pairing = None
    from . import pairing as _pairing
    if _pairing.enabled():
        store_path = _paths["pairing"]
        pairing = _pairing.PairingStore(store_path)
        print(f"🔐 DM pairing enabled ({len(pairing.approved)} approved chat(s))",
              file=sys.stderr)
    gw = Gateway(transport=transport, backends=backends,
                 default_agent=routing.get("default", DEFAULT_BACKEND_AGENT),
                 routing_overrides=routing.get("overrides", {}),
                 allowed_users=allowed, pairing=pairing, sessions=sessions,
                 models=models, restarts=restarts,
                 model_menu=menu_list, model_page_size=menu_page_size)
    gw.menu = build_menu(data.get("menu"))
    gw.lock = lock
    gw.on_conflict = on_conflict
    gw.lock_token = token
    gw.user_home = user_home
    gw.test_probe_s = test_probe_s
    gw.state_dir = _state_dir
    return gw


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="fleet-gateway daemon")
    ap.add_argument("--config", default="gateway.yaml")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--outbound-only", action="store_true")
    ap.add_argument("--check-config", metavar="PATH",
                    help="build and validate the gateway from PATH, then exit 0 — no "
                         "Telegram call, no lock, no CLI run")
    # Test-only flags (flags, never env, so nothing inherits them). Each prints a
    # TEST MODE line; fleet-update.sh, plists and kit units never pass them.
    ap.add_argument("--test-user-home", metavar="DIR", help=argparse.SUPPRESS)
    ap.add_argument("--test-intervals", metavar="PROBE_S", help=argparse.SUPPRESS)
    ap.add_argument("--test-api-base", metavar="URL", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.test_user_home is not None:
        print(f"TEST MODE: --test-user-home {args.test_user_home}", file=sys.stderr)
    if args.test_intervals is not None:
        print(f"TEST MODE: --test-intervals {args.test_intervals}", file=sys.stderr)
        try:
            args.test_intervals = float(args.test_intervals)
        except ValueError:
            args.test_intervals = 0.0
        if not args.test_intervals > 0:
            raise SystemExit("--test-intervals must be a number of seconds > 0")
    if args.test_api_base is not None:
        print(f"TEST MODE: --test-api-base {args.test_api_base}", file=sys.stderr)
        # The transport resolves TELEGRAM_API_BASE from os.environ at call time; the
        # validated loopback base is placed there (not a secret) before anything is
        # built, so this process — and only it — talks to the local stub.
        os.environ["TELEGRAM_API_BASE"] = validate_test_api_base(args.test_api_base)
    if args.check_config:
        build_gateway(Path(args.check_config), user_home=args.test_user_home,
                      test_probe_s=args.test_intervals)
        print(f"config OK: {args.check_config}")
        return 0
    gw = build_gateway(Path(args.config), user_home=args.test_user_home,
                       test_probe_s=args.test_intervals)
    if args.once:
        gw.run_once()
    elif args.outbound_only:
        gw.run_outbound_only()
    else:
        # Before polling, and only in the serving path: a /restart leaves a marker in
        # a chat that the process which wrote it cannot tell, because it was exiting.
        # This is where the chat finally hears "back, and your session continues".
        if gw.lock == "file":
            # Hold the bot BEFORE talking to Telegram at all: a standby second process
            # must not announce restarts or republish the menu for a bot it doesn't own.
            gw._acquire_file_lock(args.test_user_home)
        gw.announce_restarts()
        publish = getattr(gw.transport, "set_commands", None)
        if publish is not None and publish(gw.menu):
            print(f"📋 / menu published ({len(gw.menu)} commands)", file=sys.stderr)
        gw.run_locked()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
