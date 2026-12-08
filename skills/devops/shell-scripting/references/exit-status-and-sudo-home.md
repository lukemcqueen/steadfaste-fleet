# Shell traps that silently target the wrong thing

Two shapes where a shell script reads as correct, produces no error, and operates on the
wrong thing. Both are cheap to guard and expensive to debug, because the failure is a
MISSING symptom rather than a visible one.

---

## 1. A pipeline's exit status is the LAST command's

```bash
cmd | tail -5 || { fallback; }        # fallback NEVER runs
```

The pipeline's status is `tail`'s, and `tail` succeeded, so `cmd`'s failure is discarded
and the `||` branch is dead code. This is the FALLBACK shape of the pipefail trap — it
reads as error handling and silently is not.

Measured cost: a gate-blocked `git push` printed its refusal through `| tail`, the retry
branch that was supposed to follow never fired, and the block looked like a no-op until
the output was read line by line. The gate was working correctly the whole time.

**Rule.** Either set `set -o pipefail` at the top of the script (the pipeline then reports
the failing member), or branch on the PRODUCING command's own status:

```bash
out=$(cmd 2>&1); rc=$?
[ "$rc" = 0 ] || { fallback; }
printf '%s\n' "$out" | tail -5
```

When a fallback branch "did not trigger", suspect the pipe before suspecting the branch.
A `||` on a pipeline is a claim about the last command, not the first.

### The `$(...) || true` + `$?` variant: the status read is ALWAYS 0

`out=$(cmd 2>&1) || true; rc=$?` reads `$?` AFTER `true` ran — rc is 0 no matter how
`cmd` died, so any `[ "$rc" -eq 124 ]` (timeout) branch is dead code and the failure is
silently consumed into an empty `out`. This is the shape an adversarial reviewer files
HIGH (swallowed-error): it looks like explicit timeout handling and never fires.

**Rule.** Capture the status from the command substitution itself, never after a `||`:

```bash
if ! out=$(cmd 2>&1); then
  rc=$?
  [ "$rc" -eq 124 ] && echo "timed out" || echo "failed rc=$rc"
  exit 1
fi
```

The `if ! var=$(...)` shape both preserves the real exit code AND exempts the assignment
from `set -e`, so a failing library call aborts the script instead of continuing with an
empty result — continuing silently is how a "no bans this tick" reads when the collector
actually crashed. Grep for `|| true` immediately followed by a `$?` read as a lint pass.

### The OTHER shape: under `set -euo pipefail` a failing producer ABORTS the script

With pipefail set, the pipeline DOES report the producing command's status — and then
`set -e` kills the whole script on a service-operation hiccup, leaving the update
half-applied. `cmd | sed 's/^/    /'` prints `cmd`'s stderr but the failure still aborts.

**Rule.** Put the pipeline inside an `if` condition — conditions are exempt from `set -e`
— and report instead of dying:

```bash
if ! launchctl load "$plist" 2>&1 | sed 's/^/    /'; then
  warn "launchctl load reported a failure for $label"
fi
```

This needs pipefail to be set (it is, at the script top); the harness that tests the
function must replicate the SAME `set -euo pipefail` or the tested semantics differ
from the deployed ones.

---

## 2. `$HOME` is ROOT's home under `sudo`

`sudo`'s default `env_reset` sets `HOME` to the TARGET user's home. A script that builds
paths from `$HOME` and is DOCUMENTED as `sudo bash <script>` therefore reads and writes the
wrong tree — silently, because `$HOME` expands to a perfectly valid path.

It surfaces as a confusing guard mismatch, not as a permission error:

    mount source is <caller-home>/..., expected <root-home>/...  — refusing to guess

That refusal is the GOOD outcome: a guard keyed on the resolved path turned a
wrong-directory operation into a clean error instead of a move from the wrong place.

**Rule.** Resolve the INVOKING identity, not the environment:

```bash
TARGET_USER="${SUDO_USER:-$(id -un)}"
TARGET_HOME="$(getent passwd "$TARGET_USER" 2>/dev/null | cut -d: -f6 || true)"   # Linux
[ -n "$TARGET_HOME" ] || TARGET_HOME="$(dscl . -read "/Users/$TARGET_USER" NFSHomeDirectory 2>/dev/null | awk '{print $2}' || true)"  # macOS
[ -n "$TARGET_HOME" ] || TARGET_HOME="${HOME}"                                   # non-sudo fallback
OLD_DIR="${MYAPP_OLD_DIR:-$TARGET_HOME/.old-name/data}"
NEW_DIR="${MYAPP_NEW_DIR:-$TARGET_HOME/.new-name/data}"
```

Keep the explicit override variables as the escape hatch, and validate the resolved path
against LIVE state before acting on it rather than trusting the expansion:

```bash
docker inspect "$CONTAINER" --format '{{range .Mounts}}{{.Source}}{{end}}'
```

**Reproduce it WITHOUT root, so the fix is testable by anyone.** Any wrong `HOME` triggers
the same refusal:

```bash
HOME=/tmp/not-a-home bash ops/scripts/manage/<migration>.sh
```

That one line is the whole test: RED before the fix (refusal naming the wrong home),
GREEN after (correct plan printed). No sudo, no password, no live data touched.

**Never let a wrong `HOME` reach the destructive step** — resolve, validate against live
state, and only then act. A migration script whose paths come from `$HOME` under `sudo` is
one missing guard away from operating on the wrong directory.

---

## 3. `2>/dev/null || true` on a state-changing operation is a swallowed failure

`launchctl unload ... 2>/dev/null || true` / `systemctl daemon-reload ... || true` read
as defensive coding but discard the operation's failure — a service that did NOT stop,
reload, or restart keeps running stale code while the script reports success. An
adversarial review gate files this class HIGH. It also hides a second bug: the bare
`cmd | sed` shape that follows it can abort the whole script under `set -e` (section 1).

**Rule.** On operations with side effects, check the exit and REPORT, then continue only
when continuing is safe: the operation that APPLIES the change (the load, the restart) is
the one whose failure must surface; a preceding unload/reload failure is a warn, not an
abort, because the apply step still runs.

```bash
if ! launchctl unload "$plist" 2>/dev/null; then
  warn "launchctl unload reported a failure (continuing with load)"
fi
```

Reserve bare `|| true` for genuinely optional probes. Same class: a `warn` is not a
bypass — it is the failure being surfaced to the operator.
