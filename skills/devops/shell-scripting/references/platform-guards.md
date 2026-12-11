# Platform Guards for macOS-Only Commands

## The rule

Fleet CI scans `ops/scripts/` for macOS-only commands — `launchctl`, `sw_vers`,
`vm_stat`, `pmset`, `memory_pressure` — and FAILS any script that uses them
without a platform guard (`tests/test_cross_platform.py`). The scan accepts a
file-level guard (`FLEET_OS.*macos`, `\bmacos\b`, `Darwin`, a `# macOS` comment,
or a `try:`-wrapped fallback for Python). A bare comment is NOT a guard — a
macOS-only installer must refuse on non-Darwin EARLY, before any `launchctl`
call, so a Linux host fails with a pointer to the equivalent instead of failing
halfway through a job render:

```bash
# macOS-only: this installer renders and loads a launchd job. Linux hosts use
# docs/templates/fleet-gateway-agent.service (systemd user unit). Refuse early.
if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "<installer> is macOS-only (launchd). On Linux install <systemd equivalent>." >&2
  exit 2
fi
```

## Proof it is a real guard

A missing guard shows up as a pre-existing cross-platform FAIL on a file you
may never have touched (`git status` clean for that file = the failure is
pre-existing, not yours — fix it anyway in the same change you touch it).
Prove the guard live, not by test only: run the installer's `--check` on Linux
and expect exit 2 with the message.

## Why "the test passes" is not enough

A file-level `macos`/`Darwin` mention satisfies the scanner regex, so a comment
mentioning the word clears the check while the script would still happily run
`launchctl` on Linux. The refusal guard is the durable fix; the mention is only
its scanner-side recognition.
