#!/usr/bin/env bash
# The Kilo side of install-opencode-governance.sh: one plugin file serves both harnesses, but
# fleet-update.sh and uninstall.sh call each harness's installer with no harness argument, so Kilo
# needs its own entry point (`fleet uninstall kilo` must not remove OpenCode's gate).
exec bash "$(cd "$(dirname "$0")" && pwd)/install-opencode-governance.sh" kilo "$@"
