"""Doctor check: loop-gov-mcp.py is registered as EXACTLY the two role-distinct servers.

Slice B (Moses plan, pro review 13983/13990): the single binary runs under TWO named
registrations distinguished by `--role` in their args — `loop-governance` (lock lifecycle
+ scoring + task state) and `review` (re-review + feedback + cycle-read, no lock authority).
This replaces the old one-name rule (2026-10-28: "keep the name review") because the
mcp__loop_governance__* vs mcp__review__* prefix confusion came from docs/agents calling the
lifecycle tools by the loop-governance name while the server was only registered as review.
Both names are now real, role-distinct, and the doctor enforces BOTH present and correctly
role-matched.

Exactly these two may run the probe; a THIRD registration of the probe would create a
second view of the lock store (begin_change/end_change/check_lock/reclaim_dead_locks are
single-lock-authority tools) and is a FAIL.
"""

import os
import re
from pathlib import Path

# Two role-distinct registrations of the single loop-gov binary (Slice B, pro review
# 13983/13990). `review` = the 7 no-lock-authority tools; `loop-governance` = the
# complement (lock lifecycle + scoring + task state). Each registration carries the
# matching `--role` in its args — the doctor's role of record. Exactly these two
# may run the probe; a third process would double the lock-store views.
ROLE_NAMES = {"loop-governance": "loop-governance", "review": "review"}
PROBE_BINARY = "loop-gov-mcp.py"
DEFAULT_CONFIG = Path(os.path.expanduser("~/.hermes/config.yaml"))


def _registered_role(joined_args: str) -> str:
    """Pull `--role <x>` out of a joined-args string; empty if absent."""
    parts = joined_args.split()
    for i, tok in enumerate(parts):
        if tok == "--role" and i + 1 < len(parts):
            return parts[i + 1]
    return ""

# "OPEN" checks also read the Pi/Claude mcp.json when present, so the same doctor run
# covers every harness a host may run.
PI_MCP = Path(os.path.expanduser("~/.pi/agent/mcp.json"))
CLAUDE_MCP = [
    Path(os.path.expanduser("~/.claude.json")),
    Path(os.path.expanduser("~/.claude/settings.local.json")),
]
# Repo project-scope .mcp.json — tracked copy removed 2026-12-04 (foreign-host
# paths break every non-authoring host); the check still guards hosts that have
# one, and covers a per-repo override a host creates on purpose.
REPO_MCP = Path(os.path.expanduser("~/steadfaste-fleet/.mcp.json"))


def _parse_yaml_servers(config_path: Path) -> dict:
    """Dependency-free `mcp_servers:` block reader: {name: "joined args"}.

    YAML-lite by design - the agent runtime has shipped without a YAML library before,
    and a doctor check must never be the thing that needs one. Handles exactly the shape
    the Hermes CLI's MCP registration writes:
        mcp_servers:
          <name>:
            command: ...
            args:
              - <arg>
            enabled: true
    """
    try:
        text = config_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    servers, current, args = {}, None, []
    key_re = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$")
    for line in text.splitlines():
        m = key_re.match(line)
        if m:
            if current is not None:
                servers[current] = " ".join(args)
            current, args = m.group(1), []
        elif current is not None and line.startswith("      - "):
            args.append(line[7:].strip())
    if current is not None:
        servers[current] = " ".join(args)
    return servers


def _parse_pi_servers(mcp_json: Path) -> dict:
    """~/.pi/agent/mcp.json: {"mcpServers": {name: {"args": [...]}}} — parsed without yaml."""
    try:
        import json
        doc = json.loads(mcp_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {name: " ".join((cfg or {}).get("args") or []) for name, cfg in
            (doc.get("mcpServers") or {}).items()}


def _registrations() -> dict:
    merged = dict(_parse_yaml_servers(DEFAULT_CONFIG))
    if PI_MCP.exists():
        for k, v in _parse_pi_servers(PI_MCP).items():
            merged.setdefault(k, v)
    return merged


def check_mcp_role_names(res) -> None:
    """Exactly the two role-distinct loop-gov registrations, role-matched.

    loop-governance (--role loop-governance: lifecycle/scoring/task) and review
    (--role review: re-review/feedback/cycle-read) — both running the probe, each
    with the matching --role in its args, and no third registration of the probe
    (a third process would create a second view of the lock store)."""
    if not DEFAULT_CONFIG.exists() and not PI_MCP.exists():
        res.add("MCP loop-gov role servers", "SKIP",
                f"no {DEFAULT_CONFIG} or {PI_MCP} — no harness config here to read")
        return
    registered = _registrations()
    role_by_name = {n: _registered_role(args) for n, args in registered.items()
                    if PROBE_BINARY in args}
    if not role_by_name:
        res.add(
            "MCP loop-gov role servers",
            "FAIL",
            f"no MCP server runs {PROBE_BINARY} — governance is unreachable",
            fix="fleet install <your-harness> (re-wires loop-governance + review from "
                f"$HOME/.steadfaste-fleet/tools/loop-governance/{PROBE_BINARY}), then "
                "fleet mcp verify")
        return
    bad = []
    for n in sorted(role_by_name):
        if n not in ROLE_NAMES:
            bad.append(f"{n} (unexpected third registration runs the probe)")
    for name, want in ROLE_NAMES.items():
        if name not in role_by_name:
            bad.append(f"{name} missing")
            continue
        got = role_by_name[name]
        if got != want:
            bad.append(f"{name} has --role '{got or '(none)'}', expected '{want}'")
    if not bad:
        res.add("MCP loop-gov role servers", "PASS",
                "loop-gov MCP = exactly loop-governance(--role loop-governance) + "
                "review(--role review)")
        return
    res.add(
        "MCP loop-gov role servers",
        "FAIL",
        "; ".join(bad),
        fix="ensure loop-gov-mcp.py is registered under BOTH loop-governance and review "
            "with the matching --role (see docs/loop-governance-reference.md)",
    )


def check_mcp_command_paths(res) -> None:
    """MCP server commands/args must resolve on THIS host — dead paths FAIL.

    2026-12-04 (moses): the fleet repo's tracked .mcp.json hardcoded another
    host's home absolute paths (a macOS /Users/... tree on Linux), so on Linux
    every governance server ENOENT'd at spawn and the Claude bot silently lost
    begin_change / end_change. Claude Code interpolates NOTHING in
    command/args (measured 2026-12-04:
    docs/evidence/mcp-no-interpolation-2026-12-04.txt), so an absolute path
    that does not EXIST locally is a hard
    failure — the server can never start (checked on the FULL path, not just
    the top-level dir). Scan every claude registration (user scope
    ~/.claude.json, repo project scope .mcp.json) plus the pi harness mcp.json
    so no agent silently loses its tools on any host. A config that exists
    but is unreadable/malformed is a WARN, never a silent skip.
    """
    import json as _json

    bad = []
    unreadable = []

    def _check(name, toks, where):
        for tok in toks:
            if not tok or not tok.startswith("/"):
                continue
            if not os.path.exists(tok):
                bad.append(f"{where}:{name}: {tok} does not exist on this host")
                return

    for path, where in ((CLAUDE_MCP[0], "~/.claude.json"),
                        (REPO_MCP, "~/steadfaste-fleet/.mcp.json")):
        if not path.exists():
            continue
        try:
            doc = _json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            unreadable.append(f"{where} exists but is not readable/valid JSON")
            continue
        for n, s in (doc.get("mcpServers") or {}).items():
            s = s or {}
            _check(n, [s.get("command", "")] + list(s.get("args") or []), where)

    if PI_MCP.exists():
        try:
            pi_doc = _json.loads(PI_MCP.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            unreadable.append("~/.pi/agent/mcp.json exists but is not readable/valid JSON")
        else:
            for n, cfg in (pi_doc.get("mcpServers") or {}).items():
                _check(n, " ".join((cfg or {}).get("args") or []).split(),
                       "~/.pi/agent/mcp.json")

    if bad:
        res.add("MCP server paths", "FAIL", "; ".join(sorted(bad)),
                fix="run install-claude-governance.sh (it disables missing-path "
                    "project servers) and remove stale user-scope entries; verify "
                    "with `claude mcp list` (no /Users/... on Linux, no /home/... "
                    "on macOS)")
        return
    if unreadable:
        res.add("MCP server paths", "WARN", "; ".join(unreadable),
                fix="fix or remove the unreadable file, then run "
                    "install-claude-governance.sh to re-register")
        return
    res.add("MCP server paths", "PASS",
            "every registered MCP command resolves on this host")
