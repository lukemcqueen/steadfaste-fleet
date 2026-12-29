#!/usr/bin/env python3
"""Re-apply the local mcp_tool.py fast-fail probe fix after hermes updates.

Upstream bug (NousResearch hermes-agent, tools/mcp_tool.py ~6189, present
on origin/main as of 2026-08-28): the #81995 fast-fail guard probes the
stdio child-watcher with ``inspect.isawaitable(_watch_children())`` — which
INVOKES the async function, creating a coroutine that is never awaited or
scheduled. Every MCP call leaks one coroutine:

    RuntimeWarning: coroutine 'MCPServerTask._watch_stdio_children' was
    never awaited

Symptom (Titus 2026-08-28): loop-governance MCP calls return empty/garbled
results, so begin_change never completes and the enforcer blocks all write
tools "even for inspection."

Fix: probe the FUNCTION with asyncio.iscoroutinefunction() instead of
invoking it. The real watcher instance is created once in the fast-fail
branch (asyncio.ensure_future(_watch_children())).

Re-apply: every `hermes update` replaces tools/mcp_tool.py and reverts this
fix. fleet-update.sh runs this script after each deploy. Idempotent: SKIPs
when the fix is present.

Upstream PR: to be filed once local convergence is verified.

Usage:
    python3 apply-mcp-tool-watch-fix.py            # apply if missing
    python3 apply-mcp-tool-watch-fix.py --status   # report only
    python3 apply-mcp-tool-watch-fix.py --force    # re-apply always
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERMES_AGENT = Path.home() / ".hermes" / "hermes-agent"
MCP_TOOL = HERMES_AGENT / "tools" / "mcp_tool.py"
# Upstream refactored the stdio watchdog out of mcp_tool.py into
# mcp_tool_handlers.py (2026-09-02) — the probe code now lives there.
MCP_TOOL_HANDLERS = HERMES_AGENT / "tools" / "mcp_tool_handlers.py"
# Later upstream moved it again, into the tools/mcp/ package, and dropped
# mcp_tool.py altogether (seen on esther 2026-12-29).
MCP_PACKAGE_HANDLERS = HERMES_AGENT / "tools" / "mcp" / "handlers.py"

# The buggy probe (as shipped upstream) and the fixed probe.
BUGGY = (
    "                    _watch_ok = (\n"
    "                        _watch_children is not None\n"
    "                        and inspect.isawaitable(_watch_children())\n"
    "                        and asyncio.iscoroutine(_call_coro)\n"
    "                    )\n"
)
FIXED = (
    "                    _watch_ok = (\n"
    "                        _watch_children is not None\n"
    "                        and asyncio.iscoroutinefunction(_watch_children)\n"
    "                        and asyncio.iscoroutine(_call_coro)\n"
    "                    )\n"
)

# Marker comment inserted with the fix, so --status / idempotency can detect
# "fixed" even if upstream reformats the exact BUGGY text.
FIX_MARKER = "# Local fix: probe _watch_stdio_children as a function, not an invocation (upstream #81995 sibling bug, 2026-08-28)"


def _is_fixed(src: str) -> bool:
    # Fixed = the watcher is probed as a FUNCTION, never invoked during the
    # probe. Matches both the local form (`asyncio.iscoroutinefunction`,
    # with the FIX_MARKER comment) and the upstream-native fix
    # (`inspect.iscoroutinefunction(_watch_children)`, landed on
    # origin/main after the local patch was written — 2026-09-02). Both
    # spellings reference the same predicate; the substring check covers
    # either without matching the buggy `isawaitable(_watch_children())`
    # invocation form.
    return FIX_MARKER in src or "iscoroutinefunction(_watch_children)" in src


def _is_probe_removed(src: str) -> bool:
    # Upstream refactored the stdio watchdog from mcp_tool.py into
    # mcp_death_supervisor.py — the _watch_children function no longer
    # exists, so the probe mechanism is gone. The coroutine-leak bug
    # is structurally removed; nothing to patch. Require positive evidence
    # of the refactor (supervisor import/use), not just absence of the
    # probe — otherwise ANY unrelated content would read as "removed".
    return "_watch_children" not in src and "mcp_death_supervisor" in src


def _is_natively_fixed_upstream() -> bool:
    """Positive evidence that the watchdog moved out of mcp_tool.py and is
    fixed upstream in the sibling handler file.

    The 2026-09-02 refactor moved the probe into mcp_tool_handlers.py, where
    upstream lands the native fix as ``inspect.iscoroutinefunction(_watch_children)``
    (probe the FUNCTION, never invoke it). Require BOTH the moved symbol and
    the native probe spelling — a buggy sibling is NOT evidence of a fix, and
    a buggy copy in either known location outweighs a fixed one in the other.
    """
    fixed = False
    for path in (MCP_TOOL_HANDLERS, MCP_PACKAGE_HANDLERS):
        if not path.exists():
            continue
        src = path.read_text(encoding="utf-8", errors="replace")
        if "isawaitable(_watch_children())" in src:
            return False
        if "_watch_stdio_children" in src and "iscoroutinefunction(_watch_children)" in src:
            fixed = True
    return fixed


def _apply() -> bool:
    if not MCP_TOOL.exists():
        if _is_natively_fixed_upstream():
            print("SKIP: mcp_tool.py is gone upstream and its replacement is natively fixed — nothing to patch")
            return True
        print(f"FAIL: {MCP_TOOL} not found, and no natively fixed replacement either", file=sys.stderr)
        return False
    src = MCP_TOOL.read_text(encoding="utf-8", errors="replace")
    if _is_fixed(src):
        print("SKIP: mcp_tool.py watch-probe fix already applied")
        return True
    if _is_probe_removed(src):
        # Upstream refactored the probe out of this file — nothing to patch.
        print("SKIP: mcp_tool.py probe mechanism removed upstream — nothing to fix")
        return True
    if _is_natively_fixed_upstream():
        # The probe moved to mcp_tool_handlers.py AND is natively fixed there —
        # patching mcp_tool.py would inject a fix into a file that no longer
        # carries the bug. Nothing to patch.
        print("SKIP: watch probe moved to mcp_tool_handlers.py and is natively fixed upstream — nothing to patch")
        return True
    if BUGGY not in src:
        print(
            "FAIL: buggy probe pattern not found — upstream may have changed "
            "the surrounding code. Inspect manually.",
            file=sys.stderr,
        )
        return False
    src = src.replace(BUGGY, FIXED, 1)
    # Insert the marker above the fixed block (after the preceding blank line
    # and the _watch_children assignment) for durable detection.
    marker_line = f"                    {FIX_MARKER}\n"
    anchor = "                    _call_coro = server.session.call_tool(tool_name, arguments=args)\n"
    if anchor in src:
        src = src.replace(anchor, anchor + marker_line, 1)
    MCP_TOOL.write_text(src, encoding="utf-8")
    print("APPLIED: mcp_tool.py watch-probe fix (idempotent re-apply ready)")
    return True


def _status() -> int:
    if not MCP_TOOL.exists():
        if _is_natively_fixed_upstream():
            print("STATUS: mcp_tool.py is gone upstream and its replacement is natively fixed — nothing to fix")
            return 0
        print("STATUS: mcp_tool.py not found")
        return 2
    src = MCP_TOOL.read_text(encoding="utf-8", errors="replace")
    if _is_fixed(src):
        print("STATUS: fixed (iscoroutinefunction probe)")
        return 0
    if _is_probe_removed(src):
        print("STATUS: probe mechanism removed upstream — nothing to fix")
        return 0
    if _is_natively_fixed_upstream():
        print("STATUS: probe moved to mcp_tool_handlers.py and is natively fixed upstream — nothing to fix")
        return 0
    if BUGGY in src:
        print("STATUS: BUGGY (isawaitable-invocation probe) — fix needed")
        return 1
    print("STATUS: unknown (probe pattern not matched)")
    return 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Re-apply mcp_tool.py watch-probe fix")
    ap.add_argument("--status", action="store_true", help="report only")
    ap.add_argument("--force", action="store_true", help="re-apply always")
    args = ap.parse_args(argv)

    if args.status:
        return _status()
    ok = _apply()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
