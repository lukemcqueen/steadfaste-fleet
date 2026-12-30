#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  mcp-surface.inc.sh — the ONE definition of the fleet MCP surface.
#
#  Sourced by every per-harness adapter (install-hermes-mcp.sh, install-codex-mcp.sh,
#  install-opencode-mcp.sh, install-fleet-mcp.sh). A server list copied into N
#  adapters is N lists that drift the moment one changes — the adapters convert a
#  CALLING CONVENTION and add no semantics, so the surface itself has one home.
#
#  PORTABILITY. Titus is macOS; every other host is Linux. Bash here is the
#  macOS stock 3.2, so: no associative arrays, no `mapfile`, no GNU `readlink -f`,
#  no `sed -i`, no `${var,,}`. Anything needing those goes through python3.
# ─────────────────────────────────────────────────────────────────────────────

MCP_SURFACE_VERSION="1"

# The shared path/CLI helpers (fleet_cli, fleet_deploy_dir, …) live beside this
# file in the repo (ops/scripts/install/) and in the deployed scripts dir.
if [[ -z "$(type -t fleet_cli 2>/dev/null)" && -f "$(dirname "${BASH_SOURCE[0]}")/paths.inc.sh" ]]; then
  # shellcheck source=paths.inc.sh
  . "$(dirname "${BASH_SOURCE[0]}")/paths.inc.sh"
fi

# ── OS / interpreter resolution (macOS + Linux) ──────────────────────────────
host_os() {
  case "$(uname -s 2>/dev/null)" in
    Darwin) echo "macos" ;;
    Linux)  echo "linux" ;;
    *)      echo "other" ;;
  esac
}

# python3 first on PATH, else the Homebrew/Apple locations, else /usr/bin.
# On macOS the interpreter is frequently NOT on a non-interactive PATH even
# though it is installed (Homebrew lives at /opt/homebrew or /usr/local).
resolve_python() {
  if [[ -n "${PYTHON:-}" && -x "${PYTHON}" ]]; then
    printf '%s' "${PYTHON}"
    return 0
  fi
  local cand
  for cand in \
      "$(command -v python3 2>/dev/null || true)" \
      /opt/homebrew/bin/python3 \
      /usr/local/bin/python3 \
      /usr/bin/python3; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      printf '%s' "$cand"
      return 0
    fi
  done
  return 1
}

# The harness CLI may be absent from PATH on a non-interactive macOS shell.
# ONE implementation: fleet_cli (paths.inc.sh) when it is loaded; the inline
# search below is only the fallback for a deployed tree that predates it.
resolve_cli() {
  # $1 = bare command name
  local name="$1" cand
  if [[ -n "$(type -t fleet_cli 2>/dev/null)" ]]; then
    fleet_cli "$name"
    return $?
  fi
  if command -v "$name" >/dev/null 2>&1; then
    command -v "$name"
    return 0
  fi
  # MCP_CLI_FALLBACK_DIRS (colon-separated) replaces the system fallback dirs —
  # set it EMPTY to search PATH and $HOME only. Lets a test model a host without
  # the CLI on a machine that has it in /opt/homebrew (2026-12-03).
  local fallback="${MCP_CLI_FALLBACK_DIRS-/opt/homebrew/bin:/usr/local/bin}" dir
  local -a cands=("${HOME}/.local/bin/${name}" "${HOME}/bin/${name}")
  local IFS_save="$IFS"; IFS=':'
  for dir in $fallback; do [[ -n "$dir" ]] && cands+=("${dir}/${name}"); done
  IFS="$IFS_save"
  for cand in "${cands[@]}"; do
    if [[ -x "$cand" ]]; then
      printf '%s' "$cand"
      return 0
    fi
  done
  return 1
}

# ── Claude Code presence: the ONE rule ───────────────────────────────────────
# Claude Code is installed when its CLI resolves (PATH, then resolve_cli's per-user
# and system fallbacks, then the legacy per-user install ~/.claude/local/claude), or
# when ~/.claude.json exists (Claude Code has run here). fleet-update runs the Claude
# installers from launchd/systemd/cron, where PATH is minimal — so PATH alone is
# never the test. Every Claude installer sources this; the doctor mirrors it in
# fleet_doctor/checks.py claude_code_present(), and tests/test_claude_presence_rule.py
# holds both to the same host layouts so the two cannot drift (cycle 12108).
claude_code_bin() {
  resolve_cli claude && return 0
  if [[ -x "${HOME}/.claude/local/claude" ]]; then
    printf '%s' "${HOME}/.claude/local/claude"
    return 0
  fi
  return 1
}

claude_code_present() {
  claude_code_bin >/dev/null 2>&1 || [[ -f "${HOME}/.claude.json" ]]
}

# Directory holding ops/scripts/lib/claude_settings.py — the one safe read-modify-write of
# ~/.claude/settings.json. Repo: <repo>/ops/scripts/lib, beside this helper's dir. Deployed:
# ~/.steadfaste-fleet/scripts/lib (fleet-update.sh registers it there).
claude_settings_lib_dir() {
  local here cand
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  for cand in "${here}/../lib" "${here}/lib" \
              "${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}/scripts/lib"; do
    if [[ -f "${cand}/claude_settings.py" ]]; then
      (cd "$cand" && pwd)
      return 0
    fi
  done
  return 1
}

# ── Orchestrator detection ───────────────────────────────────────────────────
# Hostname AND matching home dir — the fleet authority. This body is the SAME
# rule as fleet-update.sh `is_orch_host()` and os-config.sh FLEET_AGENT_TYPE:
# one rule, one shape. The env vars (AGENT_TYPE / IS_ORCHESTRATOR) grant NO
# orchestrator powers — they are spoofable (see fleet-update.sh:1472-1473) — and
# the dead `/etc/moses-host` marker this function used to check is created by
# nothing, so it returned FALSE on the orchestrator itself and every adapter that
# sources this include silently narrowed its surface to fleet-context-only on
# moses/esther. A host is an orchestrator iff its hostname is moses/esther AND its
# home is /home/<host>. macOS-safe: `getent` is absent on macOS, so _home falls
# back to $HOME for a Darwin host (it is not an orchestrator either way).
is_orchestrator() {
  local _host _user _home
  _host=$(hostname -s 2>/dev/null || echo "unknown")
  _user=$(id -un 2>/dev/null || echo "$USER")
  if command -v getent &>/dev/null; then
    _home=$(getent passwd "$_user" 2>/dev/null | cut -d: -f6)
  fi
  _home="${_home:-$HOME}"
  case "$_host" in
    moses|esther) [[ "$_home" == "/home/$_host" ]] && return 0 ;;
  esac
  return 1
}

# ── The surface ──────────────────────────────────────────────────────────────
# TAB-separated: name <TAB> deployed script <TAB> repo-relative source.
# The deployed path is what the harness must execute; the repo source is the
# fallback for a host running from a clone that has not been deployed yet.
#
# NOTE: this is the executable projection of the same surface declared in
# ops/install/harnesses/registry.yaml (`defaults.mcp_server`). A test pins the
# two together so neither can drift alone.
#
# ONE SURFACE ON EVERY HOST (operator decision 2026-12-09, cycle 12357: "all coding
# agents should be treated similarly"). claude, pi, codex, opencode and hermes get
# the same servers on an orchestrator and on a worker. The earlier orchestrator-only
# branch (d9b7d1f97, 2026-11-17) existed to quiet doctor warnings, not to guard
# anything: the boundary that matters is enforced INSIDE the servers (executor-mcp.py
# refuses data_tier 'full' to a non-orchestrator, R0.7 — pinned by
# tests/test_executor_mcp.py::test_policy_gate_denies_full_tier_for_worker), and
# fleet-bus-mcp.py connects lazily, so its startup handshake succeeds on a host
# without bus credentials (pinned by tests/test_uniform_mcp_surface.py).
# tests/test_uniform_mcp_surface.py holds every harness installer and the doctor to
# mcp_surface_lines + mcp_governance_lines.
mcp_surface_lines() {
  cat <<'SURFACE'
fleet-context	${HOME}/.steadfaste-fleet/scripts/fleet-context-mcp.py	mcp-servers/fleet-context-mcp.py
agent-bus	${HOME}/.steadfaste-fleet/scripts/fleet-bus-mcp.py	mcp-servers/fleet-bus-mcp.py
tasks	${HOME}/.steadfaste-fleet/scripts/task-mcp.py	mcp-servers/task-mcp.py
executor	${HOME}/.steadfaste-fleet/scripts/executor-mcp.py	mcp-servers/executor-mcp.py
SURFACE
}

# The governance pair: ONE server file (loop-gov-mcp.py) registered under two
# role-distinct names. TAB-separated like the surface, plus a 4th column of extra
# args. Kept apart from mcp_surface_lines because some adapters register the
# governance pair through a different path (install-claude-governance.sh for
# Claude Code, fleet-update.sh's loop-gov block for Hermes); codex and opencode
# read it from here. The name set is pinned by tests/test_uniform_mcp_surface.py.
mcp_governance_lines() {
  cat <<'GOVERNANCE'
loop-governance	${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py	mcp-servers/loop-gov-mcp.py	--role loop-governance
review	${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py	mcp-servers/loop-gov-mcp.py	--role review
GOVERNANCE
}

# Resolve a surface row to a real file path (deployed first, then repo source).
# Prints nothing when neither exists — the caller reports that as a fault.
mcp_surface_resolve() {
  # $1 = deployed path (unexpanded), $2 = repo-relative source, $3 = repo root
  local deployed="$1" src="$2" repo="$3"
  deployed="${deployed//\$\{HOME\}/${HOME}}"
  if [[ -f "$deployed" ]]; then
    printf '%s' "$deployed"
  elif [[ -n "$repo" && -f "${repo}/$src" ]]; then
    printf '%s' "${repo}/$src"
  fi
}

# The repo root, resolved WITHOUT readlink -f (absent on macOS).
mcp_surface_repo_root() {
  if [[ -n "${REPO:-}" ]]; then
    printf '%s' "${REPO}"
    return 0
  fi
  local here root
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  # .../ops/scripts/install -> repo root is three levels up
  root="$(cd "${here}/../../.." && pwd)"
  if [[ ! -d "${root}/ops/scripts/install" ]]; then
    # The DEPLOYED copy (~/.steadfaste-fleet/scripts/) is outside the clone, so three
    # levels up is the parent of $HOME. Ask the shared resolver; empty = not found.
    root=""
    if [[ "$(type -t fleet_resolve_source_dir 2>/dev/null)" == "function" ]]; then
      root="$(fleet_resolve_source_dir cli 2>/dev/null)" || root=""
    fi
  fi
  printf '%s' "${root}"
}

# ── Every server the fleet wires (addendum M1) ───────────────────────────────
# The surface lines PLUS the governance servers every host needs to open a lock
# (begin_change): tasks (on every host, not only orchestrators), loop-governance
# and review (one loop-gov binary, role-distinct by --role). TAB-separated:
#   name <TAB> deployed (unexpanded) <TAB> repo-relative source <TAB> extra args
# "-" marks "no extra args" — not an empty field: TAB is IFS whitespace, so `read`
# would collapse an empty column into its neighbour.
mcp_surface_rows() {
  local lines
  lines="$(mcp_surface_lines)"
  printf '%s\n' "${lines}" | awk -F'\t' 'NF >= 3 { print $1 "\t" $2 "\t" $3 "\t-" }'
  if ! printf '%s\n' "${lines}" | cut -f1 | grep -qx tasks; then
    printf 'tasks\t%s\t%s\t-\n' '${HOME}/.steadfaste-fleet/scripts/task-mcp.py' 'mcp-servers/task-mcp.py'
  fi
  printf 'loop-governance\t%s\t%s\t--role loop-governance\n' \
    '${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py' 'mcp-servers/loop-gov-mcp.py'
  printf 'review\t%s\t%s\t--role review\n' \
    '${HOME}/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py' 'mcp-servers/loop-gov-mcp.py'
}

# mcp_surface_manifest [repo_root] — write <deploy>/mcp/servers.json: the fleet-owned
# descriptor of the deployed surface, generated ONLY from mcp_surface_rows +
# mcp_surface_resolve (the adapters' own resolution; orchestrator-only servers on
# orchestrator hosts only). Shape {"mcpServers": {name: {"command": <abs python>,
# "args": [<abs script>, …]}}, "unresolved": [names]}: command + args only, NO env
# key and no secrets. It is a descriptor, NOT a drop-in harness config: the pi,
# opencode and codex adapters add env AGENT_NAME per server (claude and hermes add
# none), so a harness reading this file directly gets no AGENT_NAME — wire
# harnesses with `fleet install <harness>` (FU-4 settles identity for direct use).
# A server whose script does not resolve is left out of mcpServers and listed
# under "unresolved". Atomic (tmp in the same dir + rename, so the inode changes on
# every write and a reader never sees a partial file), mode 0644, deterministic
# (a second run writes the same bytes). Needs no harness CLI. Callers write only
# on write runs (fleet-update.sh never calls it under --dry-run/--status).
mcp_surface_manifest() {
  local repo="${1:-}" py out name deployed src extra script rows=""
  out="$(fleet_deploy_dir 2>/dev/null || printf '%s' "${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}")/mcp/servers.json"
  py="$(resolve_python)" || { echo "mcp manifest: no python3 to write ${out}" >&2; return 1; }
  local run_py="${FLEET_PYTHON:-${HOME}/.steadfaste-fleet/venv/bin/python3}"
  [[ -x "$run_py" ]] || run_py="$py"
  while IFS=$'\t' read -r name deployed src extra; do
    [[ -n "$name" ]] || continue
    [[ "$extra" == "-" ]] && extra=""
    script="$(mcp_surface_resolve "$deployed" "$src" "$repo")"
    rows="${rows}${name}"$'\t'"${script}"$'\t'"${extra}"$'\n'
  done <<EOF_ROWS
$(mcp_surface_rows)
EOF_ROWS
  mkdir -p "$(dirname "$out")" || return 1
  MCP_ROWS="$rows" "$py" - "$out" "$run_py" <<'PY'
import json, os, sys
out, python = sys.argv[1], sys.argv[2]
servers, unresolved = {}, []
for line in os.environ["MCP_ROWS"].splitlines():
    if not line:
        continue
    name, script, extra = (line.split("\t") + ["", ""])[:3]
    if not script:
        unresolved.append(name)
        continue
    servers[name] = {"command": python, "args": [script, *extra.split()]}
doc = {"mcpServers": servers, "unresolved": unresolved}
tmp = f"{out}.tmp.{os.getpid()}"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
with os.fdopen(fd, "w") as fh:
    json.dump(doc, fh, indent=2)
    fh.write("\n")
os.chmod(tmp, 0o644)
os.replace(tmp, out)
print(f"mcp manifest: {out} — {len(servers)} server(s), {len(unresolved)} unresolved"
      + (f" ({', '.join(unresolved)})" if unresolved else ""))
PY
}

# ── Removal (plan X2) ────────────────────────────────────────────────────────
# Every server name ANY fleet adapter registers, whatever the host role: the
# allow-list a --remove may delete. A name not on it is the user's own and is
# never touched.
mcp_surface_all_names() {
  printf '%s\n' fleet-context agent-bus tasks executor loop-governance review
}

# The hook scripts the fleet merges into ~/.claude/settings.json, by basename,
# and the directories they may live in (the last two are STALE legacy dirs —
# removal-only, nothing installs there any more).
mcp_surface_hook_basenames() {
  printf '%s\n' skill-load-hook.py no-verify-hook.py session-store-hook.py write-gate-hook.py \
    candor-hook.py
}
mcp_surface_hook_dirs() {
  local deploy="${FLEET_DEPLOY_HOME:-${HOME}/.steadfaste-fleet}"
  printf '%s\n' "${deploy}/harnesses/claude-code" "${deploy}/hooks" \
    "${HOME}/.hermes/hooks" "${HOME}/.cortex/hooks"
  # install-claude-governance.sh writes its hooks under the DEFAULT deploy dir
  # whatever FLEET_DEPLOY_HOME says, so removal always covers it too — a
  # no-verify hook left behind fails closed and blocks every Bash command.
  if [[ "$deploy" != "${HOME}/.steadfaste-fleet" ]]; then
    printf '%s\n' "${HOME}/.steadfaste-fleet/harnesses/claude-code" "${HOME}/.steadfaste-fleet/hooks"
  fi
}

# mcp_remove_file_entries <kind> <file>
#   kind: mcpServers   — top-level "mcpServers" map (~/.claude.json, ~/.pi/agent/mcp.json)
#         opencode     — "mcp.<name>" (v1) and "mcp.servers.<name>" (v2)
#         claude-settings — ~/.claude/settings.json: our hooks (basename under a
#                        hook dir above) + our MCP approvals
# Removes ONLY allow-listed fleet entries; backs the file up (timestamped)
# before the first change; atomic write (tmp + rename). A missing file is a
# no-op. Prints one summary line. Exit 1 only when the file cannot be parsed.
mcp_remove_file_entries() {
  local kind="$1" file="$2" py
  [[ -f "$file" ]] || { echo "  (no ${file} — nothing to remove)"; return 0; }
  py="$(resolve_python)" || { echo "ERROR: no python3 to edit ${file}" >&2; return 1; }
  "$py" - "$kind" "$file" "$(mcp_surface_all_names | tr '\n' ' ')" \
    "$(mcp_surface_hook_basenames | tr '\n' ' ')" "$(mcp_surface_hook_dirs | tr '\n' '|')" \
    "$HOME" <<'PY'
import json, os, shlex, shutil, sys, time
kind, path, names, basenames, dirs, home = sys.argv[1:7]
names = set(names.split())
basenames = set(basenames.split())
dirs = [d for d in dirs.split("|") if d]
forms = []
for d in dirs:
    forms.append(d.rstrip("/") + "/")
    if d.startswith(home + "/"):
        rel = d[len(home) + 1:]
        forms += ["~/" + rel.rstrip("/") + "/", "$HOME/" + rel.rstrip("/") + "/",
                  "${HOME}/" + rel.rstrip("/") + "/"]
try:
    with open(path) as fh:
        data = json.load(fh)
except (OSError, ValueError) as exc:
    print(f"ERROR: cannot parse {path}: {exc} — left untouched", file=sys.stderr)
    sys.exit(1)
if not isinstance(data, dict):
    print(f"  ({path} is not a JSON object — nothing to remove)")
    sys.exit(0)
removed = []

def drop_names(mapping, label):
    if isinstance(mapping, dict):
        for n in sorted(set(mapping) & names):
            del mapping[n]
            removed.append(label + n)

def _expand(tok):
    for pre in ("~/", "$HOME/", "${HOME}/"):
        if tok.startswith(pre):
            return home + "/" + tok[len(pre):]
    return tok

paths = {os.path.normpath(d.rstrip("/") + "/" + b) for d in dirs for b in basenames}

def ours(cmd):
    cmd = cmd if isinstance(cmd, str) else ""
    if any(f + b in cmd for f in forms for b in basenames):
        return True
    # The installer shell-quotes paths (printf %q): under a HOME with a space the
    # raw string holds "a\ b", never "a b" — compare shell-split tokens instead.
    try:
        toks = shlex.split(cmd)
    except ValueError:
        return False
    return any(os.path.normpath(_expand(t)) in paths for t in toks)

if kind == "mcpServers":
    drop_names(data.get("mcpServers"), "")
elif kind == "opencode":
    mcp = data.get("mcp")
    if isinstance(mcp, dict):
        drop_names(mcp.get("servers"), "servers.")
        drop_names(mcp, "")
        if "servers" in mcp and mcp["servers"] in ({}, None):
            del mcp["servers"]
elif kind == "claude-settings":
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        for event in list(hooks):
            entries = hooks[event]
            if not isinstance(entries, list):
                continue
            kept = []
            for e in entries:
                inner = e.get("hooks") if isinstance(e, dict) else None
                if isinstance(inner, list):
                    left = [h for h in inner if not (isinstance(h, dict) and ours(h.get("command")))]
                    if len(left) != len(inner):
                        removed.append(f"hook:{event}")
                        if not left:
                            continue
                        e = dict(e, hooks=left)
                kept.append(e)
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
        if not hooks:
            del data["hooks"]
    en = data.get("enabledMcpjsonServers")
    if isinstance(en, list):
        left = [n for n in en if n not in names]
        if len(left) != len(en):
            removed.append("enabledMcpjsonServers")
            data["enabledMcpjsonServers"] = left
    perms = data.get("permissions")
    if isinstance(perms, dict) and isinstance(perms.get("allow"), list):
        ours_allow = {"mcp__" + n for n in names}
        left = [r for r in perms["allow"] if r not in ours_allow]
        if len(left) != len(perms["allow"]):
            removed.append("permissions.allow")
            perms["allow"] = left
else:
    print(f"ERROR: unknown kind {kind}", file=sys.stderr)
    sys.exit(2)

if not removed:
    print(f"  {path}: no fleet entries")
    sys.exit(0)
# Write THROUGH a symlink (a dotfiles-managed config stays a link to the user's
# file), keep the mode, and never overwrite an earlier backup (pid + ns, O_EXCL).
real = os.path.realpath(path)
mode = os.stat(real).st_mode & 0o7777
backup = f"{real}.bak-fleet-remove-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}-{time.time_ns() % 10**9:09d}"
with open(real, "rb") as src, os.fdopen(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as dst:
    shutil.copyfileobj(src, dst)
tmp = f"{real}.tmp.{os.getpid()}"
with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w") as fh:
    json.dump(data, fh, indent=2)
    fh.write("\n")
os.chmod(tmp, mode)
os.replace(tmp, real)
print(f"  {path}: removed {', '.join(removed)} (backup {backup})")
PY
}

# ── Direct execution (not when sourced) ──────────────────────────────────────
#   bash mcp-surface.inc.sh is-orchestrator     exit 0 iff this host is an orchestrator
#   bash mcp-surface.inc.sh manifest [repo_root] write <deploy>/mcp/servers.json
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  case "${1:-}" in
    is-orchestrator) is_orchestrator; exit $? ;;
    manifest) shift; mcp_surface_manifest "${1:-}"; exit $? ;;
    *) echo "Usage: bash mcp-surface.inc.sh is-orchestrator | manifest [repo_root]" >&2; exit 2 ;;
  esac
fi
