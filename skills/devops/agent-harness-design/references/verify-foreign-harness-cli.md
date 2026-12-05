# Verifying a foreign harness CLI in isolation (adapter/installer work)

When the fleet gains an adapter for a coding-agent harness whose binary is
absent from the local host (or should not touch the live host), install the
REAL CLI into a scratch prefix and drive the fleet installer against it with
an isolated HOME — a fake-CLI test proves the installer's logic, but only the
real CLI proves the installer's contract with the harness (flag syntax, JSON
shapes, config-home behaviour). Fake-object tests stay green against an
assumed schema; this closes that class of review finding with a runnable live
exercise.

## 1. Install the real CLI into a scratch prefix (npm example)

```bash
python3 ops/scripts/health/check-package-age.py npm '@openai/codex==0.169.0'  # age gate first
PREFIX=/path/to/scratch/codex-cli-0.169.0
mkdir -p "$PREFIX"
NPM_CONFIG_PREFIX="$PREFIX" npm install --global --ignore-scripts --no-audit --no-fund @openai/codex@0.169.0
"$PREFIX/bin/codex" --version
```

- `--ignore-scripts` runs no install hook; the platform binary ships in the
  optionalDependencies, so the CLI still works. Confirm with
  `npm view <pkg> scripts optionalDependencies maintainers engines` first —
  the maintainer domain is the publisher-identity signal.
- npm-scoped `@scope/name` packages need the `==` pin form in the age check;
  the `*-safe` wrapper cannot take `--prefix`-style flags — run the age check
  separately (see the package-security skill).

## 2. Drive the installer with an isolated HOME + harness config home

```bash
export PATH="$PREFIX/bin:$PATH"
export HOME="$SCRATCH/home" CODEX_HOME="$SCRATCH/codex-home"   # harness-specific var
bash ops/scripts/install/install-<harness>-mcp.sh                # must exit 0, register surfaces
bash ops/scripts/install/install-<harness>-mcp.sh --verify       # idempotent read-back
```

Then prove the isolation claim the reviewer will chase:

- `$CODEX_HOME/config.toml` (or the harness's equivalent) exists;
- the DEFAULT-home config (`$HOME/.codex/...`) does NOT exist — exit 1 if it
  does;
- `codex mcp list --json` / `get <name> --json` return the real shapes and the
  installer's read-back accepts them (authless `mcp add` works without login).

## Why this order

- Run the installer TWICE — plain (register) then `--verify` (read-back) — so
  idempotence and the fail-closed paths are exercised against the real CLI,
  not just the fake.
- The installer delegates all config writes to the harness CLI, so isolating
  HOME + the harness config-home var is what keeps the LIVE host untouched;
  asserting the default home stayed empty is what makes the isolation claim
  testable.
- Register with the same env the deploy would use (FLEET_PYTHON, AGENT_NAME,
  REPO_ROOT) so the recorded command/args match what a real host would write.
- Expect the harness to warn when it cannot write helper binaries under a
  scratch dir — a WARNING is not a failure; the exit code and the config file
  are the verdict.
