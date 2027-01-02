"""Adversarial reviewer on Claude (Opus) through the claude CLI's SUBSCRIPTION login.

Operator directive (2026-12-03): the fleet's adversarial reviewers are Claude Opus,
and they must NOT run through OpenRouter or any billed API key. This is the ONE
implementation every reviewer surface calls when ADVERSARIAL_REVIEW_BACKEND=claude:
the close gate's heavy and light tiers (mcp-servers/loop-gov-mcp.py _call_reviewer)
and the plan review (ops/scripts/orch-bus/adversarial-review.py _call_model).

How "not billed" is guaranteed rather than hoped for:
  * The child gets NO ANTHROPIC_* variable (no API key, no auth token, no proxy base
    URL, no inherited model name), no OpenRouter key, and none of the switches or
    credentials that select another BILLED provider (CLAUDE_CODE_USE_BEDROCK/VERTEX/
    FOUNDRY, AWS_*, GOOGLE_*, CLOUD_ML_*, VERTEX_*). `--setting-sources ""` loads NO
    user/project/local settings file — measured with a discriminating pair in
    docs/evidence/opus-reviewer-2026-12-03/setting-sources-probe.txt (a project apiKeyHelper
    + defaultMode surface in the init event under `--setting-sources project`, and neither
    does under `""`). What remains is the CLI's
    own stored subscription login (or CLAUDE_CODE_OAUTH_TOKEN, the subscription's
    headless token, which is kept). MANAGED (enterprise) settings load regardless of
    --setting-sources, so before each run the managed-settings files are read and the
    review is refused if one sets an apiKeyHelper or an env var from the dropped set
    (check_managed_settings). LIMITATION: only the two file locations in
    MANAGED_SETTINGS_PATHS are inspected; a managed-policy source delivered another way
    (e.g. OS-level MDM / managed preferences) is not, and apiKeySource would not reveal
    a provider switch made there. A host under such management must not set
    ADVERSARIAL_REVIEW_BACKEND=claude without checking it by hand.
  * The CLI states which credential it used in its stream-json init event
    (`apiKeySource`). Only 'none' — the subscription login — is accepted; any other
    value raises ReviewerBillingRefused and the answer is discarded. EVERY init event
    must say 'none'; one that lacks the field, or a run that printed no init event at
    all, cannot prove its credential and is refused too. apiKeySource names the API-key
    source only, which is why the provider switches above are stripped rather than
    trusted to show up there.

Isolation: no user/project settings or hooks (`--setting-sources ""`), no MCP servers
(`--strict-mcp-config`), and NO tools by default: the review templates judge only the
material they are given ("you have no file access"), and the working tree may differ
from the range under review. CLAUDE_REVIEWER_TOOLS may opt in to read-only tools
(Read, Grep, Glob only — anything else is refused, because a reviewer that can write
can fix its own objections). The child starts in a fresh empty temp dir unless a
caller passes cwd. Plan mode is NOT used: it injects instructions (write a plan file,
end with ExitPlanMode) that conflict with a JSON-only verdict (review ADV-11181-1).

Every failure raises ReviewerError. Callers must let it refuse the review; there is
deliberately no fallback to another provider here or in the callers.

Config (process env first, then the fleet env files — fleet_lib.envfile.env_value):
  ADVERSARIAL_REVIEW_BACKEND=claude   turn it on for this host
  CLAUDE_REVIEWER_MODEL               default "opus" (the CLI alias for the latest Opus)
  CLAUDE_REVIEWER_CLI                 default "claude" on PATH
  CLAUDE_REVIEWER_TOOLS               default "" (none); subset of Read,Grep,Glob
Test: tests/test_claude_reviewer.py
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable, Optional

try:
    from fleet_lib.envfile import env_value as _env_value
except ImportError:  # fleet_lib not importable (e.g. copied out alone): process env only
    def _env_value(name: str, env: Optional[dict] = None, paths=None) -> str:  # type: ignore
        return ((env if env is not None else os.environ).get(name) or "").strip()

DEFAULT_MODEL = "opus"
DEFAULT_TIMEOUT = 900
READ_ONLY_TOOLS = frozenset({"Read", "Grep", "Glob"})
SUBSCRIPTION_SOURCE = "none"
_DROP_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "AWS_", "GOOGLE_", "CLOUD_ML_", "VERTEX_")
_DROP_NAMES = {"CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "OPENROUTER_API_KEY"}
# Claude Code's managed-settings locations (macOS, Linux). These are loaded whatever
# --setting-sources says, so they are inspected rather than trusted.
MANAGED_SETTINGS_PATHS = (
    Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
    Path("/etc/claude-code/managed-settings.json"),
)


class ReviewerError(RuntimeError):
    """The Claude reviewer could not produce a usable, provably-unbilled answer."""


class ReviewerBillingRefused(ReviewerError):
    """The CLI ran on a credential other than the subscription login."""


def _setting(name: str, env: Optional[dict], default: str) -> str:
    if env is not None:
        return (env.get(name) or "").strip() or default
    return (_env_value(name) or "").strip() or default


def is_claude_backend(env: Optional[dict] = None) -> bool:
    from fleet_lib.envfile import review_backend
    return review_backend(env) == "claude"


def reviewer_model(env: Optional[dict] = None) -> str:
    return _setting("CLAUDE_REVIEWER_MODEL", env, DEFAULT_MODEL)


def reviewer_label(env: Optional[dict] = None) -> str:
    """What a review row records as its reviewer."""
    return f"claude:{reviewer_model(env)}"


def reviewer_tools(env: Optional[dict] = None) -> str:
    raw = _setting("CLAUDE_REVIEWER_TOOLS", env, "")
    tools = [t.strip() for t in raw.split(",") if t.strip()]
    bad = [t for t in tools if t not in READ_ONLY_TOOLS]
    if bad:
        raise ReviewerError(f"CLAUDE_REVIEWER_TOOLS may name only {sorted(READ_ONLY_TOOLS)}; "
                            f"refusing {bad} — a reviewer must not be able to write")
    return ",".join(tools)


def build_command(env: Optional[dict] = None) -> list[str]:
    return [
        _setting("CLAUDE_REVIEWER_CLI", env, "claude"),
        "-p",
        "--model", reviewer_model(env),
        "--setting-sources", "",
        "--strict-mcp-config",
        "--tools", reviewer_tools(env),
        "--output-format", "stream-json",
        "--verbose",
    ]


def child_env(parent: Optional[dict] = None) -> dict:
    src = dict(os.environ if parent is None else parent)
    return {k: v for k, v in src.items() if not _is_dropped(k)}


def _is_dropped(name: str) -> bool:
    return name.startswith(_DROP_PREFIXES) or name in _DROP_NAMES


def check_managed_settings(paths: Optional[Iterable[Path]] = None) -> None:
    """Refuse when a managed-settings file could route the CLI to a billed provider."""
    for path in (MANAGED_SETTINGS_PATHS if paths is None else paths):
        path = Path(path)
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise ReviewerError(f"cannot read managed settings {path} ({exc}) — cannot "
                                "prove the reviewer is unbilled; refusing") from exc
        if not isinstance(data, dict):
            raise ReviewerError(f"managed settings {path} is not a JSON object — cannot prove "
                                "the reviewer is unbilled; refusing")
        if data.get("apiKeyHelper"):
            raise ReviewerBillingRefused(f"managed settings {path} set apiKeyHelper — a "
                                         "review there could bill an API key; refusing")
        env = data.get("env", {})
        if not isinstance(env, dict):
            raise ReviewerError(f"managed settings {path} has a non-object `env` — cannot "
                                "prove the reviewer is unbilled; refusing")
        hits = sorted(k for k in env if _is_dropped(str(k)))
        if hits:
            raise ReviewerBillingRefused(
                f"managed settings {path} set {hits} — these can route the CLI to a billed "
                "provider behind the env scrub; refusing")


def parse_stream(stdout: str, allowed_tools: frozenset = frozenset()) -> tuple[str, dict]:
    """(answer text, usage) from the CLI's stream-json, or raise ReviewerError.

    Two facts are taken from the CLI's OWN init events, never from the argv we passed:
    the credential (apiKeySource must be 'none') and the tool set (must be a subset of
    `allowed_tools` — empty unless CLAUDE_REVIEWER_TOOLS opted in).
    """
    sources: list = []
    tool_sets: list = []
    result = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue  # valid JSON that is not an event object carries no claim
        if event.get("type") == "system" and event.get("subtype") == "init":
            sources.append(event.get("apiKeySource"))
            tool_sets.append(event.get("tools"))
        elif event.get("type") == "result":
            result = event
    if not sources:
        raise ReviewerError("claude reviewer printed no init event — cannot prove which "
                            "credential it used; refusing the answer")
    bad = [s for s in sources if s != SUBSCRIPTION_SOURCE]
    if bad:
        raise ReviewerBillingRefused(
            f"claude reviewer init reported apiKeySource={bad[0]!r} (missing counts as "
            f"unproven), not the subscription login "
            f"({SUBSCRIPTION_SOURCE!r}) — refusing so no review is billed to an API key. "
            "Run `claude` and /login with the subscription account on this host.")
    for tools in tool_sets:
        if not isinstance(tools, list) or not set(map(str, tools)) <= set(allowed_tools):
            raise ReviewerError(
                f"claude reviewer init reported tools={tools!r}, not a subset of the requested "
                f"{sorted(allowed_tools)} — refusing a reviewer with powers it was not given")
    if result is None:
        raise ReviewerError("claude reviewer produced no result event")
    if result.get("is_error"):
        raise ReviewerError(f"claude reviewer reported an error: {str(result.get('result'))[:300]}")
    text = result.get("result")
    if not isinstance(text, str) or not text.strip():
        raise ReviewerError("claude reviewer returned an empty answer — silence is not CLEAN")
    u = result.get("usage") or {}
    prompt = sum(int(u.get(k) or 0) for k in
                 ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return text, {"prompt_tokens": prompt, "completion_tokens": int(u.get("output_tokens") or 0)}


def call_claude_reviewer(prompt: str, timeout: Optional[int] = None,
                         cwd: Optional[str] = None) -> tuple[str, dict]:
    """Run one review. Prompt on stdin; returns (text, usage); raises ReviewerError."""
    check_managed_settings()
    cmd = build_command()
    allowed = frozenset(t for t in reviewer_tools().split(",") if t)
    wait = timeout or DEFAULT_TIMEOUT
    if cwd:
        return _run(cmd, prompt, wait, cwd, allowed)
    with tempfile.TemporaryDirectory(prefix="claude-reviewer-") as neutral:
        return _run(cmd, prompt, wait, neutral, allowed)


def _run(cmd: list[str], prompt: str, wait: int, cwd: str,
         allowed: frozenset) -> tuple[str, dict]:
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                              timeout=wait, env=child_env(), cwd=cwd)
    except FileNotFoundError as exc:
        raise ReviewerError(f"claude CLI not found ({cmd[0]}): install Claude Code and "
                            "log in with the subscription account") from exc
    except subprocess.TimeoutExpired as exc:
        raise ReviewerError(f"claude reviewer exceeded {wait}s") from exc
    except OSError as exc:
        raise ReviewerError(f"claude reviewer could not start: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:400]
        raise ReviewerError(f"claude reviewer exited {proc.returncode}: {detail}")
    return parse_stream(proc.stdout, allowed_tools=allowed)
