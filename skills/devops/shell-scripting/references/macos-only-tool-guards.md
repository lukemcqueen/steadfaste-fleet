# macOS-Only Tool Guards (launchctl, plutil, dscl, open)

Cross-platform scripts that touch macOS-only tools must be guarded — and the guard shape
matters. A scan test should grep the source for the macOS-only token without a guard, so the
class cannot creep back.

## The guard shape: tool-presence check + validate-mode exemption

Never gate the WHOLE script on `uname -s`. Two failure shapes:

(a) **`[[ "$(uname -s)" == Darwin ]]` at the top** refuses the entire script on Linux,
    INCLUDING its `--check`/validate mode that loads nothing and must run on any OS — and it
    breaks the very tests that stub the tool on PATH to exercise the macOS branches on Linux.
(b) **Calling the macOS-only VALIDATOR unconditionally** (`plutil -lint` has no Linux binary)
    fails 127 on the first Linux run.

The working shape gates the TOOL, not the OS, and exempts validate-only modes:

```bash
# load paths need launchctl; --check validates config and loads nothing, so it runs anywhere
if [[ "${1:-}" != "--check" && "${2:-}" != "--check" ]] && ! command -v launchctl >/dev/null 2>&1; then
  echo "launchd load requires macOS (launchctl); use --check to validate on any OS" >&2; exit 2
fi

# portable plist lint: plutil is macOS-only; plistlib is stdlib everywhere
python3 -c 'import plistlib,sys; plistlib.load(open(sys.argv[1], "rb"))' "$PLIST.tmp"
```

## Why validate-only modes must run on Linux

`--check` / `--dry-run` exist precisely so a Linux host can validate a macOS-targeted config
(plist syntax, launchd job shape). Blocking them on non-Darwin makes validation impossible
where the deploy runs.

## Testing both halves

- Stub the tool on PATH (`mkdir -p "$d"; ln -s "$(command -v true)" "$d/launchctl"` style) to
exercise the macOS branch on Linux.
- Run `--check` on Linux asserting exit 0 — proves the exemption works.
- A repo cross-platform test that greps for unguarded macOS tokens catches both regressions
(`'\blaunchctl\b' used without platform guard`).
