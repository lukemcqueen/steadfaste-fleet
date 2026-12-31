"""Install Fleet's Codex context default through Codex's native config API.

Only the base user layer is written. Native project, profile, policy and CLI
overrides keep their normal precedence. The layer version makes the write
conditional on the user file remaining unchanged after the read.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import time

from fleet_lib.claude_reviewer import ReviewerError
from fleet_lib.codex_rpc import _Stdio
from fleet_lib.context_budget import COMPACT_AT_TOKENS


LIMIT_KEY = "model_auto_compact_token_limit"
SCOPE_KEY = "model_auto_compact_token_limit_scope"
RPC_TIMEOUT_SECONDS = 15


def apply_defaults(rpc, *, check=False):
    """Return (success, status) without exposing configuration values."""
    current = rpc.request("config/read", {"includeLayers": True})
    config = current["config"]
    if not isinstance(config, dict) or LIMIT_KEY not in config:
        return False, "Codex did not expose the native compaction setting"

    if config[LIMIT_KEY] is not None:
        return True, "existing native compaction limit preserved"
    if config.get(SCOPE_KEY) not in (None, "total"):
        return True, "existing compaction scope preserved"

    user_layers = [layer for layer in current["layers"] if layer["name"]["type"] == "user"]
    if len(user_layers) != 1:
        return False, "Codex did not identify one user configuration layer"
    user = user_layers[0]
    if user["name"].get("profile") is not None:
        return False, "Codex selected a profile instead of the base user configuration"
    version = user.get("version")
    if not isinstance(version, str) or not version:
        return False, "Codex did not provide a user configuration version"
    if check:
        return False, "native compaction limit is unset"

    result = rpc.request("config/value/write", {
        "keyPath": LIMIT_KEY,
        "value": COMPACT_AT_TOKENS,
        "mergeStrategy": "upsert",
        "expectedVersion": version,
    })
    if result.get("status") not in ("ok", "okOverridden"):
        return False, "Codex did not confirm the configuration write"
    effective = rpc.request("config/read", {"includeLayers": False})["config"]
    if effective.get(LIMIT_KEY) == COMPACT_AT_TOKENS:
        return True, f"native compaction default set to {COMPACT_AT_TOKENS:,} tokens"
    if result["status"] == "okOverridden" and effective.get(LIMIT_KEY) is not None:
        return True, "higher-priority native compaction limit preserved"
    return False, "Codex did not confirm an effective compaction limit"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("codex")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    enabled = os.environ.get("FLEET_CODEX_AUTO_COMPACT", "1")
    if enabled == "0":
        print("Codex usage defaults: disabled by FLEET_CODEX_AUTO_COMPACT=0")
        return 0
    if enabled != "1":
        print("Codex usage defaults: FLEET_CODEX_AUTO_COMPACT must be 0 or 1")
        return 3
    try:
        with subprocess.Popen([args.codex, "app-server"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                rpc = _Stdio(proc, time.monotonic() + RPC_TIMEOUT_SECONDS)
                rpc.request("initialize", {"clientInfo": {"name": "fleet-usage-defaults", "version": "1"}})
                rpc.send("initialized")
                ok, status = apply_defaults(rpc, check=args.check)
            finally:
                proc.kill()
    except (OSError, KeyError, TypeError, ValueError, ReviewerError):
        ok, status = False, "Codex native configuration could not be checked or updated"
    print(f"Codex usage defaults: {status}")
    return 0 if ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
