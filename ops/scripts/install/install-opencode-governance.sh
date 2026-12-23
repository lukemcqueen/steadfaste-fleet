#!/usr/bin/env bash
# Install the fleet write gate as an OpenCode plugin, or as a Kilo plugin with the argument `kilo`
# (one plugin file serves both). One harness per call, so removing one never ungates the other.
# OpenCode 1.x and 2.x read the same directory, so one install gates both, and --remove ungates both.
#
# Surface: <config>/{opencode,kilo}/plugin/fleet-write-gate.js, the directory both harnesses load
# plugins from at start. <config> is ${XDG_CONFIG_HOME:-~/.config}. No config file is edited and
# no other plugin is touched. It is a copy, not a link: a dangling link would be skipped by the
# harness and leave its tools ungated, while a copy without its gate refuses every write.
#
# Modes:
#   (no flag) - install or update (idempotent; a different file of that name is backed up first)
#   --check   - changes nothing. exit 0 = the current plugin is installed, or the harness is absent
#   --remove  - remove only our file (backed up first if it differs from the deployed one)
#
# A harness that is absent is not a fault. A version outside the verified lines is refused, because
# there the plugin may silently not load: each major version has had its own plugin API
# (docs/evidence/write-gate-opencode-kilo-probe-2026-12-23.txt).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=mcp-surface.inc.sh
. "${HERE}/mcp-surface.inc.sh"

usage() { echo "Usage: $(basename "$0") [opencode|kilo] [--check|--remove]"; }
HARNESS="opencode"
case "${1:-}" in
  opencode|kilo) HARNESS="$1"; shift ;;
esac
MODE="add"
case "${1:-}" in
  "") ;;
  --check) MODE="check" ;;
  --remove) MODE="remove" ;;
  --help|-h) usage; exit 0 ;;
  *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
esac
if [[ $# -gt 1 ]]; then echo "ERROR: unexpected argument: $2" >&2; usage >&2; exit 2; fi

NAME="fleet-write-gate.js"
SRC="${HOME}/.steadfaste-fleet/harnesses/opencode/${NAME}"
CORE="${HOME}/.steadfaste-fleet/scripts/lib/write-gate.py"
DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/${HARNESS}/plugin"
DEST="${DIR}/${NAME}"
LABEL="${HARNESS} write gate"

version_of() {
  "$1" --version 2>/dev/null </dev/null | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -1 || true
}

# version_ok FOUND: the same major version as a verified one, and not older than it.
version_ok() {
  local a b c x y z verified
  IFS=. read -r a b c <<<"$1"
  [[ -n "$a" ]] || return 1
  for verified in "${VERIFIED[@]}"; do
    IFS=. read -r x y z <<<"${verified}"
    [[ "$a" -eq "$x" ]] || continue
    if [[ "$b" -gt "$y" ]] || [[ "$b" -eq "$y" && "$c" -ge "$z" ]]; then return 0; fi
  done
  return 1
}

backup() {
  local copy
  copy="${DEST}.bak-$(date +%Y%m%dT%H%M%S)-$$"
  cp -p "${DEST}" "${copy}"
  echo "  backup: ${copy}"
}

if [[ "${MODE}" == "remove" ]]; then
  if [[ ! -e "${DEST}" && ! -L "${DEST}" ]]; then
    echo "${LABEL}: not installed in ${DIR} - nothing to remove"
    exit 0
  fi
  if [[ -e "${DEST}" ]] && ! cmp -s "${SRC}" "${DEST}"; then backup; fi
  rm -f "${DEST}"
  echo "${LABEL}: removed ${DEST}"
  exit 0
fi

BIN=""
if [[ "${HARNESS}" == "kilo" ]]; then
  VERIFIED=(7.8.32)
else
  VERIFIED=(1.15.10 2.5.1)
  # The binary the fleet launcher runs first (ops/scripts/opencode-fleet).
  if [[ -x "${HOME}/.opencode/bin/opencode" ]]; then BIN="${HOME}/.opencode/bin/opencode"; fi
fi
if [[ -z "${BIN}" ]]; then BIN="$(resolve_cli "${HARNESS}" || true)"; fi
if [[ -z "${BIN}" ]]; then
  echo "${LABEL}: ${HARNESS} not found - nothing to wire, nothing verified (not a fault)."
  exit 0
fi

# Another copy on PATH reads the same directory, but may be a version that skips the plugin.
while IFS= read -r other; do
  if [[ -z "${other}" || "${other}" == "${BIN}" ]]; then continue; fi
  other_version="$(version_of "${other}")"
  if ! version_ok "${other_version}"; then
    echo "WARNING: ${LABEL}: ${other} (version ${other_version:-unknown}) is NOT gated"
  fi
done <<<"$(type -aP "${HARNESS}" 2>/dev/null || true)"

FOUND="$(version_of "${BIN}")"
if ! version_ok "${FOUND}"; then
  echo "ERROR: ${LABEL}: NOT GATED: ${BIN} is version ${FOUND:-unknown}; the plugin is verified" \
       "only for these versions and later ones of the same major: ${VERIFIED[*]}" >&2
  exit 1
fi
if [[ ! -f "${SRC}" || ! -f "${CORE}" ]]; then
  echo "ERROR: ${LABEL}: ${SRC} or ${CORE} is not deployed (run fleet-update.sh)" >&2
  exit 1
fi

if [[ -f "${DEST}" && ! -L "${DEST}" ]] && cmp -s "${SRC}" "${DEST}"; then
  echo "${LABEL}: installed and current: ${DEST} (${HARNESS} ${FOUND})"
  exit 0
fi
if [[ "${MODE}" == "check" ]]; then
  if [[ -e "${DEST}" || -L "${DEST}" ]]; then
    echo "${LABEL}: ${DEST} DIFFERS from the deployed plugin"
  else
    echo "${LABEL}: NOT installed in ${DIR}"
  fi
  exit 1
fi
mkdir -p "${DIR}"
if [[ -e "${DEST}" ]]; then backup; fi
TMP="$(mktemp "${DIR}/.${NAME}.XXXXXX")"
cp "${SRC}" "${TMP}"
chmod 644 "${TMP}"
mv -f "${TMP}" "${DEST}"
echo "${LABEL}: installed ${DEST} (${HARNESS} ${FOUND}); running sessions need a restart"
