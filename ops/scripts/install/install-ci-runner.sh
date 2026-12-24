#!/usr/bin/env bash
# install-ci-runner.sh — a capped, unprivileged GitHub Actions runner on a Linux box.
#
# Run on the box (esther first, then moses), as root:
#   sudo bash install-ci-runner.sh install   --repo OWNER/NAME [--cpus 3] [--memory 3G] [--branch main]
#   sudo bash install-ci-runner.sh uninstall --repo OWNER/NAME [--purge]
#
# What `install` does, and nothing else:
#   * creates the system user `ci`: no password, no login shell, no sudo, no SSH key,
#     home /var/lib/ci-runner. An existing `ci` user is used only if it looks the same;
#   * downloads the pinned runner release, checks its SHA-256, unpacks it into that home;
#   * registers the runner with ONE repository, label `fleet-ci`. The one-hour
#     registration token is read from $RUNNER_TOKEN or typed without echo, and it never
#     reaches a command line or a file;
#   * writes two systemd files: ci.slice (the CPU and memory cap, shared by every runner
#     on the box) and ci-runner-<owner>-<name>.service (the runner, confined);
#   * writes a root-owned job gate that the runner runs before every job. Unless the job
#     is a push or a manual run on the main branch of that repository, the gate kills the
#     process running the job, so not even its `if: always()` steps run. A pull request
#     cannot run code here whatever its workflow file says;
#   * starts the service. The runner only dials out over HTTPS: no port is opened, no
#     firewall rule, package, container engine or other user is touched.
#
# What `uninstall` does: stops and removes that service and its job gate; with the last runner gone it
# also removes ci.slice; with --purge it removes the `ci` user and its home too.
#
# Hosts: refused unless the host is in DEFAULT_HOSTS or named with --allow-host. The
# production boxes are not in the list and must stay out of it.
#
# Not covered here (see docs/design/ci-self-hosted-runner.md): services listening on
# loopback, and any address outside the denied ranges, stay reachable by a job; the
# runner updates itself from GitHub after the first, checksummed install.
#
# Other modes, unprivileged, used by tests/test_ci_self_hosted_runner.py:
#   render --repo R --out DIR [--cpus N] [--memory M] [--branch B] [--resolv-conf F] [--gate-user U]
#   check-host NAME [--allow-host H]
#   verify-tarball --file F --sha256 HEX
#
# Exit: 0 ok · 1 failed · 2 bad arguments · 3 host not allowed · 4 checksum mismatch
set -euo pipefail

RUNNER_VERSION="2.339.1"
RUNNER_SHA256_X64="54f810059f43463d2caf9d57fec2fc04fab8f57fd207c6d77be57ff7f07ba11f"
RUNNER_SHA256_ARM64="e281e58381a03c67a5f4387b0323ac57c879e24872a46e14570b1ef0690f49d0"

DEFAULT_HOSTS="moses esther"
CI_USER="ci"
CI_HOME="/var/lib/ci-runner"
UNIT_DIR="/etc/systemd/system"
GATE_DIR="/usr/local/lib/ci-runner"
RUNNER_LABEL="fleet-ci"
# Private, CGNAT (tailnet) and link-local ranges: a job cannot reach another box over these.
DENY_NETS="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 fc00::/7 fe80::/10"

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  ok    %s\n' "$*"; }
note() { printf '  note  %s\n' "$*"; }
die()  { printf 'install-ci-runner: %s\n' "$2" >&2; exit "$1"; }

matches() { local re="$2"; [[ "$1" =~ $re ]]; }  # $1 text, $2 anchored extended regex

usage() { sed -n '2,37p' "$0" | sed 's/^# \{0,1\}//'; }

# ── arguments ───────────────────────────────────────────────────────────────
MODE="${1:-}"
[ $# -gt 0 ] && shift
REPO="" CPUS="3" MEMORY="3G" BRANCH="main" OUT="" RESOLV="/etc/resolv.conf" ALLOW_HOST=""
FILE="" SHA="" HOST_ARG="" PURGE=0 GATE_USER="$CI_USER"

need_value() { [ $# -ge 2 ] || die 2 "$1 needs a value"; }

case "$MODE" in
  install|uninstall|render|check-host|verify-tarball) ;;
  -h|--help|help) usage; exit 0 ;;
  *) usage >&2; die 2 "unknown mode '${MODE}'" ;;
esac

while [ $# -gt 0 ]; do
  case "$1" in
    --repo)        need_value "$@"; REPO="$2"; shift 2 ;;
    --cpus)        need_value "$@"; CPUS="$2"; shift 2 ;;
    --memory)      need_value "$@"; MEMORY="$2"; shift 2 ;;
    --branch)      need_value "$@"; BRANCH="$2"; shift 2 ;;
    --out)         need_value "$@"; OUT="$2"; shift 2 ;;
    --resolv-conf) need_value "$@"; RESOLV="$2"; shift 2 ;;
    --allow-host)  need_value "$@"; ALLOW_HOST="$2"; shift 2 ;;
    --gate-user)   need_value "$@"; GATE_USER="$2"; shift 2 ;;
    --file)        need_value "$@"; FILE="$2"; shift 2 ;;
    --sha256)      need_value "$@"; SHA="$2"; shift 2 ;;
    --purge)       PURGE=1; shift ;;
    -*)            die 2 "unknown option '$1'" ;;
    *)             [ "$MODE" = "check-host" ] && [ -z "$HOST_ARG" ] || die 2 "unexpected argument '$1'"
                   HOST_ARG="$1"; shift ;;
  esac
done

validate_repo() {
  [ -n "$REPO" ] || die 2 "--repo OWNER/NAME is required"
  # Reject by pattern, then by regex: only GitHub's own name characters, one slash.
  case "$REPO" in *[!A-Za-z0-9._/-]*|*/*/*|/*|*/|-*|.*) die 2 "--repo must look like OWNER/NAME" ;; esac
  matches "$REPO" '^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$' \
    || die 2 "--repo must look like OWNER/NAME"
  SLUG="$(printf '%s' "$REPO" | tr '/' '-' | tr '[:upper:]' '[:lower:]')"
  UNIT="ci-runner-${SLUG}.service"
  RUNNER_DIR="${CI_HOME}/${SLUG}/runner"
  GATE_NAME="job-gate-${SLUG}.sh"
}

validate_caps() {
  matches "$CPUS" '^[1-9][0-9]?$' || die 2 "--cpus must be a whole number from 1 to 99"
  matches "$MEMORY" '^[1-9][0-9]*[MG]$' || die 2 "--memory must look like 3G or 2500M"
  matches "$BRANCH" '^[A-Za-z0-9][A-Za-z0-9._-]*$' || die 2 "--branch must be a plain branch name"
  matches "$GATE_USER" '^[A-Za-z_][A-Za-z0-9._-]*$' || die 2 "--gate-user must be a plain user name"
  [ "$MODE" = "render" ] || [ "$GATE_USER" = "$CI_USER" ] || die 2 "--gate-user is for render only"
}

# ── the host guard ──────────────────────────────────────────────────────────
host_allowed() {  # $1 = short host name
  local name allowed
  name="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  for allowed in $DEFAULT_HOSTS "$ALLOW_HOST"; do
    [ -n "$allowed" ] && [ "$name" = "$allowed" ] && return 0
  done
  return 1
}

check_host() {
  host_allowed "$1" || die 3 "host '$1' is not a CI host (allowed: ${DEFAULT_HOSTS}). \
Runners do not belong on a production box; for a new CI box pass --allow-host $1."
}

# ── the checksum ────────────────────────────────────────────────────────────
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

verify_tarball() {  # $1 file, $2 expected hex
  local got
  [ -f "$1" ] || die 1 "no such file: $1"
  got="$(sha256_of "$1")"
  [ "$got" = "$2" ] || die 4 "checksum mismatch for $1: expected $2, got ${got}. Nothing was unpacked."
}

# ── the unit files (one source for `render` and `install`) ──────────────────
private_resolvers() {  # nameservers the deny list would cut off, space separated
  local ns out=""
  [ -r "$RESOLV" ] || return 0
  while read -r key ns _; do
    [ "$key" = "nameserver" ] || continue
    case "$ns" in
      10.*|192.168.*|169.254.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*) out="${out} ${ns}" ;;
      100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*)   out="${out} ${ns}" ;;
      [fF][cCdD]*:*|[fF][eE]80:*)                                     out="${out} ${ns}" ;;
    esac
  done < "$RESOLV"
  printf '%s' "${out# }"
}

render_units() {  # $1 = directory to write into
  local dir="$1" resolvers
  resolvers="$(private_resolvers)"
  mkdir -p "$dir"
  {
    printf '%s\n' "# Written by install-ci-runner.sh. Every CI runner on this box shares this cap."
    printf '%s\n' "[Unit]" "Description=CI runners (capped)" ""
    printf '%s\n' "[Slice]"
    printf 'CPUQuota=%s%%\n' "$((CPUS * 100))"
    printf '%s\n' "CPUWeight=20" "IOWeight=20"
    printf 'MemoryMax=%s\n' "$MEMORY"
    printf '%s\n' "MemorySwapMax=0" "TasksMax=4096"
  } > "${dir}/ci.slice"
  {
    printf '%s\n' "# Written by install-ci-runner.sh for ${REPO}."
    printf '%s\n' "[Unit]"
    printf '%s\n' "Description=GitHub Actions runner for ${REPO} (capped, unprivileged)"
    printf '%s\n' "After=network-online.target" "Wants=network-online.target" ""
    printf '%s\n' "[Service]" "Type=simple"
    printf '%s\n' "User=${CI_USER}" "Group=${CI_USER}" "Slice=ci.slice"
    printf '%s\n' "WorkingDirectory=${RUNNER_DIR}" "ExecStart=${RUNNER_DIR}/run.sh"
    printf '%s\n' "Environment=HOME=${CI_HOME}"
    printf '%s\n' "# The runner runs this before every job; a failure there fails the job before any step."
    printf '%s\n' "Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED=${GATE_DIR}/${GATE_NAME}"
    printf '%s\n' "Restart=always" "RestartSec=15" "TimeoutStopSec=90"
    printf '%s\n' "Nice=10" "IOSchedulingClass=idle" "OOMPolicy=continue"
    printf '%s\n' "# Confinement: read-only system, no home directories, no devices, no privileges."
    printf '%s\n' "NoNewPrivileges=yes" "ProtectSystem=strict" "ProtectHome=yes"
    printf '%s\n' "ReadWritePaths=${CI_HOME}"
    printf '%s\n' "PrivateTmp=yes" "PrivateDevices=yes"
    printf '%s\n' "ProtectKernelTunables=yes" "ProtectKernelModules=yes" "ProtectKernelLogs=yes"
    printf '%s\n' "ProtectControlGroups=yes" "ProtectClock=yes" "ProtectHostname=yes"
    printf '%s\n' "RestrictSUIDSGID=yes" "RestrictRealtime=yes" "RestrictNamespaces=yes"
    printf '%s\n' "LockPersonality=yes" "SystemCallArchitectures=native"
    printf '%s\n' "CapabilityBoundingSet=" "AmbientCapabilities="
    printf '%s\n' "InaccessiblePaths=-/run/docker.sock -/run/podman -/run/containerd -/run/user"
    printf '%s\n' "# No route to another box over private, tailnet or link-local addresses."
    printf '%s\n' "IPAddressDeny=${DENY_NETS}"
    [ -z "$resolvers" ] || printf '%s\n' "IPAddressAllow=${resolvers}"
    printf '%s\n' "" "[Install]" "WantedBy=multi-user.target"
  } > "${dir}/${UNIT}"
  # The job gate. A workflow file can be changed by a pull request; this file cannot:
  # it is owned by root, outside anything the ci user can write, and named in the unit.
  # The single-quoted lines are the gate's own code, written out as they stand.
  # shellcheck disable=SC2016
  {
    printf '%s\n' "#!/bin/sh"
    printf '%s\n' "# Written by install-ci-runner.sh for ${REPO}. Run by the runner before every job."
    printf '%s\n' "# Exit 0 lets the job run. A refusal kills the process that runs the job (the gate's"
    printf '%s\n' "# parent, Runner.Worker): a failed hook alone only fails one step, and the job's"
    printf '%s\n' "# \`if: always()\` steps would still run. With --check it only answers, and kills nothing."
    printf '%s\n' "PATH=/usr/sbin:/usr/bin:/sbin:/bin"
    printf '%s\n' "want_repo='$(printf '%s' "$REPO" | tr '[:upper:]' '[:lower:]')'"
    printf '%s\n' "want_ref='refs/heads/${BRANCH}'"
    printf '%s\n' "runner_user='${GATE_USER}'"
    printf '%s\n' 'mode="${1:-}"'
    printf '%s\n' 'repo="$(printf "%s" "${GITHUB_REPOSITORY:-}" | tr "[:upper:]" "[:lower:]")"'
    printf '%s\n' 'stop_job() {'
    printf '%s\n' '  parent="$(ps -o comm= -p "$PPID" 2>/dev/null || true)"'
    printf '%s\n' '  case "$parent" in'
    printf '%s\n' '    Runner.Worker|*/Runner.Worker) kill -KILL "$PPID" 2>/dev/null || true; return 0 ;;'
    printf '%s\n' '  esac'
    printf '%s\n' '  # Parent has another name. As the runner user the parent is still the job: kill it.'
    printf '%s\n' '  # As anyone else this is a run by hand: only refuse.'
    printf '%s\n' '  if [ "$(id -un)" = "$runner_user" ]; then kill -KILL "$PPID" 2>/dev/null || true; fi'
    printf '%s\n' '}'
    printf '%s\n' 'refuse() {'
    printf '%s\n' '  echo "ci job gate: refused ($1). This runner takes only a push or a manual run on ${want_ref} or refs/heads/ci/<name> of ${want_repo}." >&2'
    printf '%s\n' '  [ "$mode" = "--check" ] || stop_job'
    printf '%s\n' '  exit 1'
    printf '%s\n' '}'
    printf '%s\n' '[ "$repo" = "$want_repo" ] || refuse "repository ${GITHUB_REPOSITORY:-unset}"'
    printf '%s\n' 'case "${GITHUB_EVENT_NAME:-}" in'
    printf '%s\n' '  push|workflow_dispatch) ;;'
    printf '%s\n' '  *) refuse "event ${GITHUB_EVENT_NAME:-unset}" ;;'
    printf '%s\n' 'esac'
    # Two refs pass: the branch, and any branch under ci/ (work pushed to be tested before
    # it lands). Only an account with write access can make a push event on either.
    printf '%s\n' 'case "${GITHUB_REF:-}" in'
    printf '%s\n' '  "$want_ref") ;;'
    printf '%s\n' '  refs/heads/ci/?*) ;;'
    printf '%s\n' '  *) refuse "ref ${GITHUB_REF:-unset}" ;;'
    printf '%s\n' 'esac'
    printf '%s\n' 'exit 0'
  } > "${dir}/${GATE_NAME}"
}

# ── root-only steps ─────────────────────────────────────────────────────────
need_linux_root() {
  [ "$(uname -s)" = "Linux" ] || die 1 "this installs a systemd service: run it on the Linux box, not here"
  [ "$(id -u)" -eq 0 ] || die 1 "run with sudo (root is needed to add the user and the systemd unit)"
  local tool
  for tool in systemctl useradd runuser curl tar grep; do
    command -v "$tool" >/dev/null 2>&1 || die 1 "missing tool: ${tool}"
  done
  [ -f /sys/fs/cgroup/cgroup.controllers ] || die 1 "cgroup v2 is required for the CPU and memory cap"
}

as_ci() { runuser -u "$CI_USER" -- "$@"; }

ensure_user() {
  local home shell groups nologin
  if getent passwd "$CI_USER" >/dev/null; then
    home="$(getent passwd "$CI_USER" | cut -d: -f6)"
    shell="$(getent passwd "$CI_USER" | cut -d: -f7)"
    groups="$(id -nG "$CI_USER")"
    [ "$home" = "$CI_HOME" ] || die 1 "a user '${CI_USER}' already exists with home ${home}; not touching it"
    case "$shell" in */nologin|*/false) ;; *) die 1 "user '${CI_USER}' has login shell ${shell}; not touching it" ;; esac
    [ "$groups" = "$CI_USER" ] || die 1 "user '${CI_USER}' is in extra groups (${groups}); not touching it"
    ok "user ${CI_USER} present"
  else
    nologin="$(command -v nologin || echo /usr/sbin/nologin)"
    useradd --system --user-group --home-dir "$CI_HOME" --create-home --shell "$nologin" "$CI_USER"
    ok "user ${CI_USER} created (no password, no login shell, no extra group)"
  fi
  mkdir -p "$CI_HOME"
  chown "${CI_USER}:${CI_USER}" "$CI_HOME"
  chmod 750 "$CI_HOME"
}

fetch_runner() {
  local arch sha url tarball
  if [ -x "${RUNNER_DIR}/run.sh" ]; then ok "runner files present in ${RUNNER_DIR}"; return 0; fi
  case "$(uname -m)" in
    x86_64)        arch="x64";   sha="$RUNNER_SHA256_X64" ;;
    aarch64|arm64) arch="arm64"; sha="$RUNNER_SHA256_ARM64" ;;
    *) die 1 "unsupported CPU: $(uname -m)" ;;
  esac
  url="https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-${arch}-${RUNNER_VERSION}.tar.gz"
  tarball="${CI_HOME}/runner-${RUNNER_VERSION}-${arch}.tar.gz"
  as_ci mkdir -p "$RUNNER_DIR"
  as_ci curl --proto '=https' --tlsv1.2 -fsSL -o "$tarball" "$url"
  verify_tarball "$tarball" "$sha"
  as_ci tar -xzf "$tarball" -C "$RUNNER_DIR"
  rm -f "$tarball"
  ok "runner ${RUNNER_VERSION} (${arch}) downloaded, checksum verified, unpacked"
}

check_runner_libs() {
  local missing icu
  missing="$(ldd "${RUNNER_DIR}/bin/libcoreclr.so" \
                 "${RUNNER_DIR}/bin/libSystem.Security.Cryptography.Native.OpenSsl.so" 2>/dev/null \
             | grep 'not found' || true)"
  icu="$(ldconfig -p 2>/dev/null | grep 'libicuuc' || true)"
  if [ -n "$missing" ] || [ -z "$icu" ]; then
    printf '%s\n' "$missing" >&2
    die 1 "the runner needs system libraries that are missing (libicu, openssl, krb5, zlib). \
Install them yourself (see ${RUNNER_DIR}/bin/installdependencies.sh), then run this again."
  fi
  ok "runner libraries present"
}

read_token() {  # into TOKEN, never printed
  TOKEN="${RUNNER_TOKEN:-}"
  if [ -z "$TOKEN" ]; then
    [ -r /dev/tty ] || die 1 "no token: set RUNNER_TOKEN or run from a terminal"
    printf '%s\n' "  Token page: https://github.com/${REPO}/settings/actions/runners/new" >&2
    printf '  Paste the token (input hidden): ' >&2
    IFS= read -rs TOKEN < /dev/tty
    printf '\n' >&2
  fi
  matches "$TOKEN" '^[A-Za-z0-9_-]{20,}$' || die 1 "that does not look like a runner token"
}

register_runner() {
  if [ -f "${RUNNER_DIR}/.runner" ]; then ok "runner already registered (kept)"; return 0; fi
  read_token
  # The token goes over stdin into the environment of config.sh: it is never an argument.
  printf '%s\n' "$TOKEN" | runuser -u "$CI_USER" -- env "HOME=${CI_HOME}" bash -c '
    cd "$1" || exit 1
    IFS= read -r ACTIONS_RUNNER_INPUT_TOKEN
    export ACTIONS_RUNNER_INPUT_TOKEN
    exec ./config.sh --unattended --url "$2" --name "$3" --labels "$4" --work _work --replace < /dev/null
  ' config "$RUNNER_DIR" "https://github.com/${REPO}" "$(uname -n | cut -d. -f1)-${SLUG}" "$RUNNER_LABEL"
  TOKEN=""
  [ -f "${RUNNER_DIR}/.runner" ] || die 1 "registration did not complete"
  ok "runner registered with ${REPO} (label ${RUNNER_LABEL})"
}

check_gate() {  # the installed gate must pass a push to the branch and refuse a pull request
  local gate="${GATE_DIR}/${GATE_NAME}"
  as_ci env "GITHUB_REPOSITORY=${REPO}" GITHUB_EVENT_NAME=push "GITHUB_REF=refs/heads/${BRANCH}" "$gate" --check \
    || die 1 "job gate refused a push to ${BRANCH}: not starting the runner"
  as_ci env "GITHUB_REPOSITORY=${REPO}" GITHUB_EVENT_NAME=push GITHUB_REF=refs/heads/ci/probe "$gate" --check \
    || die 1 "job gate refused a push to a ci/ branch: not starting the runner"
  if as_ci env "GITHUB_REPOSITORY=${REPO}" GITHUB_EVENT_NAME=pull_request GITHUB_REF=refs/pull/1/merge "$gate" --check 2>/dev/null; then
    die 1 "job gate let a pull request through: not starting the runner"
  fi
  if as_ci env "GITHUB_REPOSITORY=${REPO}" GITHUB_EVENT_NAME=pull_request GITHUB_REF=refs/heads/ci/probe "$gate" --check 2>/dev/null; then
    die 1 "job gate let a pull request on a ci/ branch through: not starting the runner"
  fi
  if as_ci env "GITHUB_REPOSITORY=${REPO}" GITHUB_EVENT_NAME=push GITHUB_REF=refs/heads/ci-probe "$gate" --check 2>/dev/null; then
    die 1 "job gate let a push to another branch through: not starting the runner"
  fi
  ok "job gate installed: only a push or a manual run on ${BRANCH} or a ci/ branch of ${REPO} can run"
  note "the gate's kill of a refused job is not yet proven against the real runner:"
  note "set 'Require approval for all external contributors' in the repository's Actions"
  note "settings, and run the proof in docs/design/ci-self-hosted-runner.md"
}

install_units() {
  local tmp
  tmp="$(mktemp -d)"
  render_units "$tmp"
  install -m 0644 "${tmp}/ci.slice" "${UNIT_DIR}/ci.slice"
  install -m 0644 "${tmp}/${UNIT}" "${UNIT_DIR}/${UNIT}"
  install -d -o root -g root -m 0755 "$GATE_DIR"
  install -o root -g root -m 0755 "${tmp}/${GATE_NAME}" "${GATE_DIR}/${GATE_NAME}"
  rm -rf "$tmp"
  check_gate
  systemctl daemon-reload
  systemctl enable --now "$UNIT" >/dev/null
  systemctl restart "$UNIT"
  sleep 3
  systemctl is-active --quiet "$UNIT" || die 1 "${UNIT} did not start: journalctl -u ${UNIT} -n 50"
  ok "${UNIT} running in ci.slice (${CPUS} CPUs, ${MEMORY}, no swap)"
}

do_install() {
  need_linux_root
  check_host "$(uname -n | cut -d. -f1)"
  say "CI runner for ${REPO} on $(uname -n)"
  ensure_user
  fetch_runner
  check_runner_libs
  register_runner
  install_units
  say "Done"
  note "check: https://github.com/${REPO}/settings/actions/runners shows it as Idle"
  note "logs:  journalctl -u ${UNIT} -f"
  note "undo:  sudo bash $0 uninstall --repo ${REPO} --purge"
}

do_uninstall() {
  need_linux_root
  say "Removing the CI runner for ${REPO}"
  if [ -f "${UNIT_DIR}/${UNIT}" ]; then
    systemctl disable --now "$UNIT" >/dev/null 2>&1 || true
    if systemctl is-active --quiet "$UNIT"; then
      die 1 "${UNIT} is still running, nothing was removed: systemctl status ${UNIT}"
    fi
    rm -f "${UNIT_DIR}/${UNIT}"
    ok "${UNIT} stopped and removed"
  else
    ok "${UNIT} not installed"
  fi
  rm -f "${GATE_DIR}/${GATE_NAME}"
  rmdir "$GATE_DIR" 2>/dev/null || true
  if [ -d "${CI_HOME}/${SLUG}" ]; then
    rm -rf "${CI_HOME:?}/${SLUG:?}"
    ok "runner files removed"
  fi
  if ! ls "${UNIT_DIR}"/ci-runner-*.service >/dev/null 2>&1; then
    rm -f "${UNIT_DIR}/ci.slice"
    ok "ci.slice removed (no runner left)"
    if [ "$PURGE" -eq 1 ] && getent passwd "$CI_USER" >/dev/null; then
      [ "$(getent passwd "$CI_USER" | cut -d: -f6)" = "$CI_HOME" ] \
        || die 1 "user '${CI_USER}' does not have home ${CI_HOME}; not removing it"
      pkill -u "$CI_USER" 2>/dev/null || true
      userdel "$CI_USER"
      rm -rf "${CI_HOME:?}"
      ok "user ${CI_USER} and ${CI_HOME} removed"
    fi
  elif [ "$PURGE" -eq 1 ]; then
    note "another runner is still installed: user ${CI_USER} and ci.slice kept"
  fi
  systemctl daemon-reload
  say "Done"
  note "GitHub still lists the runner as Offline: remove it at"
  note "https://github.com/${REPO}/settings/actions/runners (it also expires on its own)"
}

case "$MODE" in
  render)
    validate_repo; validate_caps
    [ -n "$OUT" ] || die 2 "render needs --out DIR"
    render_units "$OUT" ;;
  check-host)
    [ -n "$HOST_ARG" ] || die 2 "check-host needs a host name"
    check_host "$HOST_ARG" ;;
  verify-tarball)
    [ -n "$FILE" ] || die 2 "verify-tarball needs --file F --sha256 HEX"
    matches "$SHA" '^[0-9a-f]{64}$' || die 2 "verify-tarball needs --file F --sha256 HEX"
    verify_tarball "$FILE" "$SHA" ;;
  install)   validate_repo; validate_caps; do_install ;;
  uninstall) validate_repo; do_uninstall ;;
esac
