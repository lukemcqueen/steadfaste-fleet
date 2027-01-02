"""Run the prompt-only Fleet reviewer in an isolated Codex app-server thread.

The CLI must acknowledge tool isolation and report no instructions or environments
before it receives review material. Use the existing ChatGPT login in place.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from collections.abc import Callable

from fleet_lib.claude_reviewer import ReviewerError
from fleet_lib.codex_rpc import CodexRPCDeadline, CodexRPCTransient, run_isolated_review
from fleet_lib.envfile import env_value, review_backend

DEFAULT_TIMEOUT = 900
SOL_MODEL = "gpt-6.2-sol"
ASTRA_MODEL = "gpt-6.3-astra"
_LOG = logging.getLogger(__name__)
_SOL_INSTRUCTIONS = (
    "Fleet Codex routing protocol: return the requested verdict if you can support it, "
    "including any supported blocking finding. If you cannot reach a reliable verdict, "
    "or this review requires substantive source or semantic judgment beyond routine checks, "
    'return only {"verdict":"ABSTAIN","findings":[]} instead. Never abstain in place of '
    "a supported blocking finding. Mechanical checks alone do not establish semantic "
    "equivalence. This option applies to the entire request, including a bulk batch."
)

_CHILD_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "CODEX_HOME",
})


def _setting(name: str, env: dict | None, default: str = "") -> str:
    value = env_value(name) if env is None else env.get(name)
    return (value or "").strip() or default


def is_codex_backend(env: dict | None = None) -> bool:
    return review_backend(env) == "codex"


def _route(depth: str, env: dict | None) -> tuple[str, str]:
    override = _setting("CODEX_REVIEWER_MODEL", env)
    if override:
        if not re.fullmatch(r"gpt-[A-Za-z0-9][A-Za-z0-9._-]*", override):
            raise CodexReviewError("CODEX_REVIEWER_MODEL must specify a GPT model ID")
        return override, "explicit-override"
    if depth == "routine":
        return SOL_MODEL, "routine-review"
    if depth == "deep":
        return ASTRA_MODEL, "deep-review"
    raise ValueError(f"Unknown Codex review depth: {depth!r}")


def _label(model: str) -> str:
    return f"codex:requested:{model}"


def reviewer_model(env: dict | None = None, *, depth: str = "routine") -> str:
    return _route(depth, env)[0]


def codex_reviewer_label(env: dict | None = None, *, depth: str = "routine") -> str:
    """Label the initial requested route. Use the reply's label for verdicts."""
    return _label(reviewer_model(env, depth=depth))


class CodexReviewError(ReviewerError):
    """A Codex routing or transport failure without a review verdict."""


class CodexReviewTimeout(CodexReviewError):
    """The review's wall-clock budget expired before it could answer."""


class CodexReviewTransient(CodexReviewError):
    """The isolated turn ended without a usable reply and can be retried."""


class CodexReviewText(str):
    """Verdict text carrying the confirmed requested model through existing parsers."""

    def __new__(cls, text: str, reviewer_model: str):
        reply = super().__new__(cls, text)
        reply.reviewer_model = reviewer_model
        return reply


def load_review_json(text: str):
    """Decode a review reply without allowing an object key to erase earlier data."""
    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("review reply contains a duplicate JSON key")
            obj[key] = value
        return obj

    return json.loads(text, object_pairs_hook=unique_object)


def _abstained(text: str) -> bool:
    try:
        return load_review_json(text) == {"verdict": "ABSTAIN", "findings": []}
    except (ValueError, RecursionError):
        return False


def call_codex_reviewer(prompt: str, timeout: float | None = None, *,
                        env: dict | None = None, depth: str = "routine",
                        allow_escalation: bool = True,
                        on_call: Callable[[str, dict | None, str], None] | None = None,
                        ) -> tuple[CodexReviewText, dict]:
    """Allow one explicit Sol abstention to escalate inside the same deadline."""
    wait = DEFAULT_TIMEOUT if timeout is None else timeout
    if not math.isfinite(wait) or wait <= 0:
        raise CodexReviewError("Codex reviewer timeout must be positive and finite")
    deadline = time.monotonic() + wait
    model, reason = _route(depth, env)
    source = os.environ if env is None else env
    child_env = {key: source[key] for key in _CHILD_ENV if key in source}
    cli = _setting("CODEX_REVIEWER_CLI", env, "codex")
    command = [cli, "app-server", "--forced-login-method", "chatgpt", "--listen", "stdio://"]

    def attempt(model: str, reason: str, material: str) -> tuple[str, dict, bool]:
        _LOG.info("Codex review route model=%s reason=%s", model, reason)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CodexReviewTimeout(f"Codex reviewer {model}: no time left ({reason})")
        label = _label(model)
        try:
            text, usage = run_isolated_review(command, material, model=model, timeout=remaining,
                                              env=child_env)
        except ReviewerError as exc:
            if on_call is not None:
                on_call(label, None, reason + ":failed")
            failure = CodexReviewError
            if isinstance(exc, CodexRPCDeadline):
                failure = CodexReviewTimeout
            elif isinstance(exc, CodexRPCTransient):
                failure = CodexReviewTransient
            raise failure(f"Codex reviewer {model} failed ({reason}): {exc}") from exc
        abstained = _abstained(text)
        if on_call is not None:
            on_call(label, usage, reason + (":abstained" if abstained else ""))
        return text, usage, abstained

    automatic_sol = allow_escalation and reason == "routine-review"
    material = f"{_SOL_INSTRUCTIONS}\n\n{prompt}" if automatic_sol else prompt
    text, usage, abstained = attempt(model, reason, material)
    if automatic_sol and abstained:
        model = ASTRA_MODEL
        text, usage, abstained = attempt(model, "escalated:sol-abstained", prompt)
    if abstained:
        raise CodexReviewError(f"Codex reviewer {model} abstained without a verdict")
    return CodexReviewText(text, _label(model)), usage
