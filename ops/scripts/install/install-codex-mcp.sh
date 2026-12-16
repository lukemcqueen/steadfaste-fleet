#!/usr/bin/env bash
# Project the shared fleet MCP surfaces onto OpenAI Codex using its own CLI.
# User-scoped registrations live in CODEX_HOME/config.toml (default ~/.codex);
# this adapter delegates all config writes to `codex mcp add` (which honours
# CODEX_HOME from the environment), so isolation holds transitively.
# Registration uses the documented `codex mcp add NAME --env KEY=VALUE -- COMMAND` form.
# This adapter never edits Codex config directly and never replaces an existing
# server registration. An incompatible existing registration is a visible error;
# the adapter validates command, args, and AGENT_NAME only (extra env entries on
# a matching registration are tolerated — per design, not validated).
#
# Modes:
#   (no flag) — register missing surfaces; exit 1 on failures, 0 otherwise
#   --check   — read-only: report missing surfaces, exit 0 (informational).
#               An INCOMPATIBLE existing registration is a FAILURE in every mode,
#               including this one: exit 1, entry left untouched.
#   --verify  — fail if any surface is missing; exit 1 on missing or failures
#
# PRESENCE GATE (all modes): when the Codex CLI is not installed, the adapter
# prints "nothing to wire, nothing verified (not a fault)" and exits 0 WITHOUT
# verifying. That is deliberate adapter semantics — a host without the harness is
# a no-op, so fleet-update.sh can run the harness loop on every host. Absence
# stays VISIBLE through the registry's `presence:` declaration (the codex entry
# lists `cmd:codex` alongside the default config path) and through
# `fleet harness verify codex`, which prints "agent: absent — none of [...] /
# a host without the harness is not a fault" — captured in
# docs/evidence/codex-live-verify-2026-12-01.txt. Do not read this adapter's
# exit 0 as "verified".
#
#   --remove  — `codex mcp remove` for each registered fleet name
#               (mcp_surface_all_names) when the Codex CLI resolves; Codex's own
#               config file is never edited, so without the CLI it is a no-op, exit 0.
#               A failed/unparseable `mcp list` or any failed removal → exit 1.
#
# Usage: install-codex-mcp.sh [--check|--verify|--remove]
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
. "${HERE}/mcp-surface.inc.sh"
MODE="add"
case "${1:-}" in
  --check) MODE="check" ;;
  --verify) MODE="verify" ;;
  --remove) MODE="remove" ;;
  --help|-h) echo "Usage: $0 [--check|--verify|--remove]"; exit 0 ;;
  "") ;;
  *) echo "ERROR: unknown option: $1" >&2; echo "Usage: $0 [--check|--verify|--remove]" >&2; exit 2 ;;
esac
if [[ $# -gt 1 ]]; then
  echo "ERROR: unexpected argument: $2" >&2; echo "Usage: $0 [--check|--verify|--remove]" >&2; exit 2
fi
OS="$(host_os)"
CODEX_BIN="$(resolve_cli codex || true)"
if [[ "${MODE}" == "remove" ]]; then
  if [[ -z "${CODEX_BIN}" ]]; then
    echo "codex: CLI not found — nothing to remove (Codex's config is only edited through its CLI)."
    exit 0
  fi
  # A list that fails or cannot be parsed is an ERROR, never "nothing registered":
  # reporting 0 removed with exit 0 would read as a clean uninstall while the
  # registrations remain. Every failed `mcp remove` is counted → exit 1.
  if ! _codex_listed="$("${CODEX_BIN}" mcp list --json </dev/null 2>/dev/null)"; then
    echo "ERROR: codex mcp list --json failed — cannot tell which fleet servers are registered; nothing removed" >&2
    exit 1
  fi
  if ! _codex_names="$(printf '%s' "${_codex_listed}" | "$(resolve_python)" -c '
import json, sys
try:
    d = json.load(sys.stdin)
except ValueError:
    sys.exit(3)
if isinstance(d, dict):
    d = d.get("servers")
if not isinstance(d, list):
    sys.exit(3)
for e in d:
    if isinstance(e, dict) and isinstance(e.get("name"), str):
        print(e["name"])
')"; then
    echo "ERROR: codex mcp list --json returned output this adapter cannot parse — nothing removed" >&2
    exit 1
  fi
  _removed=0
  _remove_failed=0
  for name in $(mcp_surface_all_names); do
    if printf '%s\n' "${_codex_names}" | grep -qx -- "${name}"; then
      if "${CODEX_BIN}" mcp remove "${name}" </dev/null >/dev/null 2>&1; then
        echo "  - ${name}: removed (codex mcp remove)"
        _removed=$((_removed + 1))
      else
        echo "  ✗ ${name}: codex mcp remove FAILED" >&2
        _remove_failed=$((_remove_failed + 1))
      fi
    fi
  done
  echo "codex mcp surface: ${_removed} fleet server(s) removed, ${_remove_failed} failed"
  [[ "${_remove_failed}" -eq 0 ]] || exit 1
  exit 0
fi
if [[ -z "${CODEX_BIN}" ]]; then
  # Deliberate no-op. Say plainly that NOTHING was verified — an exit 0 here must
  # never be read as "the wiring is fine" (review finding, loop-governance cycle 15372). Absence is surfaced by the
  # registry's `presence:` declaration and `fleet harness verify codex`.
  echo "codex: not found on PATH or in usual install locations (${OS}) — nothing to wire, nothing verified (not a fault)."
  exit 0
fi
PY="${FLEET_PYTHON:-${HOME}/.steadfaste-fleet/venv/bin/python3}"
if [[ ! -x "${PY}" ]]; then PY="$(resolve_python || true)"; fi
if [[ -z "${PY}" || ! -x "${PY}" ]]; then
  echo "ERROR: no usable fleet Python; set FLEET_PYTHON or PYTHON." >&2
  exit 1
fi
REPO_ROOT="${REPO_ROOT:-$(mcp_surface_repo_root)}"
AGENT_NAME="${AGENT_NAME:-}"
if [[ -z "${AGENT_NAME}" && -f "${HOME}/.steadfaste-fleet/agent.env" ]]; then
  # Quote-stripping mirrors os-config.sh::ensure_agent_identity — the installer
  # must resolve the SAME identity the rest of the fleet does, or MCP
  # registration and git authorship would disagree.
  AGENT_NAME="$(grep -E '^AGENT_NAME=' "${HOME}/.steadfaste-fleet/agent.env" | head -1 | cut -d= -f2- | tr -d "\"'" || true)"
fi
# Strip surrounding whitespace, then validate the name. The CHARSET and LENGTH
# rule is the fleet's own (ops/scripts/manage/fleet-agent-manager.py
# ::_validate_agent_name: alphanumeric + `-`/`_`, max 64) plus one addition —
# the first character may not be a hyphen, so option-like text can never be
# parsed as a flag. This installer deliberately does NOT case-fold: identity must
# match os-config.sh::ensure_agent_identity's read, which does not normalise case
# either. AGENT_NAME is interpolated into Codex's `--env KEY=VALUE` argument, so
# a value carrying spaces, quotes, shell metacharacters, or option-like leading
# text must be REFUSED here rather than silently handed to the CLI to mis-parse.
# tests/test_codex_integration.py::test_codex_agent_name_rule_matches_fleet_validator
# pins this against the referenced validator.
AGENT_NAME="${AGENT_NAME#"${AGENT_NAME%%[![:space:]]*}"}"
AGENT_NAME="${AGENT_NAME%"${AGENT_NAME##*[![:space:]]}"}"
if [[ -z "${AGENT_NAME}" ]]; then
  echo "ERROR: AGENT_NAME unavailable (set it or configure ~/.steadfaste-fleet/agent.env)." >&2
  exit 1
fi
if [[ ! "${AGENT_NAME}" =~ ^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$ ]]; then
  echo "ERROR: AGENT_NAME is not a valid agent name; refusing to pass it to codex mcp add." >&2
  echo "  Rule: 1-64 chars, alphanumeric/underscore/hyphen, must not start with a hyphen." >&2
  echo "  Got: $(printf '%q' "${AGENT_NAME}")" >&2
  exit 1
fi

SURFACE_LINES=""
add_surface_row() {
  local name="$1" deployed="$2" src="$3" extra="${4:-}" script
  script="$(mcp_surface_resolve "${deployed}" "${src}" "${REPO_ROOT}")"
  if [[ -z "${script}" ]]; then
    echo "ERROR: ${name}: MCP server missing at ${deployed//\$\{HOME\}/${HOME}} and repo source ${src}" >&2
    return 1
  fi
  SURFACE_LINES="${SURFACE_LINES}${name}"$'\t'"${script}"$'\t'"${extra}"$'\n'
}
while IFS=$'\t' read -r name deployed src; do
  [[ -z "${name}" ]] || add_surface_row "${name}" "${deployed}" "${src}"
done <<EOF
$(mcp_surface_lines)
EOF
# Governance is a separate shared capability from memory/context (one definition:
# mcp_governance_lines in mcp-surface.inc.sh).
while IFS=$'\t' read -r name deployed src extra; do
  [[ -z "${name}" ]] || add_surface_row "${name}" "${deployed}" "${src}" "${extra}"
done <<EOF
$(mcp_governance_lines)
EOF

export SURFACE_LINES CODEX_BIN PY AGENT_NAME MODE
"${PY}" - <<'PY'
import json
import os
import subprocess
import sys

cli = os.environ["CODEX_BIN"]
python = os.environ["PY"]
agent = os.environ["AGENT_NAME"]
mode = os.environ["MODE"]
rows = [line.split("\t") for line in os.environ["SURFACE_LINES"].splitlines() if line]

def run(args):
    try:
        result = subprocess.run([cli, *args], capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"ERROR: codex {' '.join(args[:3])} failed to run: {exc}", file=sys.stderr)
        return None
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        print(f"ERROR: codex {' '.join(args[:3])} exited {result.returncode}"
              + (f": {detail[-1]}" if detail else ""), file=sys.stderr)
        return None
    return result.stdout

listed = run(["mcp", "list", "--json"])
if listed is None:
    sys.exit(2)
try:
    data = json.loads(listed)
except json.JSONDecodeError as exc:
    print(f"COULD NOT VERIFY: codex mcp list --json returned invalid JSON: {exc}", file=sys.stderr)
    sys.exit(2)
if isinstance(data, list):
    entries = data
elif isinstance(data, dict) and isinstance(data.get("servers"), list):
    entries = data["servers"]
else:
    print("COULD NOT VERIFY: unsupported JSON shape from codex mcp list --json", file=sys.stderr)
    sys.exit(2)
if any(not isinstance(item, dict) or not isinstance(item.get("name"), str) for item in entries):
    print("COULD NOT VERIFY: Codex MCP list entries lack string names", file=sys.stderr)
    sys.exit(2)
registered = {item["name"] for item in entries}
added = already = missing = failed = 0
for parts in rows:
    name, script = parts[:2]
    extra = parts[2].split() if len(parts) > 2 and parts[2] else []
    expected_args = [script, *extra]
    if name in registered:
        current = run(["mcp", "get", name, "--json"])
        if current is None:
            failed += 1
            continue
        try:
            cfg = json.loads(current)
            if isinstance(cfg, list) and len(cfg) == 1:
                cfg = cfg[0]
            if not isinstance(cfg, dict):
                raise ValueError("expected a JSON object")
            if cfg.get("enabled") is not True:
                raise ValueError("existing server is disabled; left unchanged")
            transport = cfg.get("transport")
            if not isinstance(transport, dict) or transport.get("type") != "stdio":
                raise ValueError("existing transport is not stdio")
            command = transport.get("command")
            args = transport.get("args", [])
            env = transport.get("env", {})
            if not isinstance(env, dict):
                raise ValueError("existing env is not a JSON object")
            if command != python or args != expected_args or env.get("AGENT_NAME") != agent:
                raise ValueError("existing command/args/AGENT_NAME differ; left unchanged")
        except (json.JSONDecodeError, ValueError, AttributeError) as exc:
            print(f"ERROR: {name}: could not verify existing registration: {exc}", file=sys.stderr)
            failed += 1
            continue
        print(f"  = {name}: already registered and matches fleet command")
        already += 1
        continue
    if mode == "check":
        print(f"  - {name}: NOT registered (would add)")
        missing += 1
        continue
    if mode == "verify":
        print(f"  ✗ {name}: NOT registered", file=sys.stderr)
        missing += 1
        continue
    command = ["mcp", "add", name, "--env", f"AGENT_NAME={agent}", "--", python, script, *extra]
    if run(command) is None:
        failed += 1
        continue
    # A zero exit is not proof; read back from Codex's own registry and inspect
    # the actual command/config before reporting success.
    after = run(["mcp", "get", name, "--json"])
    try:
        cfg = json.loads(after) if after is not None else None
        if isinstance(cfg, list) and len(cfg) == 1:
            cfg = cfg[0]
        if not isinstance(cfg, dict):
            raise ValueError("expected a JSON object")
        if cfg.get("enabled") is not True:
            raise ValueError("read-back server is disabled")
        transport = cfg.get("transport")
        if not isinstance(transport, dict) or transport.get("type") != "stdio":
            raise ValueError("read-back transport is not stdio")
        env = transport.get("env", {})
        if not isinstance(env, dict):
            raise ValueError("read-back env is not a JSON object")
        if transport.get("command") != python or transport.get("args", []) != expected_args or env.get("AGENT_NAME") != agent:
            raise ValueError("read-back does not match requested command")
    except (json.JSONDecodeError, ValueError, AttributeError) as exc:
        print(f"ERROR: {name}: registration read-back failed: {exc}", file=sys.stderr)
        failed += 1
        continue
    listed_after = run(["mcp", "list", "--json"])
    try:
        current_entries = json.loads(listed_after) if listed_after is not None else None
        if isinstance(current_entries, dict) and isinstance(current_entries.get("servers"), list):
            current_entries = current_entries["servers"]
        if not isinstance(current_entries, list) or not any(
                isinstance(item, dict) and item.get("name") == name for item in current_entries):
            raise ValueError("server is absent from codex mcp list --json after add")
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"ERROR: {name}: registration list verification failed: {exc}", file=sys.stderr)
        failed += 1
        continue
    print(f"  + {name}: registered and read back")
    added += 1
print(f"codex mcp surface: {added} added, {already} already, {missing} missing, {failed} failed")
sys.exit(1 if failed or (missing and mode == "verify") else 0)
PY
