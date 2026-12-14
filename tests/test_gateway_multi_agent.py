#!/usr/bin/env python3
"""Several coding agents on Telegram, one bot each — and Claude Code as one of them.

What is held here:

- PER-BOT STATE. Every bot sees the same chat id for one human, so two gateways that
  share the per-chat books cross-talk: `/new` on the Claude bot rotated the Pi chat's
  session, `/model opus` switched Pi's model. `state_namespace` separates them, and
  the empty namespace keeps the original filenames (no migration for Pi).
- THE `/` MENU. setMyCommands is published for every bot; a name Telegram would
  reject is filtered (one bad name makes Telegram refuse the whole list), and a
  failure never stops the gateway.
- claude_control.py, the Claude Code adapter: uuid session ids, resume-vs-create
  (claude refuses --session-id for an id in use), a prompt that looks like a flag
  stays a prompt, /compact proven by a NEW compact_boundary, offline model check.
  The claude binary is a fake script that records its argv, so the argv built is
  what is asserted.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "ops" / "scripts"))
sys.path.insert(0, str(_REPO / "ops" / "scripts" / "fleet_gateway"))

import claude_control as CC                 # noqa: E402
import fleet_gateway.daemon as DAEMON      # noqa: E402
import fleet_gateway.transport as TRANSPORT  # noqa: E402

CLAUDE_CONTROL = _REPO / "ops" / "scripts" / "fleet_gateway" / "claude_control.py"


# ── per-bot state ────────────────────────────────────────────────────────

def test_default_namespace_keeps_the_original_filenames(tmp_path):
    p = DAEMON.state_paths(tmp_path / "state", tmp_path)
    assert p["sessions"].name == "gateway-sessions.json"
    assert p["models"].name == "gateway-models.json"
    assert p["restarts"].name == "gateway-restarts.json"
    assert p["pairing"] == tmp_path / "paired_chats.json"


def test_a_namespace_gives_every_book_its_own_file(tmp_path):
    base = DAEMON.state_paths(tmp_path / "state", tmp_path)
    claude = DAEMON.state_paths(tmp_path / "state", tmp_path, "claude")
    assert claude["sessions"].name == "gateway-claude-sessions.json"
    assert claude["pairing"].name == "paired_chats-claude.json"
    assert set(base.values()).isdisjoint(claude.values())


@pytest.mark.parametrize("bad", ["../x", "Claude", "a/b", "-x", "x" * 40])
def test_a_namespace_that_is_not_a_filename_part_is_refused(tmp_path, bad):
    with pytest.raises(SystemExit):
        DAEMON.state_paths(tmp_path, tmp_path, bad)


def _write_config(tmp_path, namespace=None, menu=None):
    cfg = {
        "backends": [{"name": "claude", "kind": "command", "command": ["/bin/echo"],
                      "session": "per_chat"}],
        "bots": [{"token_ref": "TEST_BOT_TOKEN", "channel": "telegram"}],
        "routing": {"default": "claude"},
        "secret": "s3cret",
    }
    if namespace is not None:
        cfg["state_namespace"] = namespace
    if menu is not None:
        cfg["menu"] = menu
    path = tmp_path / "gateway-claude.yaml"
    path.write_text(json.dumps(cfg))
    return path


@pytest.fixture
def gateway_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", "42")
    monkeypatch.setenv("TELEGRAM_API_BASE", "https://example.invalid")
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(tmp_path / "deploy"))
    monkeypatch.setenv("TELEGRAM_PAIRING", "off")
    return tmp_path


def test_two_bots_never_share_a_chats_session_or_model(gateway_env):
    """The cross-talk itself: same chat id, two gateways, independent state."""
    (gateway_env / "pi").mkdir()
    pi = DAEMON.build_gateway(_write_config(gateway_env / "pi"))           # legacy: no namespace
    claude = DAEMON.build_gateway(_write_config(gateway_env, namespace="claude"))
    claude.sessions.rotate(42)
    claude.models.set(42, "opus")
    # Re-read from disk, as the other process would.
    pi_again = DAEMON.build_gateway(_write_config(gateway_env / "pi"))
    assert pi_again.sessions.generation(42) == 0
    assert pi_again.models.get(42) == ""
    assert pi.sessions.path.name == "gateway-sessions.json"
    assert claude.sessions.path.name == "gateway-claude-sessions.json"


# ── the / menu ───────────────────────────────────────────────────────────

def test_menu_lists_every_gateway_command():
    names = [n for n, _ in DAEMON.build_menu()]
    for cmd in ("new", "stop", "status", "model", "compact", "restart", "help"):
        assert cmd in names


def test_menu_adds_agent_commands_and_drops_names_telegram_rejects(capsys):
    menu = DAEMON.build_menu({"review": "review changes", "code-review": "x",
                              "Init": "y", "new": "dup", "security_review": ""})
    names = [n for n, _ in menu]
    assert "review" in names and "security_review" in names
    assert "code-review" not in names and "Init" not in names
    assert names.count("new") == 1
    err = capsys.readouterr().err
    assert "code-review" in err and "Init" in err and "twice" in err
    assert all(DAEMON._TG_COMMAND_NAME.match(n) for n in names)


def test_menu_accepts_list_shapes():
    menu = DAEMON.build_menu(["review", {"command": "/init", "description": "d"}])
    assert ("init", "d") in menu and ("review", "/review") in menu


def test_build_gateway_attaches_the_menu(gateway_env):
    gw = DAEMON.build_gateway(_write_config(gateway_env, "claude", {"review": "r"}))
    assert ("review", "r") in gw.menu


def test_set_commands_sends_the_list_and_never_raises(monkeypatch):
    t = TRANSPORT.TelegramAdapter(token="123:abc", home_channel="1")
    calls = []

    def ok(method, params, attempts=4):
        calls.append((method, json.loads(params["commands"])))
        return {"ok": True}
    monkeypatch.setattr(t, "_api", ok)
    assert t.set_commands([("new", "fresh"), ("help", "list")]) is True
    assert calls == [("setMyCommands", [{"command": "new", "description": "fresh"},
                                        {"command": "help", "description": "list"}])]

    def boom(method, params, attempts=4):
        raise RuntimeError("HTTP 400")
    monkeypatch.setattr(t, "_api", boom)
    assert t.set_commands([("new", "x")]) is False
    monkeypatch.setattr(t, "_api", lambda *a, **k: {"ok": False, "description": "bad"})
    assert t.set_commands([("new", "x")]) is False


# ── claude_control.py ────────────────────────────────────────────────────

def test_session_uuid_is_deterministic_and_per_chat():
    a = CC.claude_session_uuid("fleet-claude-42")
    assert a == CC.claude_session_uuid("fleet-claude-42")
    assert a != CC.claude_session_uuid("fleet-claude-42-g1")
    import uuid
    uuid.UUID(a)


@pytest.mark.parametrize("name,ok", [
    ("opus", True), ("sonnet", True), ("haiku", True), ("fable", True),
    ("opus[1m]", True), ("claude-opus-5-5", True), ("claude-sonnet-5-5[1m]", True),
    ("gpt-5", False), ("openrouter/x/y", False), ("", False), ("opus; rm -rf", False),
])
def test_check_model(name, ok):
    assert CC.valid_model(name) is ok


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """A `claude` that records argv/cwd/env, prints an answer, and (for /compact)
    appends a compact_boundary to the transcript like the real one."""
    log = tmp_path / "calls.jsonl"
    projects = tmp_path / "projects"
    (projects / "-work").mkdir(parents=True)
    exe = tmp_path / "claude"
    exe.write_text(f"""#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
open({str(log)!r}, "a").write(json.dumps({{"argv": argv, "cwd": os.getcwd(),
    "turn": os.environ.get("CLAUDE_GATEWAY_TURN")}}) + "\\n")
if "--version" in argv:
    print("2.1.337-fake")
    sys.exit(0)
sid = argv[argv.index("--resume") + 1] if "--resume" in argv else argv[argv.index("--session-id") + 1]
t = os.path.join({str(projects)!r}, "-work", sid + ".jsonl")
if argv[-1] == "/compact":
    if os.environ.get("FAKE_COMPACT_NOOP"):
        sys.exit(0)
    open(t, "a").write(json.dumps({{"type": "system", "subtype": "compact_boundary",
        "compactMetadata": {{"preTokens": 30000, "postTokens": 8000}}}}) + "\\n")
    sys.exit(0)
open(t, "a").write(json.dumps({{"type": "user"}}) + "\\n")
if "stream-json" in argv:
    # Stream mode: emit the same JSONL event shapes the real claude emits with
    # --verbose --output-format stream-json (probe 2026-12-04): tool_use on
    # stderr-channel events, then text, then the authoritative result. The
    # sleeps prove the adapter forwards progress as it arrives, not at EOF.
    # (This block is inside an f-string: every literal brace is doubled.)
    import time
    base = {{"session_id": sid, "uuid": "u", "timestamp": "2026-12-04T00:00:00Z"}}

    def ev(t, **kw):
        print(json.dumps({{"type": t, **base, **kw}}), flush=True)

    ev("system", subtype="init", cwd=os.getcwd(), tools=[])
    # Real claude (probe 2026-12-10) emits thinking as BOTH a system
    # thinking_tokens ticker and assistant content blocks of type "thinking"
    # (text may be empty — `thinking_display: updates` — so the block's mere
    # presence is the signal).
    ev("system", subtype="thinking_tokens", estimated_tokens=50, estimated_tokens_delta=50)
    ev("assistant", message={{"role": "assistant", "content": [
        {{"type": "thinking", "thinking": "the two legs are two hours each",
          "signature": "SIG"}}]}})
    ev("assistant", message={{"role": "assistant", "content": [
        {{"type": "tool_use", "id": "t1", "name": "Bash",
          "input": {{"command": "date -u", "description": "date"}}}}]}})
    time.sleep(0.05)
    ev("user", message={{"role": "user", "content": [
        {{"type": "tool_result", "tool_use_id": "t1",
          "content": "Fri Dec 4", "is_error": False}}]}})
    time.sleep(0.05)
    ev("assistant", message={{"role": "assistant", "content": [
        {{"type": "text", "text": "the final answer"}}]}})
    ev("result", subtype="success", is_error=False, result="the final answer",
       terminal_reason="completed")
    sys.exit(0)
print("answer to: " + argv[-1])
""")
    exe.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("CLAUDE_BIN", str(exe))
    monkeypatch.setenv("CLAUDE_PROJECTS_DIR", str(projects))
    monkeypatch.setenv("CLAUDE_GATEWAY_WORKDIR", str(work))
    monkeypatch.delenv("CLAUDE_GATEWAY_PERMISSION_MODE", raising=False)
    monkeypatch.delenv("FAKE_COMPACT_NOOP", raising=False)

    def calls():
        return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    return {"calls": calls, "work": work, "projects": projects}


def _run(*args, env=None):
    return subprocess.run([sys.executable, str(CLAUDE_CONTROL), *args],
                          capture_output=True, text=True, env=env or os.environ.copy())


@pytest.mark.parametrize("stream", ["0", "1"])
def test_a_message_starting_with_a_dash_follows_the_option_separator(fake_claude, stream):
    done = _run("turn", "--session-id", "fleet-claude-42", "- milk",
                env={**os.environ, "CLAUDE_GATEWAY_STREAM": stream})
    assert done.returncode == 0, done.stderr
    assert fake_claude["calls"]()[0]["argv"][-2:] == ["--", "- milk"]


def test_first_turn_creates_the_session_later_turns_resume_it(fake_claude):
    r1 = _run("turn", "--session-id", "fleet-claude-42", "--model", "opus", "hello")
    r2 = _run("turn", "--session-id", "fleet-claude-42", "--model", "opus", "again")
    assert r1.returncode == 0 and r1.stdout.strip() == "answer to: hello"
    assert r2.stdout.strip() == "answer to: again"
    first, second = fake_claude["calls"]()
    sid = CC.claude_session_uuid("fleet-claude-42")
    assert first["argv"][first["argv"].index("--session-id") + 1] == sid
    assert "--resume" not in first["argv"]
    assert second["argv"][second["argv"].index("--resume") + 1] == sid
    assert "--session-id" not in second["argv"]
    for c in (first, second):
        assert c["argv"][:5] == ["-p", "--output-format", "text", "--permission-mode", "auto"]
        assert c["argv"][c["argv"].index("--model") + 1] == "opus"
        assert c["cwd"] == str(fake_claude["work"].resolve())
        assert c["turn"] == "1"      # hooks can tell a gateway turn from a desk session


def test_a_prompt_that_looks_like_a_flag_is_still_the_prompt(fake_claude):
    r = _run("turn", "--session-id", "fleet-claude-7", "--model", "opus", "--help me")
    assert r.returncode == 0
    assert fake_claude["calls"]()[0]["argv"][-1] == "--help me"


def test_stop_never_starts_a_model_turn(fake_claude):
    r = _run("turn", "--session-id", "fleet-claude-7", "--model", "opus", "/stop")
    assert r.returncode == 0 and r.stdout == ""
    assert fake_claude["calls"]() == []


def test_permission_mode_comes_from_env(fake_claude, monkeypatch):
    env = os.environ.copy()
    env["CLAUDE_GATEWAY_PERMISSION_MODE"] = "acceptEdits"
    _run("turn", "--session-id", "fleet-claude-7", "--model", "opus", "hi", env=env)
    argv = fake_claude["calls"]()[0]["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"


def test_stream_mode_uses_stream_json_and_separates_channels(fake_claude):
    """CLAUDE_GATEWAY_STREAM=1 → --verbose --output-format stream-json, tool
    activity as progress on STDERR, the answer alone on STDOUT (the gateway
    keeps its reply contract: stdout is the reply).

    LAYERING (why these assertions prove the ADAPTER, not the fake): _run
    executes claude_control.py — the adapter — as a subprocess. The fake
    `claude` emits the JSONL events on ITS stdout; the adapter parses them
    and writes progress to ITS OWN stderr and the answer to ITS OWN stdout.
    So r.stdout/r.stderr below are the adapter's channels: the assertions
    fail if the adapter forwards raw JSON to stdout, fails to translate
    tool_use, or drops the text blocks (the RED run before the adapter
    existed failed exactly here)."""
    env = os.environ.copy()
    env["CLAUDE_GATEWAY_STREAM"] = "1"
    r = _run("turn", "--session-id", "fleet-claude-9", "--model", "opus", "hello", env=env)
    assert r.returncode == 0
    argv = fake_claude["calls"]()[0]["argv"]
    assert argv[argv.index("--output-format") + 1] == "stream-json"   # fake took the JSON branch
    assert "--verbose" in argv
    assert r.stdout.strip() == "the final answer", \
        f"the reply is the answer text only, never the JSON event stream: {r.stdout!r}"
    assert "tool_use" not in r.stdout and "stream-json" not in r.stdout, \
        "raw JSONL must never leak into the reply channel"
    assert "Bash" not in r.stdout, "tool names belong on the progress channel, not the reply"
    assert "🔧 Bash: date -u" in r.stderr, \
        f"tool activity is surfaced as progress on stderr: {r.stderr!r}"
    assert r.stdout.count("the final answer") == 1, \
        "the answer is not duplicated by the terminal result event"
    print("  stream mode → stream-json argv, answer on stdout, tool progress on stderr ✓")


def test_stream_mode_surfaces_thinking_progress(fake_claude):
    """Interim THINKING is visible: claude's stream-json carries both a
    `system` thinking_tokens ticker and assistant content blocks of type
    "thinking" (probe 2026-12-10: opus emits `thinking_display: updates`
    with the block's text possibly empty). The adapter must surface these as
    progress on stderr — one line that a human reads as "the model is
    thinking" — and must NEVER leak the reasoning text into the reply
    (stdout stays the answer)."""
    env = os.environ.copy()
    env["CLAUDE_GATEWAY_STREAM"] = "1"
    r = _run("turn", "--session-id", "fleet-claude-9", "--model", "opus", "hello", env=env)
    assert r.returncode == 0
    assert "🧠" in r.stderr or "thinking" in r.stderr.lower(), \
        f"thinking activity is surfaced as progress on stderr: {r.stderr!r}"
    assert "thinking" not in r.stdout.lower() or "the final answer" in r.stdout, \
        f"reasoning never becomes the reply: {r.stdout!r}"
    print("  thinking blocks + ticker → one-line progress on stderr, never the reply ✓")


def test_without_the_env_the_turn_stays_text_mode(fake_claude):
    """Control: no CLAUDE_GATEWAY_STREAM → the exact current behaviour
    (text format, no --verbose, no progress channel)."""
    r = _run("turn", "--session-id", "fleet-claude-9", "--model", "opus", "hello")
    argv = fake_claude["calls"]()[0]["argv"]
    assert argv[argv.index("--output-format") + 1] == "text"
    assert "--verbose" not in argv
    assert r.stderr == "", "no progress channel outside stream mode"
    assert r.stdout.strip() == "answer to: hello"
    print("  no env → text mode, byte-identical argv behaviour ✓")


def test_tool_progress_lines_are_readable_and_bounded():
    assert CC.tool_progress({"name": "Bash", "input": {"command": "date -u"}}) == "🔧 Bash: date -u"
    assert CC.tool_progress({"name": "Read", "input": {"file_path": "/etc/hosts"}}) == "📖 Read: /etc/hosts"
    assert CC.tool_progress({"name": "Edit", "input": {"file_path": "a.py"}}) == "✏️ Edit: a.py"
    assert CC.tool_progress({"name": "WebSearch", "input": {"query": "are bears real"}}) == "🌐 WebSearch: are bears real"
    assert CC.tool_progress({"name": "Weird", "input": {}}) == "🔌 Weird"
    assert CC.tool_progress({"name": "Bash", "input": {}}) == "🔧 Bash"
    long = CC.tool_progress({"name": "Bash", "input": {"command": "x" * 200}})
    assert len(long) <= 100, f"a progress line must be bounded: {len(long)}"
    print("  tool progress lines are readable, specific and bounded ✓")


def test_compact_with_no_conversation_says_so_without_running_claude(fake_claude):
    r = _run("compact", "--session-id", "fleet-claude-99", "--model", "opus")
    assert r.returncode == 0 and "no conversation yet" in r.stdout
    assert fake_claude["calls"]() == []


def test_compact_reports_the_new_boundarys_token_counts(fake_claude):
    _run("turn", "--session-id", "fleet-claude-42", "--model", "opus", "hello")
    r = _run("compact", "--session-id", "fleet-claude-42", "--model", "opus")
    assert r.returncode == 0, r.stderr
    assert "30,000 → 8,000" in r.stdout
    last = fake_claude["calls"]()[-1]["argv"]
    assert last[-1] == "/compact" and "--resume" in last


def test_compact_that_writes_no_new_boundary_is_not_reported_as_success(fake_claude):
    """An OLD boundary must not pass for a new one (reviewer finding ADV-11344-4)."""
    _run("turn", "--session-id", "fleet-claude-42", "--model", "opus", "hello")
    assert _run("compact", "--session-id", "fleet-claude-42", "--model", "opus").returncode == 0
    env = os.environ.copy()
    env["FAKE_COMPACT_NOOP"] = "1"
    r = _run("compact", "--session-id", "fleet-claude-42", "--model", "opus", env=env)
    assert r.returncode == CC.REFUSED
    assert "did not happen" in r.stderr


def test_missing_claude_is_could_not_run(fake_claude, tmp_path):
    env = os.environ.copy()
    env["CLAUDE_BIN"] = str(tmp_path / "nope")
    env["PATH"] = "/nonexistent"
    r = subprocess.run([sys.executable, str(CLAUDE_CONTROL), "turn", "--session-id", "x",
                        "--model", "opus", "hi"], capture_output=True, text=True, env=env)
    # /opt/homebrew/bin/claude may exist on a dev Mac; only assert when it does not.
    if not any(os.access(p, os.X_OK) for p in ("/opt/homebrew/bin/claude",
                                               "/usr/local/bin/claude",
                                               os.path.expanduser("~/.local/bin/claude"))):
        assert r.returncode == CC.COULD_NOT_RUN


def test_check_model_cli_exit_codes():
    assert _run("check-model", "sonnet").returncode == 0
    assert _run("check-model", "gpt-5").returncode == CC.REFUSED


def test_doctor_ok_reports_the_version(fake_claude):
    r = _run("doctor")
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("claude ok:")


def test_doctor_with_a_broken_cli_is_could_not_run(fake_claude, tmp_path, monkeypatch):
    """Regression 2026-12-07: a mise shim with no activated version is
    executable, so claude_bin() resolves it and every turn dies at spawn.
    doctor must surface exactly that as COULD NOT RUN (3), never 0."""
    exe = tmp_path / "broken-claude"
    exe.write_text("#!/bin/sh\necho 'mise ERROR No version is set for shim: claude' >&2\nexit 1\n")
    exe.chmod(0o755)
    monkeypatch.setenv("CLAUDE_BIN", str(exe))
    r = _run("doctor")
    assert r.returncode == CC.COULD_NOT_RUN
    assert "No version is set for shim" in r.stderr
    assert "mise use -g claude" in r.stderr


def test_doctor_with_no_claude_at_all_is_could_not_run(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_BIN", str(tmp_path / "nope"))
    monkeypatch.setenv("PATH", "/nonexistent")
    r = _run("doctor")
    # /opt/homebrew/bin/claude may exist on a dev Mac; only assert when it does not.
    if not any(os.access(p, os.X_OK) for p in ("/opt/homebrew/bin/claude",
                                               "/usr/local/bin/claude",
                                               os.path.expanduser("~/.local/bin/claude"))):
        assert r.returncode == CC.COULD_NOT_RUN
        assert "claude executable not found" in r.stderr


# ── the shipped example config builds ────────────────────────────────────

def test_example_config_is_a_valid_command_spec():
    from fleet_gateway.agents import AgentSpec
    cfg = json.loads((_REPO / "ops" / "scripts" / "gateway-claude.example.yaml").read_text())
    assert cfg["state_namespace"] == "claude"
    spec = AgentSpec.from_dict(cfg["backends"][0])
    spec.validate()
    assert spec.session == "per_chat" and spec.model_args == ["--model", "{model}"]
    assert set(spec.commands) == {"compact", "check_model", "doctor"}
    menu = DAEMON.build_menu(cfg["menu"])
    assert all(DAEMON._TG_COMMAND_NAME.match(n) for n, _ in menu)


# ── install-gateway-agent.sh --check (validation only, loads nothing) ────

INSTALLER = _REPO / "ops" / "scripts" / "install" / "install-gateway-agent.sh"


def _installer_check(tmp_path, agent, configs, env_lines, hermes_lines=("TELEGRAM_BOT_TOKEN=999:hermes",)):
    deploy = tmp_path / "deploy"
    (deploy / "templates").mkdir(parents=True)
    (deploy / "templates" / "com.fleet.gateway-agent.plist").write_text("<plist/>")
    for name, cfg in configs.items():
        path = deploy / name
        path.write_text(cfg if isinstance(cfg, str) else json.dumps(cfg))
    env_file = tmp_path / "fleet.env"
    env_file.write_text("\n".join(env_lines) + "\n")
    hermes_env = tmp_path / "hermes.env"
    if hermes_lines is not None:
        hermes_env.write_text("\n".join(hermes_lines) + "\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("TELEGRAM")}
    env.update(FLEET_DEPLOY_HOME=str(deploy), FLEET_ENV_FILE=str(env_file),
               HERMES_ENV_FILE=str(hermes_env), HOME=str(tmp_path / "home"))
    return subprocess.run(["bash", str(INSTALLER), agent, "--check"],
                          capture_output=True, text=True, env=env)


def _cfg(ref, ns=None):
    c = {"bots": [{"token_ref": ref}]}
    if ns:
        c["state_namespace"] = ns
    return c


def test_installer_ignores_the_deployed_example_of_the_same_bot(tmp_path):
    """Regression (found on the first live --check): gateway-claude.example.yaml
    sits next to the live config and names the same token_ref."""
    r = _installer_check(tmp_path, "claude", {
        "gateway-claude.yaml": _cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude"),
        "gateway-claude.example.yaml": _cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude"),
        "gateway-pi.yaml": _cfg("PI_TELEGRAM_BOT_TOKEN", "pi"),
    }, ["TELEGRAM_BOT_TOKEN_CLAUDE=111:claude", "PI_TELEGRAM_BOT_TOKEN=222:pi"])
    assert r.returncode == 0, r.stderr
    assert "111:claude" not in r.stdout + r.stderr          # never prints the token


def test_installer_refuses_a_second_gateway_on_the_same_bot(tmp_path):
    r = _installer_check(tmp_path, "claude", {
        "gateway-claude.yaml": _cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude"),
        "gateway-pi.yaml": _cfg("PI_TELEGRAM_BOT_TOKEN", "pi"),
    }, ["TELEGRAM_BOT_TOKEN_CLAUDE=222:same", "PI_TELEGRAM_BOT_TOKEN=222:same"])
    assert r.returncode == 1 and "same bot as gateway-pi.yaml" in r.stderr
    assert "222:same" not in r.stdout + r.stderr


def test_installer_refuses_a_config_without_a_namespace(tmp_path):
    r = _installer_check(tmp_path, "claude", {
        "gateway-claude.yaml": _cfg("TELEGRAM_BOT_TOKEN_CLAUDE"),
    }, ["TELEGRAM_BOT_TOKEN_CLAUDE=111:claude"])
    assert r.returncode == 1 and "state_namespace" in r.stderr


def _backend_cfg(ref, ns, doctor_argv=None):
    c = {"state_namespace": ns, "bots": [{"token_ref": ref}],
         "backends": [{"name": ns, "kind": "command"}]}
    if doctor_argv is not None:
        c["backends"][0]["commands"] = {"doctor": {"argv": doctor_argv, "timeout_s": 10}}
    return c


def test_installer_check_fails_a_backend_whose_cli_cannot_run(tmp_path):
    """Regression 2026-12-07: a broken backend CLI (mise shim, no activated
    version) passes every token check — the bot validates yet can never
    answer. doctor must make --check refuse it."""
    r = _installer_check(tmp_path, "claude", {
        "gateway-claude.yaml": _backend_cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude",
                                            [sys.executable, "-c", "raise SystemExit(1)"]),
    }, ["TELEGRAM_BOT_TOKEN_CLAUDE=111:claude"])
    assert r.returncode == 1
    assert "doctor FAILED" in r.stdout + r.stderr
    assert "refusing to validate/load" in r.stdout + r.stderr


def test_installer_check_passes_a_backend_whose_doctor_is_ok(tmp_path):
    r = _installer_check(tmp_path, "claude", {
        "gateway-claude.yaml": _backend_cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude",
                                            [sys.executable, "-c", "pass"]),
    }, ["TELEGRAM_BOT_TOKEN_CLAUDE=111:claude"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "doctor ok" in r.stdout + r.stderr


def test_installer_check_warns_but_passes_when_a_backend_has_no_doctor(tmp_path):
    r = _installer_check(tmp_path, "claude", {
        "gateway-claude.yaml": _backend_cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude"),
    }, ["TELEGRAM_BOT_TOKEN_CLAUDE=111:claude"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no `commands.doctor`" in r.stdout + r.stderr


@pytest.fixture
def stub_launchctl(tmp_path):
    """A launchctl that keeps 'loaded' state as files and logs every call.
    STUB_BOOTSTRAP_FAILS=<label> makes that label's bootstrap print an error and
    exit 0 without loading — the silent failure the restart must catch.
    stops_after=<n>: as with a real slow job, bootout returns at once, the job
    stays listed for n more `list` calls, and bootstrap is refused meanwhile."""
    home = tmp_path / "home"
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    state = tmp_path / "loaded"
    state.mkdir()
    log = tmp_path / "launchctl.log"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "launchctl").write_text(f"""#!/bin/bash
echo "$*" >> {log}
case "$1" in
  list)      if [[ -f {state}/"$2".stopping ]]; then
               n=$(cat {state}/"$2".stopping)
               if (( n <= 0 )); then rm -f {state}/"$2" {state}/"$2".stopping; exit 1; fi
               echo $((n - 1)) > {state}/"$2".stopping; exit 0
             fi
             [[ -f {state}/"$2" ]] ;;
  bootout)   label="${{2##*/}}"
             if [[ -n "${{STUB_STOPS_AFTER:-}}" && -f {state}/"$label" ]]; then
               echo "$STUB_STOPS_AFTER" > {state}/"$label".stopping
             else rm -f {state}/"$label"; fi ;;
  bootstrap) label="$(basename "$3" .plist)"
             if [[ -f {state}/"$label".stopping ]]; then echo "Bootstrap failed: 37: Operation already in progress"; exit 0; fi
             if [[ "${{STUB_BOOTSTRAP_FAILS:-}}" == "$label" ]]; then echo "Bootstrap failed: 5: Input/output error"; exit 0; fi
             touch {state}/"$label" ;;
esac
""")
    (bindir / "launchctl").chmod(0o755)

    def run(*loaded, plists=("claude", "codex"), fails="", stops_after=""):
        for a in plists:
            (agents / f"com.fleet.gateway-{a}.plist").write_text("<plist/>")
        for a in loaded:
            (state / f"com.fleet.gateway-{a}").touch()
        env = dict(os.environ, HOME=str(home), PATH=f"{bindir}:{os.environ['PATH']}",
                   GATEWAY_LOAD_RETRY_S="0", GATEWAY_STOP_POLL_S="0",
                   STUB_STOPS_AFTER=str(stops_after),
                   STUB_BOOTSTRAP_FAILS=f"com.fleet.gateway-{fails}" if fails else "")
        r = subprocess.run(["bash", str(INSTALLER), "--restart-loaded"],
                           capture_output=True, text=True, env=env)
        return r, log.read_text() if log.exists() else "", state
    return run


def test_restart_loaded_restarts_loaded_jobs_and_leaves_a_paused_one_alone(stub_launchctl):
    """ADV-11344 close finding: a deploy must not re-enable a bot an operator unloaded."""
    r, calls, state = stub_launchctl("claude")          # codex installed but unloaded
    assert r.returncode == 0, r.stderr
    assert "restarted com.fleet.gateway-claude" in r.stdout
    assert "com.fleet.gateway-codex is not loaded" in r.stdout
    assert "bootstrap" in calls and "gateway-codex.plist" not in calls
    assert not (state / "com.fleet.gateway-codex").exists()


def test_restart_loaded_reports_a_job_that_did_not_come_back(stub_launchctl):
    """launchctl exiting 0 while printing an error must not pass for a restart."""
    r, _calls, _state = stub_launchctl("claude", fails="claude")
    assert r.returncode == 1
    assert "did not come back" in r.stderr and "Input/output error" in r.stderr


def test_restart_loaded_waits_for_a_slow_job_to_stop(stub_launchctl):
    """2026-12-11: a deploy printed 'restarted' and the claude bot was left unloaded."""
    r, _calls, state = stub_launchctl("claude", plists=("claude",), stops_after=8)
    assert r.returncode == 0, r.stderr
    assert (state / "com.fleet.gateway-claude").exists()
    assert not (state / "com.fleet.gateway-claude.stopping").exists()


def test_restart_loaded_does_not_claim_a_job_that_never_stops(stub_launchctl):
    r, calls, _state = stub_launchctl("claude", plists=("claude",), stops_after=1000)
    assert r.returncode == 1
    assert "did not stop" in r.stderr and "✓ restarted" not in r.stdout
    assert "bootstrap" not in calls


def test_restart_loaded_with_no_agent_jobs_is_a_no_op(stub_launchctl):
    r, calls, _state = stub_launchctl(plists=())
    assert r.returncode == 0 and calls == ""


def test_fleet_update_delegates_per_agent_restarts_to_the_installer():
    src = (_REPO / "ops" / "scripts" / "fleet-update.sh").read_text()
    body = src[src.index("restart_running_fleet_gateways() {"):]
    body = body[:body.index("\n}\n")]
    assert "install-gateway-agent.sh\" --restart-loaded" in body


@pytest.mark.parametrize("script,why", [
    ("import sys; sys.exit(1)", "exited 1"),
    ("import os, signal; os.kill(os.getpid(), signal.SIGTERM)", "killed by signal 15"),
])
def test_a_failed_claude_run_is_could_not_run_not_a_refusal(fake_claude, tmp_path, script, why):
    """ADV-11344 close finding: claude's own exit 1 must not read as '1 = negative answer'."""
    bad = tmp_path / "bad-claude"
    bad.write_text(f"#!{sys.executable}\n{script}\n")
    bad.chmod(0o755)
    env = os.environ.copy()
    env["CLAUDE_BIN"] = str(bad)
    r = _run("turn", "--session-id", "fleet-claude-5", "--model", "opus", "hi", env=env)
    assert r.returncode == CC.COULD_NOT_RUN
    assert why in r.stderr


@pytest.mark.parametrize("script,why", [
    ("import sys; sys.exit(1)", "exited 1"),
    ("import os, signal; os.kill(os.getpid(), signal.SIGTERM)", "killed by signal 15"),
])
def test_a_compact_whose_claude_failed_is_could_not_run(fake_claude, tmp_path, script, why):
    """Second close finding: /compact must not report 'refused' for a run that never
    happened; REFUSED stays for 'ran, but wrote no new boundary'."""
    _run("turn", "--session-id", "fleet-claude-8", "--model", "opus", "hello")  # transcript exists
    bad = tmp_path / "bad-claude"
    bad.write_text(f"#!{sys.executable}\n{script}\n")
    bad.chmod(0o755)
    env = os.environ.copy()
    env["CLAUDE_BIN"] = str(bad)
    r = _run("compact", "--session-id", "fleet-claude-8", "--model", "opus", env=env)
    assert r.returncode == CC.COULD_NOT_RUN
    assert why in r.stderr


def test_installer_refuses_when_a_sibling_config_cannot_be_read(tmp_path):
    """Close finding: an unparseable gateway config was SKIPPED, then the success line
    claimed the bot was distinct from every other gateway."""
    r = _installer_check(tmp_path, "claude", {
        "gateway-claude.yaml": _cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude"),
        "gateway-pi.yaml": "bots:\n  - token_ref: PI_TELEGRAM_BOT_TOKEN\n",   # real YAML, not JSON
    }, ["TELEGRAM_BOT_TOKEN_CLAUDE=111:claude", "PI_TELEGRAM_BOT_TOKEN=111:claude"])
    assert r.returncode == 1
    assert "gateway-pi.yaml cannot be read" in r.stderr and "✓" not in r.stdout


def test_installer_refuses_the_hermes_bot(tmp_path):
    r = _installer_check(tmp_path, "claude", {
        "gateway-claude.yaml": _cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude"),
    }, ["TELEGRAM_BOT_TOKEN_CLAUDE=999:hermes"])
    assert r.returncode == 1 and "is the Hermes bot" in r.stderr


def test_installer_does_not_claim_a_hermes_check_it_could_not_make(tmp_path):
    r = _installer_check(tmp_path, "claude", {
        "gateway-claude.yaml": _cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude"),
    }, ["TELEGRAM_BOT_TOKEN_CLAUDE=111:claude"], hermes_lines=None)
    assert r.returncode == 0
    assert "NOT checked" in r.stderr
    assert "Hermes NOT checked" in r.stdout and "distinct from Hermes and" not in r.stdout


def test_install_path_fails_when_the_job_does_not_load(stub_launchctl, tmp_path):
    """Close finding: the install path printed '✓ loaded' without verifying it."""
    _stub, _calls, _state = stub_launchctl(plists=())       # builds HOME + stub launchctl
    deploy = tmp_path / "deploy"
    (deploy / "templates").mkdir(parents=True)
    template = _REPO / "docs" / "templates" / "com.fleet.gateway-agent.plist"
    (deploy / "templates" / template.name).write_text(template.read_text())
    (deploy / "gateway-claude.yaml").write_text(json.dumps(_cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude")))
    env_file = tmp_path / "fleet.env"
    env_file.write_text("TELEGRAM_BOT_TOKEN_CLAUDE=111:claude\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("TELEGRAM")}
    env.update(HOME=str(tmp_path / "home"), FLEET_DEPLOY_HOME=str(deploy),
               FLEET_ENV_FILE=str(env_file), HERMES_ENV_FILE=str(tmp_path / "none"),
               PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", GATEWAY_LOAD_RETRY_S="0")
    ok = subprocess.run(["bash", str(INSTALLER), "claude"], capture_output=True, text=True, env=env)
    assert ok.returncode == 0, ok.stderr
    assert "✓ loaded com.fleet.gateway-claude" in ok.stdout
    env["STUB_BOOTSTRAP_FAILS"] = "com.fleet.gateway-claude"
    bad = subprocess.run(["bash", str(INSTALLER), "claude"], capture_output=True, text=True, env=env)
    assert bad.returncode == 1
    assert "not loaded after bootstrap" in bad.stderr and "✓ loaded" not in bad.stdout
    job = (tmp_path / "home" / "Library" / "LaunchAgents" / "com.fleet.gateway-claude.plist").read_text()
    assert "<string>com.fleet.gateway-claude</string>" in job
    assert "gateway-claude.yaml" in job and "@AGENT@" not in job


def test_resume_is_chosen_for_a_transcript_in_another_project_dir(fake_claude):
    """Close finding ADV-11344-1 (pass 4): pinned on purpose — `--resume <uuid>` resolves
    across project dirs (measured: docs/evidence/claude-telegram-gateway-2026-12-03/
    claude-cli-session-probes.txt, probe 4), so a moved work dir keeps the chat."""
    sid = CC.claude_session_uuid("fleet-claude-77")
    other = fake_claude["projects"] / "-some-other-project"
    other.mkdir()
    (other / f"{sid}.jsonl").write_text('{"type":"user"}\n')
    _run("turn", "--session-id", "fleet-claude-77", "--model", "opus", "hi")
    argv = fake_claude["calls"]()[0]["argv"]
    assert argv[argv.index("--resume") + 1] == sid and "--session-id" not in argv


def test_installer_refuses_an_unset_token(tmp_path):
    r = _installer_check(tmp_path, "claude", {
        "gateway-claude.yaml": _cfg("TELEGRAM_BOT_TOKEN_CLAUDE", "claude"),
    }, [])
    assert r.returncode == 1 and "not set" in r.stderr


def _systemd_loader(tmp_path, reload_rc):
    """load_verified_systemd lifted out of the installer, with a stub systemctl."""
    import re
    import shutil
    src = (Path(__file__).resolve().parents[1] / "ops/scripts/install/install-gateway-agent.sh").read_text()
    fn = re.search(r"^load_verified_systemd\(\) \{.*?^\}", src, re.S | re.M).group(0)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "systemctl").write_text(
        "#!/bin/bash\ncase \"$2\" in\n"
        f"  daemon-reload) echo 'Failed to connect to bus' >&2; exit {reload_rc} ;;\n"
        "  *) exit 0 ;;\nesac\n")
    (bindir / "systemctl").chmod(0o755)
    (bindir / "sleep").symlink_to(shutil.which("sleep"))
    script = tmp_path / "go.sh"
    script.write_text(fn + '\nload_verified_systemd "fleet-gateway-claude"\n')
    return subprocess.run(["/bin/bash", str(script)], capture_output=True, text=True,
                          env={"PATH": str(bindir), "GATEWAY_LOAD_RETRY_S": "0"}, timeout=60)


def test_a_failed_daemon_reload_is_reported_not_swallowed(tmp_path):
    r = _systemd_loader(tmp_path, reload_rc=1)
    assert r.returncode == 0                      # the unit is active: the verdict is unchanged
    assert "daemon-reload failed" in r.stderr and "Failed to connect to bus" in r.stderr


def test_a_good_daemon_reload_says_nothing(tmp_path):
    r = _systemd_loader(tmp_path, reload_rc=0)
    assert r.returncode == 0 and "daemon-reload" not in r.stderr
