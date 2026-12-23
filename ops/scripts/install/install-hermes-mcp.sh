#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  install-hermes-mcp.sh — project the fleet MCP surface onto Hermes.
#
#  WHY. The harness registry declares hermes as `layer: mcp`, but it carried no
#  register script, so Hermes never got `fleet-context`: memory reached the host
#  only through the in-process plugin, and any host where the plugin was absent
#  had NO memory path while nothing reported it. Pi was wired (install-pi-mcp.sh)
#  and Hermes was not — "harness present but unwired" was a silence nobody read.
#
#  This is the ADAPTER half of the one-implementation pattern: the semantics live
#  in ops/services/mycortex-mem/context_tools.py, and the surface is defined once
#  in mcp-surface.inc.sh. This script only projects it through the harness's OWN
#  api (`hermes mcp add`). It writes ~/.hermes/config.yaml directly ONLY for
#  --remove without a CLI — that file is security-sensitive and the harness owns
#  its own lifecycle.
#
#  PORTABILITY: macOS (Titus) + Linux. Bash 3.2-safe; no GNU-only flags.
#
#  Usage:
#     install-hermes-mcp.sh            # register anything missing (idempotent)
#     install-hermes-mcp.sh --check    # report state, change nothing
#     install-hermes-mcp.sh --verify   # exit 1 if anything required is missing
#     install-hermes-mcp.sh --remove   # remove the fleet servers + Hermes crons (plan X2)
#
#  --remove: `hermes mcp remove` per registered fleet name (mcp_surface_all_names)
#  when the hermes CLI resolves (a failed list or removal → exit 1); without a CLI
#  the fleet entries are deleted from ~/.hermes/config.yaml directly (the one
#  case this adapter edits that file). The fleet's Hermes cron entries leave
#  ~/.hermes/cron/jobs.json via install-crons.sh --uninstall, which edits the file
#  directly when there is no CLI (X3). Hermes absent → exit 0.
#
#  Install/refresh run only when harness_allowed(hermes) AND the hermes CLI
#  resolves (addendum M3(i)). Besides the shared surface (mcp-surface.inc.sh) the
#  adapter owns the governance registrations every Hermes agent needs — tasks,
#  loop-governance and review, from the DEPLOYED copies only — which
#  fleet-update.sh's core used to make itself (M3(ii)).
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
  --verify)  MODE="verify" ;;
  --remove)  MODE="remove" ;;
  --help|-h) sed -n '2,30p' "$0"; exit 0 ;;
  *) echo "install-hermes-mcp: unknown option: $1" >&2; usage >&2; exit 2 ;;
esac
if [[ $# -gt 1 ]]; then
  echo "install-hermes-mcp: unexpected argument: $2" >&2; usage >&2; exit 2
fi

OS="$(host_os)"

# ── --remove (plan X2, addendum M3(i)) ───────────────────────────────────────
# Ungated. With a hermes CLI (fleet_cli — the same resolver as the install gate
# and the doctor): `hermes mcp list`, then `hermes mcp remove` per registered
# fleet name; a failed list or a failed removal → exit 1. WITHOUT a CLI it does
# not shell out: the fleet entries leave ~/.hermes/config.yaml directly —
# realpath (a symlinked config stays a link), a text-preserving edit verified by
# re-parsing, atomic rewrite, mode kept, backup only when the file changes.
_hermes_yaml_python() {
  local lib py
  for lib in "${HERE}/../lib/python-with-module.sh" "${HERE}/lib/python-with-module.sh"; do
    if [[ -f "$lib" ]]; then
      py="$(bash "$lib" --print yaml 2>/dev/null || true)"
      [[ -n "$py" ]] && { printf '%s\n' "$py"; return 0; }
    fi
  done
  py="$(resolve_python || true)"
  if [[ -n "$py" ]] && env -u PYTHONPATH -u PYTHONHOME "$py" -c 'import yaml' >/dev/null 2>&1 </dev/null; then
    printf '%s\n' "$py"; return 0
  fi
  return 1
}

hermes_config_remove_entries() {
  local cfg="${HERMES_HOME:-${HOME}/.hermes}/config.yaml" py
  [[ -f "$cfg" ]] || { echo "  (no ${cfg} — no Hermes MCP entries to remove)"; return 0; }
  py="$(_hermes_yaml_python)" || {
    echo "ERROR: no python3 that imports yaml — cannot edit ${cfg} safely; nothing removed" >&2
    return 1
  }
  # The names are read on their own line: a heredoc on a line that also opens $( ) is the
  # shape tests/test_shell_portability.py refuses (bash 3.2).
  local names
  names="$(mcp_surface_all_names | tr '\n' ' ')"
  "$py" - "$cfg" "$names" <<'PY'
import os, re, shutil, sys, time
import yaml
path, names = sys.argv[1], set(sys.argv[2].split())
real = os.path.realpath(path)
with open(real) as fh:
    text = fh.read()
try:
    data = yaml.safe_load(text)
except yaml.YAMLError as exc:
    print(f"ERROR: cannot parse {path}: {exc} — left untouched", file=sys.stderr)
    sys.exit(1)
servers = data.get("mcp_servers") if isinstance(data, dict) else None
ours = sorted(set(servers) & names) if isinstance(servers, dict) else []
if not ours:
    print(f"  {path}: no fleet MCP entries")
    sys.exit(0)

lines = text.splitlines(keepends=True)
def indent(l):
    return len(l) - len(l.lstrip(" "))
def is_code(l):
    s = l.strip()
    return bool(s) and not s.startswith("#")
head = next((i for i, l in enumerate(lines) if re.match(r"^mcp_servers:\s*(#.*)?$", l.rstrip("\n"))), None)
if head is None:
    print(f"ERROR: {path}: mcp_servers is not a block mapping — remove {', '.join(ours)} "
          "with the hermes CLI (`fleet uninstall hermes` with hermes on PATH)", file=sys.stderr)
    sys.exit(1)
end = head + 1
while end < len(lines) and not (is_code(lines[end]) and indent(lines[end]) == 0):
    end += 1
body = [i for i in range(head + 1, end) if is_code(lines[i])]
child = indent(lines[body[0]]) if body else 0
drop = set()
i = head + 1
while i < end:
    l = lines[i]
    m = re.match(r"^\s*(['\"]?)([^'\":#\s][^'\":]*)\1\s*:(\s|$)", l)
    if is_code(l) and indent(l) == child and m and m.group(2).strip() in names:
        j = i + 1
        while j < end and not (is_code(lines[j]) and indent(lines[j]) <= child):
            j += 1
        drop.update(range(i, j))
        i = j
        continue
    i += 1
new = [l for k, l in enumerate(lines) if k not in drop]
left = [k for k in range(head + 1, end) if k not in drop and is_code(lines[k])]
if not left:
    new[head] = "mcp_servers: {}\n"
new_text = "".join(new)
expected = dict(data)
expected["mcp_servers"] = {k: v for k, v in servers.items() if k not in names}
try:
    ok = yaml.safe_load(new_text) == expected
except yaml.YAMLError:
    ok = False
if not ok:
    print(f"ERROR: {path}: could not remove {', '.join(ours)} without changing anything else — "
          "left untouched; remove them with the hermes CLI", file=sys.stderr)
    sys.exit(1)
mode = os.stat(real).st_mode & 0o7777
backup = f"{real}.bak-fleet-remove-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}-{time.time_ns() % 10**9:09d}"
with open(real, "rb") as src, os.fdopen(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as dst:
    shutil.copyfileobj(src, dst)
tmp = f"{real}.tmp.{os.getpid()}"
with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w") as fh:
    fh.write(new_text)
os.chmod(tmp, mode)
os.replace(tmp, real)
print(f"  {path}: removed {', '.join(ours)} (backup {backup})")
PY
}

if [[ "${MODE}" == "remove" ]]; then
  _rm_failed=0
  HERMES_BIN="$(resolve_cli hermes || true)"
  if [[ -n "${HERMES_BIN}" ]]; then
    if ! _listed="$("${HERMES_BIN}" mcp list </dev/null 2>/dev/null)"; then
      echo "ERROR: '${HERMES_BIN} mcp list' failed — cannot tell which fleet servers are registered" >&2
      _rm_failed=1
    else
      for name in $(mcp_surface_all_names); do
        if printf '%s\n' "${_listed}" | grep -Eq "^[[:space:]]*${name}[[:space:]]"; then
          if printf 'y\n' | "${HERMES_BIN}" mcp remove "${name}" >/dev/null 2>&1; then
            echo "  - ${name}: removed (hermes mcp remove)"
          else
            echo "  ✗ ${name}: hermes mcp remove FAILED" >&2
            _rm_failed=1
          fi
        fi
      done
    fi
  else
    echo "hermes: CLI not found — removing the fleet's MCP entries from Hermes's config file directly"
    hermes_config_remove_entries || _rm_failed=1
  fi
  _crons=""
  for _c in "${HERE}/../install-crons.sh" "${HERE}/install-crons.sh"; do
    if [[ -f "$_c" ]]; then _crons="$_c"; break; fi
  done
  if [[ -n "$_crons" ]]; then
    bash "$_crons" --uninstall </dev/null || _rm_failed=1
  else
    echo "hermes: install-crons.sh not found next to this installer — Hermes crons NOT removed" >&2
    _rm_failed=1
  fi
  exit "${_rm_failed}"
fi

# ── Presence gate: a host without the harness is not a fault ──────────────────
HERMES_BIN="$(resolve_cli hermes || true)"
if [[ -z "${HERMES_BIN}" ]]; then
  echo "hermes: not found on PATH or in the usual install locations (${OS}) — nothing to wire, not a fault."
  exit 0
fi
# Install/refresh also need harness_allowed(hermes): an opted-out host
# (`fleet uninstall hermes`) is never re-wired here. Read-only modes still report.
if [[ "${MODE}" == "add" && -n "$(type -t fleet_harness_allowed 2>/dev/null)" ]] && \
   ! fleet_harness_allowed hermes; then
  echo "hermes: not allowed on this host (opted out, or absent from the registry) — nothing wired; \`fleet install hermes\` re-enables it."
  exit 0
fi

# The FLEET venv is the canonical interpreter for every fleet MCP server — it is
# what agent-bus/tasks/executor/review/loop-governance are all registered with.
# Passing a generic python3 to `hermes mcp add` made it substitute ITS OWN managed
# venv (~/.hermes/installs/<hash>/.../venv), coupling a fleet component to the
# harness's install. Prefer the fleet venv; fall back to a host python3.
PY="${FLEET_PYTHON:-${HOME}/.steadfaste-fleet/venv/bin/python3}"
if [[ ! -x "${PY}" ]]; then
  PY="$(resolve_python || true)"
fi
if [[ -z "${PY}" ]]; then
  echo "ERROR: no python3 found on this host (${OS}). Set PYTHON=/path/to/python3 and re-run." >&2
  exit 1
fi

REPO_ROOT="$(mcp_surface_repo_root)"

# ── Parse the live `hermes mcp list` into registered server names ─────────────
# Used by the add-loop membership check and the post-add re-check, so the two
# can never disagree about what "registered" means. Names are indented two
# spaces by the CLI, so leading whitespace is stripped here (a bare `grep -q
# "^name "` can never match). FAILS LOUD: an unreadable `hermes mcp list` (nonzero
# exit or timeout) exits 2 and, under `set -euo pipefail`, aborts the installer with
# a named error instead of reading "nothing is registered" — the old
# `except Exception: sys.exit(0)` turned a broken list into "nothing stale to clean"
# AND "everything missing, re-add all", which is exactly the false-green this
# installer was producing on ailing hosts.
mcp_registered_names() {
  "${PY}" - "${HERMES_BIN}" <<'PY'
import re, subprocess, sys
cli = sys.argv[1]
try:
    res = subprocess.run([cli, "mcp", "list"], capture_output=True, text=True, timeout=90)
except Exception as exc:
    sys.stderr.write(f"  ✗ ERROR: 'hermes mcp list' failed to run: {exc}\n")
    sys.exit(2)
if res.returncode != 0:
    sys.stderr.write(f"  ✗ ERROR: 'hermes mcp list' exited {res.returncode}: {res.stderr.strip()}\n")
    sys.exit(2)
for line in res.stdout.splitlines():
    m = re.match(r"\s*([A-Za-z0-9_.:-]+)\s+\S", line)
    if m and m.group(1) not in ("Name", "MCP"):
        print(m.group(1))
PY
}

# No orchestrator-only servers (operator decision 2026-12-09, cycle 12357): the surface
# is the same on every host, so the old cleanup that removed agent-bus/executor from
# non-orchestrator hosts on every deploy is gone — it would undo the registration below.
# Nothing registered by an older installer is removed by this one.

# ── What is already registered? (one parse, reused per row) ──────────────────
registered_names="$(mcp_registered_names)"

has_name() {
  printf '%s\n' "${registered_names}" | grep -qx -- "$1"
}

added=0; skipped=0; failed=0; missing=0; unregistered=0

# The rows this adapter registers: mcp_surface_rows (mcp-surface.inc.sh) — the
# shared surface plus the governance servers every Hermes agent needs to open a
# lock (begin_change), which fleet-update.sh's core used to register itself
# (addendum M3(ii)). tasks / loop-governance / review run the DEPLOYED copy only,
# never the user-writable repo working tree (P1-A: measured 2026-11-23, a `tasks`
# registration at <repo>/mcp-servers/task-mcp.py served stale, pre-scoping task
# queries); the rest fall back to the repo source as every adapter does.

# A `tasks` registration still pointing at a repo working tree is repointed at the
# deployed copy: "already registered" is not "registered at the right path".
tasks_on_working_tree() {
  grep -q "/mcp-servers/task-mcp.py" "${HERMES_HOME:-${HOME}/.hermes}/config.yaml" 2>/dev/null
}

while IFS=$'\t' read -r name deployed src extra; do
  [[ -z "${name}" ]] && continue
  [[ "${extra}" == "-" ]] && extra=""
  case "${name}" in
    tasks|loop-governance|review) script="$(mcp_surface_resolve "${deployed}" "" "")" ;;
    *) script="$(mcp_surface_resolve "${deployed}" "${src}" "${REPO_ROOT}")" ;;
  esac

  if [[ "${name}" == "tasks" && -n "${script}" && "${MODE}" == "add" ]] && has_name tasks && tasks_on_working_tree; then
    echo "  ~ tasks: registered at the repo WORKING TREE — repointing at ${script}"
    if printf 'y\n' | "${HERMES_BIN}" mcp remove tasks >/dev/null 2>&1; then
      registered_names="$(printf '%s\n' "${registered_names}" | grep -vx tasks || true)"
    else
      echo "  ✗ tasks: could not remove the stale working-tree registration" >&2
      failed=$((failed + 1))
      continue
    fi
  fi

  if [[ -z "${script}" ]]; then
    echo "  ✗ ${name}: no script at ${deployed//\$\\{HOME\\}/${HOME}} and no repo source ${src}"
    missing=$((missing + 1))
    continue
  fi

  if has_name "${name}"; then
    echo "  = ${name}: already registered → ${script}"
    skipped=$((skipped + 1))
    continue
  fi

  if [[ "${MODE}" == "check" ]]; then
    echo "  - ${name}: NOT registered (would add ${script})"
    unregistered=$((unregistered + 1))
    continue
  fi

  # Under a closed stdin (a headless deploy), `hermes mcp add` SILENTLY CANCELS at
  # its "Save config anyway? [y/N]:" prompt while still exiting 0. Feed it a `y` so
  # it actually registers (verified: `printf 'y\n' | hermes mcp add` writes the entry
  # with both command and args). Exit 0 is therefore NOT proof of registration — a
  # fresh list re-parse after the call is the authoritative check.
  if printf 'y\n' | "${HERMES_BIN}" mcp add "${name}" --command "${PY}" --args "${script}${extra:+ ${extra}}" >/dev/null 2>&1; then
    if ! mcp_registered_names | grep -qx -- "${name}"; then
      # Failed to actually land despite exit 0 (the silent-cancel case). Surface it;
      # do NOT fabricate a "registered" report or run the re-pin below (that is what
      # created the malformed command-only/no-args entry reported as executor).
      echo "  ✗ ${name}: add reported success but it is NOT in 'mcp list' — not registered" >&2
      failed=$((failed + 1))
    else
      # `hermes mcp add` may substitute its OWN managed venv for --command. Pin the
      # interpreter back to the fleet one through the harness's own config api, so a
      # fleet component never depends on the harness's install surviving. A re-pin
      # failure is surfaced, not swallowed.
      if "${HERMES_BIN}" config set "mcp_servers.${name}.command" "${PY}" >/dev/null 2>&1; then
        echo "  + ${name}: registered → ${script}  (interpreter ${PY})"
        added=$((added + 1))
      else
        echo "  ✗ ${name}: registered but FAILED to re-pin interpreter to ${PY} — check 'hermes config set mcp_servers.${name}.command'" >&2
        failed=$((failed + 1))
      fi
    fi
  else
    echo "  ✗ ${name}: 'hermes mcp add' FAILED" >&2
    failed=$((failed + 1))
  fi
done <<EOF
$(mcp_surface_rows)
EOF

# ── The time server (fleet-owned third-party utility: uvx mcp-server-time) ──────
# The gateway daemon runs under launchd's minimal PATH (/usr/bin:/bin:/usr/sbin:/sbin),
# so a bare "uvx" can never spawn (measured 2026-12-01: 106 consecutive watchdog fails,
# cycle #10682). Register with the ABSOLUTE uvx path, resolved here rather than
# hardcoded, and repoint an existing bare-name registration in place. A missing uvx
# is a warning, never a failure: the time server is non-critical.
if [[ "${MODE}" == "add" ]]; then
  time_uvx=""
  for cand in "$(command -v uvx 2>/dev/null || true)" "${HOME}/.hermes/bin/uvx" \
              /usr/local/bin/uvx /opt/homebrew/bin/uvx; do
    if [[ -n "${cand}" && -x "${cand}" ]]; then time_uvx="${cand}"; break; fi
  done
  if [[ -z "${time_uvx}" ]]; then
    echo "  ! time: uvx not found (looked on PATH, ~/.hermes/bin, /usr/local/bin, /opt/homebrew/bin) — time server not registered" >&2
  else
    if mcp_registered_names | grep -qx time; then
      if grep -A6 "^  time:" "${HERMES_HOME:-${HOME}/.hermes}/config.yaml" 2>/dev/null | grep -q "command: uvx$"; then
        if "${HERMES_BIN}" config set mcp_servers.time.command "${time_uvx}" >/dev/null 2>&1; then
          echo "  ~ time: bare 'uvx' repointed at ${time_uvx}"
        else
          echo "  ! time: could not repoint — run: hermes config set mcp_servers.time.command ${time_uvx}" >&2
        fi
      else
        echo "  = time: already registered"
      fi
    elif printf 'y\n' | "${HERMES_BIN}" mcp add time --command "${time_uvx}" --args "--with mcp<2 mcp-server-time" >/dev/null 2>&1 \
         && mcp_registered_names | grep -qx time; then
      echo "  + time: registered → ${time_uvx}  (restart the gateway to load its tools)"
    else
      echo "  ! time: 'hermes mcp add time' did not register it — run: python3 ${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}/scripts/fleet-doctor.py --fix" >&2
    fi
  fi
fi

echo ""
echo "hermes mcp surface (${OS}): ${added} added, ${skipped} already, ${unregistered} to add, ${failed} failed, ${missing} script(s) missing"

if [[ "${MODE}" == "verify" ]] && (( missing + failed + unregistered > 0 )); then
  exit 1
fi
exit 0