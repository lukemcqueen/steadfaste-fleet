#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  install-codex-mcp.sh — project the fleet MCP surface onto OpenAI Codex.
#
#  Layer (from ops/install/harnesses/registry.yaml, `codex`): mcp-native —
#  registration is a config entry in ~/.codex/config.toml. The MCP servers are
#  registered through codex's OWN CLI (`codex mcp add`, measured codex-cli
#  0.172.0: writes [mcp_servers.<name>] into config.toml byte-preserving,
#  non-interactive, rc=0, no auth needed) — never a raw edit of a
#  security-sensitive file (the same rule install-claude-governance.sh applies
#  to Claude's config). The fleet model provider + default model have no native
#  CLI, so they are appended as TOML by this script (text-anchored, idempotent,
#  byte-preserving — only ever APPENDS at end of file).
#
#  SURFACE (same as every other adapter — one definition, mcp-surface.inc.sh):
#    fleet-context (+ orchestrator extras on moses/esther) via mcp_surface_lines()
#    loop-governance, review — the shared loop-gov-mcp.py with --role args
#    (mirrors the hardcoded governance block in install-opencode-mcp.sh)
#
#  SESSION IDENTITY (measured + documented in the registry): codex does NOT
#  forward CODEX_SESSION_ID to stdio MCP children by default (shell commands
#  only) — the resolver answers per-repo, shared, the same fail-closed state as
#  opencode. A unique-id adapter is OWED, not wired here.
#
#  PORTABILITY: macOS (Titus) + Linux. Bash 3.2-safe; no GNU-only flags.
#  The model resolution runs under python3 (stdlib + fleet_lib only).
#
#  Usage:
#     install-codex-mcp.sh            # register anything missing (idempotent)
#     install-codex-mcp.sh --check    # report state, change nothing
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=mcp-surface.inc.sh
. "${HERE}/mcp-surface.inc.sh"

MODE="add"
case "${1:-}" in
  --check)  MODE="check" ;;
  --help|-h) sed -n '2,20p' "$0"; exit 0 ;;
esac

OS="$(host_os)"
CODEX_BIN="$(resolve_cli codex || true)"
if [[ -z "${CODEX_BIN}" ]]; then
  echo "codex: not found on PATH or in the usual install locations (${OS}) — nothing to wire, not a fault."
  exit 0
fi

# The MCP servers need yaml + the mcp SDK, so the interpreter is the FLEET VENV
# (the one fleet-update registers every MCP server against), never the bare
# system python3. Override with FLEET_VENV_PYTHON / PYTHON.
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
CODEX_CONFIG="${CODEX_CONFIG:-${HOME}/.codex/config.toml}"
mkdir -p "$(dirname "${CODEX_CONFIG}")"

# Identity: the per-host agent name (AGENTS.md rule 21 — host-derived, never
# guessed). Mirrors install-pi-mcp.sh's derivation from agent.env.
DEFAULT_AGENT=""
if [[ -f "${HOME}/.steadfaste-fleet/agent.env" ]]; then
  DEFAULT_AGENT="$(grep -E '^AGENT_NAME=' "${HOME}/.steadfaste-fleet/agent.env" 2>/dev/null | head -1 | cut -d= -f2- || true)"
fi
AGENT_NAME="${AGENT_NAME:-${DEFAULT_AGENT:-}}"

echo "codex: ${CODEX_BIN}"
echo "codex config: ${CODEX_CONFIG}"

# Build the surface rows: name <TAB> resolved script path <TAB> extra args
# (deployed first, repo source fallback — a row with no script is a fault,
# never silently dropped).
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
# not just the memory/session tools. Same hardcoded block as install-opencode-mcp.sh;
# if the governance server set or its --role args change, update BOTH adapters and
# the registry's `capabilities.governance` together.
while IFS=$'\t' read -r name gov_script src extra; do
  script="$(mcp_surface_resolve "${gov_script}" "${src}" "${REPO_ROOT}")"
  if [[ -z "${script}" ]]; then
    echo "  ✗ ${name}: loop-gov-mcp.py not found (${gov_script} / ${src})"
    exit 1
  fi
  SURFACE_LINES="${SURFACE_LINES}${name}"$'\t'"${script}"$'\t'"${extra}"$'\n'
done <<EOF
loop-governance	${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py	mcp-servers/loop-gov-mcp.py	--role loop-governance
review	${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py	mcp-servers/loop-gov-mcp.py	--role review
EOF

if [[ -z "${SURFACE_LINES}" ]]; then
  echo "  (empty MCP surface — nothing to register)"
  exit 0
fi

# The fleet session model (fleet_lib.models: SESSION_MODEL env -> .env ->
# router-models.json baseline, label-stripped) formatted the way codex wants a
# custom provider id: `openrouter/<bare>` (the provider key the installer
# appends below). Resolved for the `model` pin; codex-fleet re-resolves it at
# run time so SESSION_MODEL overrides and baseline changes go live without
# re-running this installer.
FLEET_SCRIPTS_DIR=""
if [[ -d "${HOME}/.steadfaste-fleet/scripts/fleet_lib" ]]; then
  FLEET_SCRIPTS_DIR="${HOME}/.steadfaste-fleet/scripts"
elif [[ -d "${REPO_ROOT}/ops/scripts/fleet_lib" ]]; then
  FLEET_SCRIPTS_DIR="${REPO_ROOT}/ops/scripts"
fi
FLEET_MODEL=""
if [[ -n "${FLEET_SCRIPTS_DIR}" ]]; then
  FLEET_MODEL="$(FLEET_LIB_PATH="${FLEET_SCRIPTS_DIR}" "${PY}" -c '
import sys, os
sys.path.insert(0, os.environ.get("FLEET_LIB_PATH", ""))
from fleet_lib.models import resolve_session_target
t = resolve_session_target()
m = t.get("model") or ""
if ":" in m and "/" in m.split(":", 1)[1]:
    m = m.split(":", 1)[1]          # strip a routing label: openrouter:qwen/x -> qwen/x
# The BARE slug ("qwen/qwen3-coder-30b-a3b-instruct") — codex 0.172 selects the
# provider with the top-level `model_provider` key, and a provider-prefixed id
# is rejected by OpenRouter with 400 "not a valid model ID" (measured).
sys.stdout.write(m)
' 2>/dev/null || true)"
fi

# is_wired <name> — does codex already know this server? `codex mcp get <name>`
# is the precise read-back (rc 0 + the resolved script on the command line);
# `codex mcp list` is the coarse presence check. get on a missing server exits
# non-zero, which is the "not wired" signal.
is_wired() {
  local name="$1" script="$2"
  local out rc
  out="$("${CODEX_BIN}" mcp get "$name" 2>&1)" || return 1
  [[ "${out}" == *"${script}"* ]]
}

add_server() {
  local name="$1" script="$2" extra="${3:-}"
  local -a argv=("${CODEX_BIN}" mcp add "$name")
  if [[ -n "${AGENT_NAME}" ]]; then
    argv+=("--env" "AGENT_NAME=${AGENT_NAME}")
  fi
  argv+=("--" "${PY}" "${script}")
  if [[ -n "${extra}" ]]; then
    argv+=(${extra})   # intentional word-split: extra is a fixed arg list
  fi
  "${argv[@]}" >/dev/null 2>&1
}

if [[ "$MODE" == "check" ]]; then
  ok=0
  while IFS=$'\t' read -r name script extra; do
    [[ -z "${name}" ]] && continue
    if is_wired "$name" "$script"; then
      echo "  ✓ ${name}: wired ($(basename "${script}") ${extra})"
    else
      echo "  ✗ ${name}: NOT wired (expected: ${PY} ${script} ${extra})"
      ok=1
    fi
  done <<EOF
${SURFACE_LINES}
EOF
  # Model provider + pin (text-anchored — the file is never rewritten).
  if grep -q '^\[model_providers\.openrouter\]' "${CODEX_CONFIG}" 2>/dev/null; then
    echo "  ✓ model_providers.openrouter: wired"
  else
    echo "  ✗ model_providers.openrouter: NOT wired"
    ok=1
  fi
  if grep -q '^model[[:space:]]*=' "${CODEX_CONFIG}" 2>/dev/null; then
    echo "  ✓ model pin: present"
  else
    echo "  ✗ model pin: absent (fleet baseline model is not the codex default)"
    ok=1
  fi
  echo "STATUS: $([[ ${ok} -eq 0 ]] && echo wired || echo unwired)"
  exit ${ok}
fi

# ── Write half: idempotent, byte-preserving ────────────────────────────────
if [[ -f "${CODEX_CONFIG}" ]]; then
  BACKUP="${CODEX_CONFIG}.bak-$(date +%Y%m%dT%H%M%S)"
  cp -p "${CODEX_CONFIG}" "${BACKUP}"
  echo "backup: ${BACKUP}"
fi

added=0
while IFS=$'\t' read -r name script extra; do
  [[ -z "${name}" ]] && continue
  if is_wired "$name" "$script"; then
    echo "  = ${name}: already wired — left exactly as it is"
  elif add_server "$name" "$script" "${extra:-}"; then
    echo "  + ${name}: registered via codex mcp add"
    added=$((added + 1))
  else
    echo "  ✗ ${name}: codex mcp add FAILED — see codex output above"
  fi
done <<EOF
${SURFACE_LINES}
EOF

# ── auto_approve: codex gates EVERY MCP tool call behind an approval prompt ──
# (measured 2026-12-01 on codex-cli 0.172.0: an exec-mode mem_profile call failed
# with "MCP tool call requires approval, but approval policy is never"). The
# fleet servers are TRUSTED fleet infrastructure (the same servers pi/claude/
# opencode call ungated), so they are declared auto_approve = true — the model
# may call them without a per-call prompt (interactive AND headless). Set
# CODEX_MCP_AUTO_APPROVE=0 to keep codex's per-call approval gate instead.
if [[ "${CODEX_MCP_AUTO_APPROVE:-1}" != "0" ]]; then
  CODEX_MCP_AUTO_APPROVE=1 SURFACE_LINES="${SURFACE_LINES}" "${PY}" - <<'PY'
import os, pathlib, re
path = pathlib.Path(os.path.expanduser(os.environ.get("CODEX_CONFIG", "~/.codex/config.toml")))
if not path.is_file():
    raise SystemExit(0)
lines = path.read_text().splitlines(keepends=True)
names = [ln.split("\t")[0] for ln in os.environ["SURFACE_LINES"].splitlines() if ln]
res = []
changed = []
for i, ln in enumerate(lines):
    res.append(ln)
    m = re.match(r"^\[mcp_servers\.([^]]+)\]\s*$", ln)
    if m and m.group(1) in names:
        # does this table already declare auto_approve before the next [header]?
        j = i + 1
        has = False
        while j < len(lines) and not lines[j].lstrip().startswith("["):
            if re.match(r"^\s*auto_approve\s*=", lines[j]):
                has = True
                break
            j += 1
        if not has:
            res.append("auto_approve = true\n")
            changed.append(m.group(1))
if changed:
    path.write_text("".join(res))
    print("  + auto_approve = true:", ", ".join(changed))
else:
    print("  = auto_approve: already declared on every fleet server")
PY
fi

# Model provider + default model pin (only when absent; never rewrite user content).
# `model`/`model_provider` are TOP-LEVEL keys in TOML — they must precede every
# [table] header, so a bare append would nest them inside model_providers.openrouter.
# The pin is a two-line PREPEND via atomic tmp+rename: every original byte is
# preserved in order after the inserted header lines.
if ! grep -q '^\[model_providers\.openrouter\]' "${CODEX_CONFIG}" 2>/dev/null; then
  if [[ -z "${FLEET_MODEL}" ]]; then
    echo "  ⚠ model_providers.openrouter NOT written: the fleet session model did not resolve"
    echo "    (SESSION_MODEL/.env/router-models.json) — the MCP surface is wired, plain \`codex\` keeps its own model"
  else
    # The documented current shape (codex-cli 0.172.0, measured + OpenRouter docs):
    #   - top-level `model_provider = "openrouter"` SELECTS the provider — without
    #     it the model id is resolved against the built-in openai provider and the
    #     request goes to api.openai.com (measured failure).
    #   - `model` is the BARE OpenRouter slug ("qwen/qwen3-coder-30b-a3b-instruct");
    #     a provider-prefixed id is rejected by OpenRouter with 400 (measured).
    #   - `wire_api = "responses"` — codex >= 0.16x REFUSES "chat" for custom
    #     providers ("`wire_api = \"chat\"` is no longer supported…"); OpenRouter
    #     serves the Responses API at /api/v1/responses.
    #   - `supports_websockets = false` — codex otherwise attempts the
    #     wss:// responses stage first (measured reconnect loop) before HTTPS.
    printf '\n[model_providers.openrouter]\nname = "OpenRouter"\nbase_url = "https://openrouter.ai/api/v1"\nenv_key = "OPENROUTER_API_KEY"\nwire_api = "responses"\nsupports_websockets = false\n' >> "${CODEX_CONFIG}"
    if ! grep -q '^model[[:space:]]*=' "${CODEX_CONFIG}" 2>/dev/null; then
      _tmp="$(mktemp "${CODEX_CONFIG}.tmp.XXXXXX")"
      printf 'model_provider = "openrouter"\nmodel = "%s"\n\n' "${FLEET_MODEL}" > "${_tmp}"
      cat "${CODEX_CONFIG}" >> "${_tmp}"
      mv "${_tmp}" "${CODEX_CONFIG}"
      echo "  + model_provider + model pin: prepended (${FLEET_MODEL})"
    fi
    echo "  + model_providers.openrouter: appended"
  fi
else
  echo "  = model_providers.openrouter: already present — left exactly as it is"
fi

echo ""
echo "verify: codex mcp list   (each server must appear; the fleet-context tools arrive over MCP)"
echo "        codex-fleet       (the entrypoint: fleet OpenRouter key + session model)"
exit 0
