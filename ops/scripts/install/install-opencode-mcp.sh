#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  install-opencode-mcp.sh — project the fleet MCP surface onto OpenCode.
#
#  VERSION-AWARE (2026-12-01). opencode's config shape differs by major version
#  and the fleet runs BOTH: this host's wired install is 1.15.10 (top-level
#  `mcp.<name>` entries with `enabled: true`), while fresh installs — the Linux
#  hosts, via the official installer — are v2.x, whose shape is
#  `mcp.servers.<name>` with NO `enabled` key and a config path of
#  ~/.config/opencode/opencode.json. The major version is detected from
#  `opencode --version`; both shapes are measured (cycle 10714).
#
#  v2 also needs the fleet session model declared explicitly: its catalog does
#  not contain it ("Model unavailable" otherwise), so a
#  `provider.openrouter.models.<bare>` block plus the `model` key are written
#  (resolved via fleet_lib.models — the same plumbing the gateway uses), only
#  when absent. The env-key credential and the per-repo session identity are
#  identical across versions (measured: no OPENCODE_SESSION_ID reaches MCP
#  children on either).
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
#     install-opencode-mcp.sh --remove   # remove the fleet servers (plan X2):
#        the fleet entries (mcp_surface_all_names; v1 `mcp.<name>` and v2
#        `mcp.servers.<name>`) leave opencode.json whenever it exists — backup
#        first, the user's own servers stay. No CLI step. Absent → exit 0.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=mcp-surface.inc.sh
. "${HERE}/mcp-surface.inc.sh"

usage() { echo "Usage: $(basename "$0") [--check|--verify|--remove]"; }
MODE="add"
case "${1:-}" in
  "")        ;;
  --check)   MODE="check" ;;
  --verify)  MODE="verify" ;;   # = --check (read-only) but exit 1 when unwired; --check exits 0
  --remove)  MODE="remove" ;;
  --help|-h) sed -n '2,34p' "$0"; exit 0 ;;
  *) echo "install-opencode-mcp: unknown option: $1" >&2; usage >&2; exit 2 ;;
esac
if [[ $# -gt 1 ]]; then
  echo "install-opencode-mcp: unexpected argument: $2" >&2; usage >&2; exit 2
fi
if [[ "${MODE}" == "remove" ]]; then
  mcp_remove_file_entries opencode "${OPENCODE_CONFIG:-${HOME}/.config/opencode/opencode.json}" || exit 1
  exit 0
fi

OS="$(host_os)"
OPENCODE_BIN="$(resolve_cli opencode || true)"
# opencode's official installer puts the binary in ~/.opencode/bin and does NOT
# add it to PATH — on a Linux host (the fleet majority) `command -v opencode`
# may be empty while the harness IS present, and resolve_cli (shared
# mcp-surface.inc.sh) does not know that path. Fall back to it HERE, scoped to
# this installer; the shared candidate list stays untouched for every adapter.
if [[ -z "${OPENCODE_BIN}" && -x "${HOME}/.opencode/bin/opencode" ]]; then
  OPENCODE_BIN="${HOME}/.opencode/bin/opencode"
fi
if [[ -z "${OPENCODE_BIN}" ]]; then
  echo "opencode: not found on PATH or in the usual install locations (${OS}) — nothing to wire, not a fault."
  exit 0
fi

# ── Version detection: the config shape branches on the major (1 vs 2). ──────
# v1.15.10 prints "1.15.10"; v2.4.1 prints "opencode v2.4.1" — strip any
# leading non-digit text before taking the major.
OPENCODE_VERSION="$("${OPENCODE_BIN}" --version 2>/dev/null | head -1 || true)"
OPENCODE_MAJOR="$(printf '%s\n' "${OPENCODE_VERSION}" | sed -E 's/^[^0-9]*([0-9]+).*/\1/')"
case "${OPENCODE_MAJOR}" in
  1|2) ;;
  *) OPENCODE_MAJOR="1" ;;   # unparseable version -> treat as v1 (known-good shape)
esac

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
mkdir -p "$(dirname "${OPENCODE_CONFIG}")"   # fresh hosts may lack the dir yet

# Identity: the per-host agent name (see AGENTS.md rule 21 — host-derived, never
# guessed). Mirrors install-pi-mcp.sh's derivation from agent.env.
DEFAULT_AGENT=""
if [[ -f "${HOME}/.steadfaste-fleet/agent.env" ]]; then
  DEFAULT_AGENT="$(grep -E '^AGENT_NAME=' "${HOME}/.steadfaste-fleet/agent.env" 2>/dev/null | head -1 | cut -d= -f2- || true)"
fi
AGENT_NAME="${AGENT_NAME:-${DEFAULT_AGENT:-}}"

# The dir that carries fleet_lib (for the v2 model block): the deployed scripts
# dir, else the repo's ops/scripts.
FLEET_SCRIPTS_DIR=""
if [[ -d "${HOME}/.steadfaste-fleet/scripts/fleet_lib" ]]; then
  FLEET_SCRIPTS_DIR="${HOME}/.steadfaste-fleet/scripts"
elif [[ -d "${REPO_ROOT}/ops/scripts/fleet_lib" ]]; then
  FLEET_SCRIPTS_DIR="${REPO_ROOT}/ops/scripts"
fi

echo "opencode: ${OPENCODE_BIN} (v${OPENCODE_VERSION:-?}, major ${OPENCODE_MAJOR})"
echo "opencode config: ${OPENCODE_CONFIG}"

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

# Governance servers (the SAME shared loop-gov-mcp.py pi uses): a fleet harness
# needs the interactive governance ritual (begin_change/end_change/session_identity),
# not just the memory/session tools. Both roles, one server file, extra --role args,
# from the one definition: mcp_governance_lines in mcp-surface.inc.sh.
while IFS=$'\t' read -r name gov_script src extra; do
  [[ -z "${name}" ]] && continue
  script="$(mcp_surface_resolve "${gov_script}" "${src}" "${REPO_ROOT}")"
  if [[ -z "${script}" ]]; then
    echo "  ✗ ${name}: loop-gov-mcp.py not found (${gov_script} / ${src})"
    exit 1
  fi
  SURFACE_LINES="${SURFACE_LINES}${name}"$'\t'"${script}"$'\t'"${extra}"$'\n'
done <<EOF
$(mcp_governance_lines)
EOF

if [[ -z "${SURFACE_LINES}" ]]; then
  echo "  (empty MCP surface — nothing to register)"
  exit 0
fi

if [[ "$MODE" == "check" || "$MODE" == "verify" ]]; then
  _oc_rc=0
  if SURFACE_LINES="${SURFACE_LINES}" OPENCODE_CONFIG="${OPENCODE_CONFIG}" \
    PY="${PY}" OPENCODE_MAJOR="${OPENCODE_MAJOR}" "$PY" - <<'PY'
import json, os, sys
path = os.path.expanduser(os.environ["OPENCODE_CONFIG"])
rows = [ln.split("\t") for ln in os.environ["SURFACE_LINES"].splitlines() if ln]
py = os.environ["PY"]
major = os.environ.get("OPENCODE_MAJOR", "1")
if not os.path.isfile(path):
    print(f"  (no config at {path} — opencode present but UNWIRED)")
    sys.exit(0)
try:
    data = json.load(open(path))
except Exception as exc:
    print(f"  ✗ cannot parse {path}: {exc} (JSONC? convert to plain JSON then re-run)")
    sys.exit(1)
mcp = data.get("mcp") or {}
if major == "2":
    mcp = mcp.get("servers") or {}
ok = True
for parts in rows:
    name, script = parts[0], parts[1]
    args = parts[2].split() if len(parts) > 2 else []
    want = {"type": "local", "command": [py, script] + args}
    if major == "1":
        want["enabled"] = True
    elif major == "2":
        want["protocol"] = "legacy"
    entry = mcp.get(name)
    if isinstance(entry, dict) and {k: entry.get(k) for k in want} == want:
        print(f"  ✓ {name}: wired ({script} {' '.join(args)})")
    else:
        ok = False
        print(f"  ✗ {name}: NOT wired (expected mcp.{'servers.' if major=='2' else ''}{name} -> {want})")
if major == "2" and ok:
    model = (data.get("provider") or {}).get("openrouter", {}).get("models")
    if not model:
        print("  ⚠ opencode v2: provider.openrouter.models block missing — the fleet model will not resolve")
        ok = False
print("STATUS:", "wired" if ok else "unwired")
sys.exit(0 if ok else 1)
PY
  then :; else _oc_rc=$?; fi
  # --check keeps its contract ("report state, change nothing", exit 0 — a caller
  # running it under set -e must not abort); only --verify turns unwired into 1.
  if [[ "$MODE" == "check" ]]; then
    exit 0
  fi
  exit "$_oc_rc"
fi

# ── Write half: idempotent, byte-preserving JSON projection ─────────────────
if [[ -f "${OPENCODE_CONFIG}" ]]; then
  BACKUP="${OPENCODE_CONFIG}.bak-$(date +%Y%m%dT%H%M%S)"
  cp -p "${OPENCODE_CONFIG}" "${BACKUP}"
  echo "backup: ${BACKUP}"
fi

SURFACE_LINES="${SURFACE_LINES}" OPENCODE_CONFIG="${OPENCODE_CONFIG}" \
  PY="${PY}" AGENT_NAME="${AGENT_NAME}" OPENCODE_MAJOR="${OPENCODE_MAJOR}" \
  FLEET_SCRIPTS_DIR="${FLEET_SCRIPTS_DIR}" "$PY" - <<'PY'
import json, os, sys
path = os.path.expanduser(os.environ["OPENCODE_CONFIG"])
rows = [ln.split("\t") for ln in os.environ["SURFACE_LINES"].splitlines() if ln]
py = os.environ["PY"]
agent = os.environ.get("AGENT_NAME", "")
major = os.environ.get("OPENCODE_MAJOR", "1")

data = {}
if os.path.isfile(path):
    try:
        data = json.load(open(path))
    except Exception as exc:
        print(f"  ✗ cannot parse {path}: {exc} (JSONC? convert to plain JSON then re-run; backup preserved)")
        sys.exit(1)
data.setdefault("$schema", "https://opencode.ai/config.json")

if os.environ.get("FLEET_SCRIPTS_DIR"):
    sys.path.insert(0, os.environ["FLEET_SCRIPTS_DIR"])
from fleet_lib.context_budget import set_opencode_compaction_default
try:
    set_opencode_compaction_default(data, major=major)
except ValueError as exc:
    print(f"  ✗ {exc}")
    sys.exit(1)

if major == "2":
    # v2 shape: mcp.servers.<name>, no `enabled` key; plus the fleet model must
    # be declared (its catalog lacks it) and the model key set when absent.
    mcp = data.setdefault("mcp", {}).setdefault("servers", {})
    try:
        from fleet_lib.models import resolve_session_target
        t = resolve_session_target()
        bare = t.get("model") or ""
        prov = t.get("provider") or ""
        if ":" in bare and "/" in bare.split(":", 1)[1]:
            bare = bare.split(":", 1)[1]
        if bare:
            block = data.setdefault("provider", {}).setdefault("openrouter", {})
            block.setdefault("models", {}).setdefault(bare, {"name": bare})
            model_id = f"{prov}/{bare}" if prov and not bare.startswith(prov + "/") else bare
            data.setdefault("model", model_id)
    except Exception as exc:  # best-effort: the MCP wiring is the core
        print(f"  ⚠ could not resolve the fleet model for the v2 provider block ({type(exc).__name__})")
else:
    mcp = data.setdefault("mcp", {})

changed = []
for parts in rows:
    name, script = parts[0], parts[1]
    args = parts[2].split() if len(parts) > 2 else []
    entry = {"type": "local", "command": [py, script] + args}
    if major == "1":
        entry["enabled"] = True
    elif major == "2":
        # opencode >= 2.4.3 requires the MCP protocol the server speaks; the
        # fleet servers serve the 2026-07-28 protocol and reject the default
        # handshake ("Set \"protocol\" ... to \"legacy\""). Measured 2026-12-01
        # on v2.4.3 — absent on the 2.4.1 shape this installer first measured.
        entry["protocol"] = "legacy"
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
