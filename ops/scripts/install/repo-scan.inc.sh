#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  repo-scan.inc.sh — the ONE repo scan (plan H3). Sources paths.inc.sh.
#
#  fleet-update.sh pins with it; uninstall.sh unpins with it.
#
#     fleet_scan_roots              the roots (FLEET_SCAN_ROOTS seam; colon-separated)
#     fleet_scan_repos              NUL-separated repo dirs: a `.git` FILE (worktree) or
#                                   DIR (clone) names its parent; a bare `*.git` dir names
#                                   itself. maxdepth 8; Library/ and node_modules/ pruned.
#     fleet_repo_hooks_dir <repo>   the repo's OWN hooks dir, resolved through git
#     fleet_repo_owned_by_me <repo> the invoking user owns it
#     fleet_is_fleet_hook <file>    the file is a fleet hook copy (exact header line)
#     fleet_refresh_pinned_hook_files <hooks_dir>
#     fleet_pin_repos_with_own_hooks
#
#  WHY NOT `git rev-parse --git-path hooks`: that answer honours core.hooksPath —
#  measured: once the fleet's GLOBAL hooksPath is set it names the shared fleet
#  hooks dir for every repo, so it can never find a repo's own hooks. The repo's
#  own dir is <git-common-dir>/hooks, with the common dir resolved by git
#  (`rev-parse --git-common-dir`, absolutised) — a worktree's `.git` FILE and a
#  bare repo resolve correctly, and nothing concatenates `<repo>/.git/hooks`.
#
#  PORTABILITY: bash 3.2 (no process substitution in the scan; temp file instead).
# ─────────────────────────────────────────────────────────────────────────────

if [[ -z "$(type -t fleet_seam 2>/dev/null)" ]]; then
  # shellcheck source=paths.inc.sh
  . "$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)/paths.inc.sh"
fi

_fleet_scan_info() { printf '\033[0;32m✓\033[0m %s\n' "$*"; }
_fleet_scan_warn() { printf '\033[1;33m⚠\033[0m %s\n' "$*" >&2; }

fleet_scan_roots() {
  fleet_seam FLEET_SCAN_ROOTS
}

fleet_scan_repos() {
  local roots rest base
  roots="$(fleet_scan_roots)"
  rest="$roots"
  while [[ -n "$rest" ]]; do
    base="${rest%%:*}"
    if [[ "$rest" == *:* ]]; then rest="${rest#*:}"; else rest=""; fi
    [[ -n "$base" && -d "$base" ]] || continue
    # find returns non-zero on unreadable subdirs (a non-root scan of /var/www):
    # expected access errors, not a scan failure.
    find "$base" -maxdepth 8 \
      \( -name Library -o -name node_modules \) -prune -o \
      \( -name .git -type d -print0 -prune \) -o \
      \( -name .git -type f -print0 \) -o \
      \( -name '*.git' -type d -print0 -prune \) 2>/dev/null || true
  done | while IFS= read -r -d '' hit; do
    case "$hit" in
      */.git) printf '%s\0' "${hit%/.git}" ;;
      *)      printf '%s\0' "$hit" ;;
    esac
  done
}

fleet_repo_hooks_dir() {
  local repo="$1" common
  common="$(git -C "$repo" rev-parse --git-common-dir 2>/dev/null)" || return 1
  [[ -n "$common" ]] || return 1
  case "$common" in
    /*) ;;
    *) common="$(cd -P "$repo" 2>/dev/null && cd -P "$common" 2>/dev/null && pwd)" || return 1 ;;
  esac
  printf '%s/hooks\n' "$common"
}

fleet_repo_owned_by_me() {
  [[ -O "$1" ]]
}

# The exact header line each fleet hook source carries (one of its first five
# lines), keyed by the hook FILE name it is installed as. A hook file is the
# fleet's only when that exact line is present (grep -x, fixed string) — a
# user's own hook that merely says "Git pre-commit hook" is never matched, so
# neither the refresh nor uninstall can overwrite or delete it. These lines have
# been stable across every revision of the sources; a test pins each one to its
# source file so an edit to a header cannot silently orphan installed copies.
_fleet_hook_header() {
  case "$1" in
    pre-commit)         printf '%s\n' "#  pre-commit-score — Git pre-commit hook (secondary logger)" ;;
    pre-push)           printf '%s\n' "#  pre-push-pull — Git pre-push hook for rule #12" ;;
    post-commit)        printf '%s\n' "#  post-commit-audit — Git post-commit hook" ;;
    post-push)          printf '%s\n' "#  post-push-audit — Git post-push hook" ;;
    prepare-commit-msg) printf '%s\n' "# Git prepare-commit-msg hook — Cortex SESSION trailer (A1 of the session-scoped review window)." ;;
    *) return 1 ;;
  esac
}

# fleet_is_fleet_hook <file> — true iff <file> is a regular file whose first five
# lines include the exact fleet header for its hook name.
fleet_is_fleet_hook() {
  local f="${1:-}" header
  [[ -f "$f" ]] || return 1
  header="$(_fleet_hook_header "${f##*/}")" || return 1
  head -n 5 "$f" 2>/dev/null | LC_ALL=C grep -qxF -- "$header"
}

# Refresh fleet-managed hook FILES in a repo's own hooks dir from the deployed
# sources. Only files carrying the exact fleet header (fleet_is_fleet_hook) are
# overwritten; foreign hooks (a pre-commit framework shim, bespoke post-receive
# on deploy bare repos, a user hook that merely mentions "Git pre-commit hook")
# are preserved. A missing hook file gets the gate. A copy that cannot be
# written (read-only hooks dir) is a warning, never an abort of the caller.
fleet_refresh_pinned_hook_files() {
  local hooks_dir="$1" deploy refreshed=0 i hook_file hook_src
  deploy="$(fleet_deploy_dir)"
  local hook_names="pre-commit pre-push post-commit post-push prepare-commit-msg"
  local hook_srcs="pre-commit-score pre-push-pull post-commit-audit post-push-audit prepare-commit-msg-session"
  local n s
  set -- $hook_srcs
  for n in $hook_names; do
    s="$1"; shift
    hook_file="${hooks_dir}/${n}"
    hook_src="${deploy}/scripts/${s}"
    [[ -f "$hook_src" ]] || continue
    if [[ -e "$hook_file" || -L "$hook_file" ]]; then
      fleet_is_fleet_hook "$hook_file" || continue                 # foreign — keep
      cmp -s "$hook_file" "$hook_src" 2>/dev/null && continue      # current
    fi
    if ! cp "$hook_src" "$hook_file" 2>/dev/null || ! chmod +x "$hook_file" 2>/dev/null; then
      _fleet_scan_warn "  could not refresh ${n} hook in $(dirname "$hooks_dir") (not writable) — left as is"
      continue
    fi
    refreshed=$((refreshed + 1))
    _fleet_scan_info "  Refreshed ${n} hook in $(dirname "$hooks_dir")"
  done
  if [[ "$refreshed" -gt 0 ]]; then
    _fleet_scan_info "  → ${refreshed} stale hook file(s) refreshed in $(dirname "$hooks_dir")"
  fi
  return 0
}

# Pin every scanned repo that has its OWN hook scripts to its own hooks dir
# (local core.hooksPath), so the fleet's global hooksPath never shadows them,
# then refresh the fleet-managed files in it. Only repos the invoking user owns
# are touched (a root run, or safe.directory=*, must never pin or copy hooks into
# another user's repo).
fleet_pin_repos_with_own_hooks() {
  local tmp repo hooks_path hook_count current_local pinned=0
  tmp="$(mktemp "${TMPDIR:-/tmp}/fleet-scan.XXXXXX")" || return 1
  fleet_scan_repos >"$tmp" || { rm -f "$tmp"; return 1; }
  while IFS= read -r -d '' repo; do
    fleet_repo_owned_by_me "$repo" || continue
    hooks_path="$(fleet_repo_hooks_dir "$repo")" || continue
    [[ -d "$hooks_path" ]] || continue
    hook_count=$(find "$hooks_path" -maxdepth 1 -type f ! -name '.*' ! -name '*.sample' 2>/dev/null | wc -l)
    [[ "$hook_count" -eq 0 ]] && continue
    current_local="$(git -C "$repo" config --local core.hooksPath 2>/dev/null || true)"
    if [[ "$current_local" != "$hooks_path" ]]; then
      if git -C "$repo" config --local core.hooksPath "$hooks_path" 2>/dev/null; then
        pinned=$((pinned + 1))
        _fleet_scan_info "Pinned local hooks for ${repo}"
      fi
    fi
    fleet_refresh_pinned_hook_files "$hooks_path"
  done <"$tmp"
  rm -f "$tmp"
  if [[ "$pinned" -gt 0 ]]; then
    _fleet_scan_info "  → ${pinned} repo(s) with local hooks preserved"
  fi
  return 0
}

# The fleet's GLOBAL hook dir (<deploy>/hooks): symlinks to the deployed hook
# scripts, then `git config --global core.hooksPath` pointed at it. Run AFTER
# fleet_pin_repos_with_own_hooks, so a repo with its own hooks keeps them.
# A deploy without scripts/pre-commit-score is skipped (nothing to link yet).
# Moved from fleet-update.sh's install_precommit_hook (plan I5; one comment reworded), which
# now calls this — fleet-update.sh and `fleet install` share ONE implementation.
fleet_install_global_hooks() {
  local _deploy
  _deploy="$(fleet_deploy_dir)"
  local hooks_dir="${_deploy}/hooks"
  local hook_src="${_deploy}/scripts/pre-commit-score"
  local push_src="${_deploy}/scripts/pre-push-pull"

  [[ ! -f "$hook_src" ]] && return 0  # script not deployed yet, skip

  mkdir -p "$hooks_dir"

  # Deploy pre-commit-score to shared hooks dir (symlink to prevent drift)
  local hook_dest="${hooks_dir}/pre-commit"
  if [[ -L "$hook_dest" ]] && [[ "$(readlink "$hook_dest")" == "$hook_src" ]]; then
    : # symlink already correct — no update needed
  else
    rm -f "$hook_dest"
    ln -sf "$hook_src" "$hook_dest"
    chmod +x "$hook_src"  # ensure source is executable
    _fleet_scan_info "Symlinked shared pre-commit hook → ${hook_src/$HOME/\\~}"
  fi

  # Deploy pre-push-pull to shared hooks dir (symlink to prevent drift)
  if [[ -f "$push_src" ]]; then
    local push_dest="${hooks_dir}/pre-push"
    if [[ -L "$push_dest" ]] && [[ "$(readlink "$push_dest")" == "$push_src" ]]; then
      : # symlink already correct
    else
      rm -f "$push_dest"
      ln -sf "$push_src" "$push_dest"
      chmod +x "$push_src"
      _fleet_scan_info "Symlinked shared pre-push hook → ${push_src/$HOME/\\~}"
    fi
  fi

  # Deploy post-commit-audit to shared hooks dir (symlink to prevent drift)
  local postcommit_src="${_deploy}/scripts/post-commit-audit"
  if [[ -f "$postcommit_src" ]]; then
    local postcommit_dest="${hooks_dir}/post-commit"
    if [[ -L "$postcommit_dest" ]] && [[ "$(readlink "$postcommit_dest")" == "$postcommit_src" ]]; then
      : # symlink already correct
    else
      rm -f "$postcommit_dest"
      ln -sf "$postcommit_src" "$postcommit_dest"
      chmod +x "$postcommit_src"
      _fleet_scan_info "Symlinked shared post-commit hook → ${postcommit_src/$HOME/\\~}"
    fi
  fi

  # Deploy post-push-audit to shared hooks dir (symlink to prevent drift)
  local postpush_src="${_deploy}/scripts/post-push-audit"
  if [[ -f "$postpush_src" ]]; then
    local postpush_dest="${hooks_dir}/post-push"
    if [[ -L "$postpush_dest" ]] && [[ "$(readlink "$postpush_dest")" == "$postpush_src" ]]; then
      : # symlink already correct
    else
      rm -f "$postpush_dest"
      ln -sf "$postpush_src" "$postpush_dest"
      chmod +x "$postpush_src"
      _fleet_scan_info "Symlinked shared post-push hook → ${postpush_src/$HOME/\\~}"
    fi
  fi

  # Deploy prepare-commit-msg-session to shared hooks dir (symlink to prevent drift).
  # A1 of the session-scoped review window: it stamps each commit with the session that made
  # it (read from the LIVE lock), which is the only discriminator between two sessions of one
  # agent sharing a git identity. NEVER blocks a commit — the hook exits 0 on every path.
  local prepmsg_src="${_deploy}/scripts/prepare-commit-msg-session"
  if [[ -f "$prepmsg_src" ]]; then
    local prepmsg_dest="${hooks_dir}/prepare-commit-msg"
    if [[ -L "$prepmsg_dest" ]] && [[ "$(readlink "$prepmsg_dest")" == "$prepmsg_src" ]]; then
      : # symlink already correct
    else
      # hooks/ itself carries chattr +i (it is one of hermes-plugin-lock's targets), so creating
      # a NEW symlink needs the sanctioned unlock window. The existing four need none — their
      # symlinks are already correct — which is why this only shows up for a new hook.
      # Resolve the helper the way the rest of the deploy does: the SYSTEM copy first (it is the
      # only path in sudoers NOPASSWD — the deploy-home copy needs a password and would fail
      # silently), then the deploy-home copy.
      local _prepmsg_helper=""
      _prepmsg_helper="$(command -v hermes-plugin-lock 2>/dev/null || true)"
      if [[ -z "$_prepmsg_helper" ]]; then
        _prepmsg_helper="${_deploy}/scripts/hermes-plugin-lock"
      fi
      local _prepmsg_lp=""
      if [[ "$(uname -s)" != "Darwin" ]] && [[ -n "$_prepmsg_helper" ]]; then
        _prepmsg_lp="sudo -n"
      fi
      rm -f "$prepmsg_dest" 2>/dev/null || true
      if ln -sf "$prepmsg_src" "$prepmsg_dest" 2>/dev/null; then
        chmod +x "$prepmsg_src"
        _fleet_scan_info "Symlinked shared prepare-commit-msg hook → ${prepmsg_src/$HOME/\\~}"
      else
        # hooks/ is immutable (hermes-plugin-lock target): unlock, link, relock — and REPORT every
        # failure. Each one silently swallowed here leaves the host with either no trailer (every
        # close stays whole-window) or a WRITABLE enforcement dir; both must be visible.
        if ! ${_prepmsg_lp} "$_prepmsg_helper" unlock --fleet-update; then
          _fleet_scan_warn "  prepare-commit-msg hook NOT deployed: '${_prepmsg_lp} ${_prepmsg_helper} unlock --fleet-update' failed —"
          _fleet_scan_warn "    commits in this repo will carry NO FLEET-Session trailer (closes stay whole-window)"
        else
          rm -f "$prepmsg_dest" 2>/dev/null || true
          ln -sf "$prepmsg_src" "$prepmsg_dest" 2>/dev/null || true
          # Verify the LINK, not the command: a link that does not resolve is not a deployed hook.
          if [[ -L "$prepmsg_dest" ]] && [[ "$(readlink "$prepmsg_dest")" == "$prepmsg_src" ]]; then
            chmod +x "$prepmsg_src"
            _fleet_scan_info "Symlinked shared prepare-commit-msg hook → ${prepmsg_src/$HOME/\\~}"
          else
            _fleet_scan_warn "  prepare-commit-msg hook NOT deployed: no symlink at ${prepmsg_dest} after unlock —"
            _fleet_scan_warn "    commits in this repo will carry NO FLEET-Session trailer (closes stay whole-window)"
          fi
          # Relock and report failure: a left-open hooks dir weakens EVERY fleet hook on the host.
          if ! ${_prepmsg_lp} "$_prepmsg_helper" lock; then
            _fleet_scan_warn "  ⚠️  hooks/ could NOT be relocked — it is currently WRITABLE. Run:"
            _fleet_scan_warn "      ${_prepmsg_lp} ${_prepmsg_helper} lock"
          fi
        fi
      fi
    fi
  fi

  # Pinned-repo hooks carry no prepare-commit-msg unless the refresh list includes it, and a
  # pinned repo's commits then never receive a trailer (the window cannot be session-scoped).

  # Set global hooksPath — this makes ALL git repos on this machine
  # use the shared hooks dir. Per-repo .git/hooks/ is overridden.
  #
  # IMPORTANT: pin_repos_with_own_hooks() must run BEFORE this so any
  # repo with its own hooks (e.g. bare deploy repos with post-receive)
  # gets a local core.hooksPath override that preserves its behavior.
  local current_hooks_path
  current_hooks_path=$(git config --global core.hooksPath 2>/dev/null || echo "")
  if [[ "$current_hooks_path" != "$hooks_dir" ]]; then
    git config --global core.hooksPath "$hooks_dir"
    _fleet_scan_info "Set git global hooksPath → ${hooks_dir/$HOME/\\~}"
    _fleet_scan_info "  → All repos on this machine now use the scoring hook"
  fi
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  case "${1:-}" in
    scan) fleet_scan_repos | tr '\0' '\n'; exit 0 ;;
    hooks-dir) shift; fleet_repo_hooks_dir "${1:-}"; exit $? ;;
    pin)  fleet_pin_repos_with_own_hooks; exit $? ;;
    global-hooks) fleet_install_global_hooks; exit $? ;;
    *) echo "Usage: bash repo-scan.inc.sh scan | hooks-dir <repo> | pin | global-hooks" >&2; exit 2 ;;
  esac
fi

# ── Keep a push alive while its pre-push gate runs ──────────────────────────
# git opens the SSH connection BEFORE it runs the pre-push hook, and the fleet repo's hook then
# deploys and verifies for minutes. With no keepalive the server drops the idle connection, and
# the push dies (exit 141) after every gate has passed. 30 s x 40 outlasts a slow gate.
# Set in the repo's own config (worktrees share it). A core.sshCommand the person already has,
# at any scope, is kept. uninstall.sh removes exactly this value.
FLEET_PUSH_SSH_COMMAND="ssh -o ServerAliveInterval=30 -o ServerAliveCountMax=40"

fleet_ensure_push_keepalive() {
  local repo="$1"
  git -C "$repo" rev-parse --git-dir >/dev/null 2>&1 || return 0
  if [[ -n "$(git -C "$repo" config --get core.sshCommand 2>/dev/null || true)" ]]; then
    return 0
  fi
  if git -C "$repo" config --local core.sshCommand "$FLEET_PUSH_SSH_COMMAND" 2>/dev/null; then
    echo "  push keepalive: set core.sshCommand in ${repo}"
  else
    echo "  push keepalive: could NOT set core.sshCommand in ${repo} — a long pre-push gate may drop the push" >&2
  fi
  return 0
}
