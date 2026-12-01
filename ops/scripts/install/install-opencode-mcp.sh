#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  install-opencode-mcp.sh — project the fleet MCP surface onto OpenCode.
#
#  IMPLEMENTED 2026-12-01 (was a scaffold). The shape it writes was MEASURED on
#  a live host (opencode 1.15.10): MCP servers live DIRECTLY under the top-level
#  `mcp` key — `"mcp": { "<name>": { "type": "local", "command": [ ... ],
#  "enabled": true, "environment": {...} } }` — with `enabled` REQUIRED and a
#  `command` ARRAY (never a string). Newer OpenCode releases (V2, per the docs
#  read 2026-11-23) move server names under `mcp.servers`; re-MEASURE the shape
#  with `opencode mcp list` after a version bump before trusting this projection.
#
#  The config file is PLAIN JSON here. OpenCode also accepts JSONC; a JSONC file
#  (comments/trailing commas) fails this script's parse LOUDLY with the path to
#  convert — never silently skipped.
#
#  PORTABILITY: macOS (Titus) + Linux. Bash 3.2-safe; no GNU-only flags. The
#  JSON edit runs under python3 (stdlib only) and is atomic (tmp + rename).
#
#  Usage:
#     install-opencode-mcp.sh            # register anything missing (idempotent)
#     install-opencode-mcp.sh --check    # report state, change nothing
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=mcp-surface.inc.sh
. "${HERE}/mcp-surface.inc.sh"

MODE="add"
case "${1:-}" in
  --check)   MODE="check" ;;
  --help|-h) sed -n '2,18p' "$0"; exit 0 ;;
esac

OS="$(host_os)"
OPENCODE_BIN="$(resolve_cli opencode || true)"
# opencode's official installer (curl -fsSL https://opencode.ai/install | bash)
# puts the binary in ~/.opencode/bin and does NOT add it to PATH — on a Linux
# host (the fleet majority) `command -v opencode` may be empty while the harness
# IS present, and resolve_cli (shared mcp-surface.inc.sh) does not know that
# path. Fall back to it HERE, scoped to this installer; the shared candidate
# list stays untouched for every other adapter.
if [[ -z "${OPENCODE_BIN}" && -x "${HOME}/.opencode/bin/opencode" ]]; then
  OPENCODE_BIN="${HOME}/.opencode/bin/opencode"
fi
if [[ -z "${OPENCODE_BIN}" ]]; then
  echo "opencode: not found on PATH or in the usual install locations (${OS}) — nothing to wire, not a fault."
  exit 0
fi

# The MCP servers need yaml + the mcp SDK, so the interpreter is the FLEET
# VENV (the one fleet-update registers every MCP server against), never the
# bare system python3. Override with FLEET_VENV_PYTHON / PYTHON.
PY="${FLEET_VENV_PYTHON:-${HOME}/.steadfaste-fleet/venv/bin/python3}"
if [[ ! -x "${PY}" ]]; then
  PY="${PYTHON:-}"
fi
if [[ -z "${PY}" || ! -x "${PY}" ]]; then
  PY="$(resolve_python || true)"
fi
if [[ -z "${PY}" || ! -x "${PY}" ]]; then
  echo "ERROR: no python3 found on this host (${OS}). Set PYTHON=/path/to/python3 and re-run." >&2
  exit 1
fi

REPO_ROOT="$(mcp_surface_repo_root)"
OPENCODE_CONFIG="${OPENCODE_CONFIG:-${HOME}/.config/opencode/opencode.json}"

# Identity: the per-host agent name (see AGENTS.md rule 21 — host-derived, never
# guessed). Mirrors install-pi-mcp.sh's derivation from agent.env.
DEFAULT_AGENT=""
if [[ -f "${HOME}/.steadfaste-fleet/agent.env" ]]; then
  DEFAULT_AGENT="$(grep -E '^AGENT_NAME=' "${HOME}/.steadfaste-fleet/agent.env" 2>/dev/null | head -1 | cut -d= -f2- || true)"
fi
AGENT_NAME="${AGENT_NAME:-${DEFAULT_AGENT:-}}"

echo "opencode config: ${OPENCODE_CONFIG} (shape measured on opencode 1.15.10: mcp.<name>)"

# Build the surface rows: name <TAB> resolved script path <TAB> extra args
# (deployed first, repo source fallback — same resolution the scaffold used; a
# row with no script is reported as a fault, never silently dropped).
SURFACE_LINES=""
while IFS=$'\t' read -r name deployed src; do
  [[ -z "${name}" ]] && continue
  script="$(mcp_surface_resolve "${deployed}" "${src}" "${REPO_ROOT}")"
  if [[ -z "${script}" ]]; then
    echo "  ✗ ${name}: no script at ${deployed//\$\{HOME\}/${HOME}} and no repo source ${src}"
    exit 1
  fi
  SURFACE_LINES="${SURFACE_LINES}${name}"$'\t'"${script}"$'\n'
done <<EOF
$(mcp_surface_lines)
EOF

# Governance servers (the SAME shared loop-gov-mcp.py pi uses) — a fleet harness
# needs the interactive governance ritual (begin_change/end_change/session_identity),
# not just the memory/session tools. Both roles, one server file, extra --role args.
#
# WHY HARDCODED (not in mcp_surface_lines()): that function is the MEMORY/SESSION
# tool surface (fleet-context + orchestrator extras), deliberately governance-free —
# every harness adapter sources it, and adding governance there would change the
# canonical surface for hermes/claude/codex alike. Governance is a SEPARATE shared
# capability (loop-gov-mcp.py), registered per-harness: install-pi-mcp.sh hardcodes
# LOOP_GOV the same way, and this block mirrors it. If the governance server set or
# its --role args change, update THIS block, install-pi-mcp.sh and the registry's
# opencode `capabilities.governance` together.
while IFS=$'\t' read -r name gov_script src extra; do
  script="$(mcp_surface_resolve "${gov_script}" "${src}" "${REPO_ROOT}")"
  if [[ -z "${script}" ]]; then
    echo "  ✗ ${name}: loop-gov-mcp.py not found (${gov_script} / ${src})"
    exit 1
  fi
  SURFACE_LINES="${SURFACE_LINES}${name}"$'\t'"${script}"$'\t'"${extra}"$'\n'
done <<EOF
loop-governance	${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py	tools/loop-governance/loop-gov-mcp.py	--role loop-governance
review	${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py	tools/loop-governance/loop-gov-mcp.py	--role review
EOF

if [[ -z "${SURFACE_LINES}" ]]; then
  echo "  (empty MCP surface — nothing to register)"
  exit 0
fi

if [[ "$MODE" == "check" ]]; then
  SURFACE_LINES="${SURFACE_LINES}" OPENCODE_CONFIG="${OPENCODE_CONFIG}" PY="${PY}" "$PY" - <<'PY'
import json, os, sys
path = os.path.expanduser(os.environ["OPENCODE_CONFIG"])
rows = [ln.split("\t") for ln in os.environ["SURFACE_LINES"].splitlines() if ln]
py = os.environ["PY"]
if not os.path.isfile(path):
    print(f"  (no config at {path} — opencode present but UNWIRED)")
    sys.exit(0)
try:
    data = json.load(open(path))
except Exception as exc:
    print(f"  ✗ cannot parse {path}: {exc} (JSONC? convert to plain JSON then re-run)")
    sys.exit(1)
mcp = data.get("mcp") or {}
ok = True
for parts in rows:
    name, script = parts[0], parts[1]
    args = parts[2].split() if len(parts) > 2 else []
    want = {"type": "local", "command": [py, script] + args, "enabled": True}
    entry = mcp.get(name)
    if isinstance(entry, dict) and {k: entry.get(k) for k in want} == want:
        print(f"  ✓ {name}: wired ({script} {' '.join(args)})")
    else:
        ok = False
        print(f"  ✗ {name}: NOT wired (expected mcp.{name} -> {want})")
print("STATUS:", "wired" if ok else "unwired")
sys.exit(0 if ok else 1)
PY
  exit 0
fi

# ── Write half: idempotent, byte-preserving JSON projection ─────────────────
if [[ -f "${OPENCODE_CONFIG}" ]]; then
  BACKUP="${OPENCODE_CONFIG}.bak-$(date +%Y%m%dT%H%M%S)"
  cp -p "${OPENCODE_CONFIG}" "${BACKUP}"
  echo "backup: ${BACKUP}"
fi

SURFACE_LINES="${SURFACE_LINES}" OPENCODE_CONFIG="${OPENCODE_CONFIG}" PY="${PY}" AGENT_NAME="${AGENT_NAME}" "$PY" - <<'PY'
import json, os, sys
path = os.path.expanduser(os.environ["OPENCODE_CONFIG"])
rows = [ln.split("\t") for ln in os.environ["SURFACE_LINES"].splitlines() if ln]
py = os.environ["PY"]
agent = os.environ.get("AGENT_NAME", "")

data = {}
if os.path.isfile(path):
    try:
        data = json.load(open(path))
    except Exception as exc:
        print(f"  ✗ cannot parse {path}: {exc} (JSONC? convert to plain JSON then re-run; backup preserved)")
        sys.exit(1)
data.setdefault("$schema", "https://opencode.ai/config.json")
mcp = data.setdefault("mcp", {})

changed = []
for parts in rows:
    name, script = parts[0], parts[1]
    args = parts[2].split() if len(parts) > 2 else []
    entry = {"type": "local", "command": [py, script] + args, "enabled": True}
    if agent:
        entry["environment"] = {"AGENT_NAME": agent}
    if mcp.get(name) != entry:
        mcp[name] = entry
        changed.append(name)

tmp = path + ".tmp"
with open(tmp, "w") as fh:
    json.dump(data, fh, indent=2)
    fh.write("\n")
os.replace(tmp, path)  # atomic — never a torn config

if changed:
    print("registered:", ", ".join(changed))
else:
    print("all surface servers already wired — nothing changed")
PY

echo "verify: opencode mcp list   (each server must show ✓ connected)"
exit 0
