"""Run the prompt-only Fleet reviewer in an isolated Codex app-server thread.

The CLI must acknowledge tool isolation and report no instructions or environments
before it receives review material. Use the existing ChatGPT login in place.
"""

from __future__ import annotations

import math
import os
import re

from fleet_lib.claude_reviewer import ReviewerError
from fleet_lib.codex_rpc import run_isolated_review
from fleet_lib.envfile import env_value

DEFAULT_TIMEOUT = 900
_CHILD_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "CODEX_HOME",
})


def _setting(name: str, env: dict | None, default: str = "") -> str:
    value = env_value(name) if env is None else env.get(name)
    return (value or "").strip() or default


def is_codex_backend(env: dict | None = None) -> bool:
    return _setting("ADVERSARIAL_REVIEW_BACKEND", env).lower() == "codex"


def reviewer_model(env: dict | None = None) -> str:
    model = _setting("CODEX_REVIEWER_MODEL", env)
    if not re.fullmatch(r"gpt-[A-Za-z0-9][A-Za-z0-9._-]*", model):
        raise ReviewerError("CODEX_REVIEWER_MODEL must specify a GPT model ID")
    return model


def codex_reviewer_label(env: dict | None = None) -> str:
    """Record the requested route. The local RPC is not inference attestation."""
    return f"codex:requested:{reviewer_model(env)}"


def call_codex_reviewer(prompt: str, timeout: int | None = None, *,
                        env: dict | None = None) -> tuple[str, dict]:
    """Review material in an ephemeral thread, with no fallback on error."""
    wait = DEFAULT_TIMEOUT if timeout is None else timeout
    if not math.isfinite(wait) or wait <= 0:
        raise ReviewerError("Codex reviewer timeout must be positive and finite")
    source = os.environ if env is None else env
    child_env = {key: source[key] for key in _CHILD_ENV if key in source}
    cli = _setting("CODEX_REVIEWER_CLI", env, "codex")
    command = [cli, "app-server", "--forced-login-method", "chatgpt", "--listen", "stdio://"]
    return run_isolated_review(command, prompt, model=reviewer_model(env), timeout=wait, env=child_env)
