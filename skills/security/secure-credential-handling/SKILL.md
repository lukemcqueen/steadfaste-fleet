---
name: secure-credential-handling
description: Handle passwords, API keys, tokens, and secrets securely when using terminal/read_file/execute_code tools — avoid exposing sensitive values in tool call parameters or chat output.
version: 1.0.0
author: Steadfaste Fleet
trigger: before reading or passing any credential file, password, API token, or secret
---
<!-- Backport provenance (deployed -> repo): the DEPLOYED copy of this file was the
     newer side — a SUPERSET carrying lessons the repo lacked, losing no repo-only line —
     so the reconciler's convergence direction is deployed -> repo. Everything below is
     the deployed lesson copied verbatim, plus this note; it was NOT authored in the
     backport range that landed it. -->

# Secure Credential Handling

**Core principle:** tool call parameters (especially `terminal` commands and `read_file` paths) are VISIBLE in full in the chat. Every session sees every command string. Treat terminal command strings as a public log.

## Hard Rules

### 1. Never write the secret value into a command string

```bash
# ❌ WRONG — password appears as literal text in the tool call
printf 's3cur3-p@ss' > /tmp/passwd_clean.txt
curl -u "admin:s3cur3-p@ss" https://...

echo 'ghp_xxxxxxxxxxxx' | gh auth login --with-token

# ✅ RIGHT — password never appears in tool call text
# Use cat from file in $() — expands AFTER tool call is sent
curl -sk --basic -u "root:$(cat ~/.asus)" https://...

# Read tokens from file via stdin redirect
gh auth login --with-token < ~/.github_token_path
```

### 2. Never use read_file on credential files

```bash
# ❌ WRONG — read_file displays the file contents in chat output
read_file(path="~/.asus")

# ✅ RIGHT — check file with safe alternatives
wc -l ~/.asus              # just count lines
stat ~/.asus                # file metadata only
echo "password saved"       # you know it exists, no need to display
```

### 3. For repeated use, stage to a temp file silently

```python
# Copy credential to temp file ONCE (terminal shows cp command, not content)
terminal("cp ~/.asus /tmp/passwd_clean.txt")

# Then reference via $() subshell on every subsequent command
terminal("curl -sk -u \"root:$(cat /tmp/passwd_clean.txt)\" https://...")
```

**Why this works:** `$(cat /tmp/passwd_clean.txt)` in a terminal tool call shows the file path but NOT the file content. The shell expands it after the command is displayed.

## Defense Layers

Three layers protect against credential leaks in `terminal()` commands:

1. **Behavioral** — this skill + SOUL.md principle on every agent
2. **Pre-commit scan** — `secret-leak-detector.sh` runs in `pre-commit-score` hook, scans staged files for printf/echo + credential patterns
3. **Runtime watchdog** — `secret-leak-watchdog` (no_agent cron, every 4h) scans cron outputs and session files for leaked patterns, alerts via inbox

Set `SKIP_SECRET_SCAN=1` to bypass the pre-commit detector (emergencies only).

### A clean detector run is not evidence until you have seen it FIRE

`secret-leak-detector.sh` prints nothing and exits 0 when it finds nothing, so its
output cannot distinguish "no leaks" from "the scan never matched anything".
Before reporting a change as leak-clean, run a deliberate violation as a POSITIVE
CONTROL and watch it go non-zero.

Build the control from the detector's OWN documented patterns (its header lists
them) — most obvious-looking probes match NONE of them. A bare
`echo "ghp_..."` line is not a finding: that pattern requires a PIPE to a
sensitive tool. One that does block is the inline-credential rule, `curl -u
"<user>:<literal>"`: assemble the literal at RUN time so the committed text is not
itself a violation — a PASTED literal is BLOCKED by this very rule, which is exactly
how you know the control fired:

```bash
curl -u "svc:${CONTROL_PW}" https://your-domain.com/peek   # CONTROL_PW=<literal> → BLOCKED, exit 1
```

So rc=0 with no output means clean ONLY once the control has fired. Report the
two together ("scan clean; control blocks as expected") — a bare "clean" is an
unverified claim, and the probe you invented is a hypothesis about the detector,
not a measurement of your change.

### Secrets never live inside a URL

A config that carries credentials as userinfo in its URL (`scheme://user:pass@host`)
leaks them into every log line that echoes the URL, and bypasses the dedicated
auth field entirely. When you read a URL from a config, strip the authority
(`authority="${URL#*://}"; authority="${authority%%/*}"`) and REFUSE an `@` in
it. Note this shape also trips the repo's PII scanner, which reads the userinfo as
a private host name — that guard false-positives on any authority-shaped
`x:y at host` text, so assemble such a value from fragments in a fixture and
report the false positive rather than deleting the test.

## Pitfalls

### printf with literal secret
```bash
# EXPOSES the password — printf shows the value in the command string
printf 'myP@ssw0rd!' > /tmp/pass.txt
```
**Fix:** `cp ~/secret_file /tmp/pass.txt` — no content leakage.

### Shell `&` in password causes silent truncation
If the password contains `&` and you use inline `$(cat ~/file)`, the shell expansion is fine within `$()`. But if you accidentally paste the password directly into the command, the `&` background-processes the rest. Always use a file reference, never inline.

### Context-echoing edit tools leak secrets from SURROUNDING lines
A `patch`/find-and-replace tool returns a **diff with context lines**. Editing a
comment in a secret-bearing file (`.env`, `auth.json`, an env file) prints the
neighbouring `KEY=value` lines into the chat, even though the edit itself was
trivial. On 2026-10-02 a live provider key reached the session transcript this way,
via a one-word comment rename in `.env`.
- **Never** use a context-echoing edit tool on a file that holds secrets, however
  small the edit. A cosmetic change never justifies touching such a file.
- If such a file genuinely must change, edit without echoing: `sed -i` from the
  shell shows only the command string, not the affected lines.
- Reading the value for a scan: `V=$(sed -n 's/^NAME=//p' file)` in a subshell and
  print **counts** — never the value.

### Never prune a secret-bearing backup with a glob

A tidy-up written as `rm -f .env.bak-*` also matches every PRE-EXISTING backup, not only
the one you just made — and each is a full plaintext copy of the secret set whose bytes
cannot be re-measured once gone. Where the repo ships a retention check, its procedure IS
the rule (the fleet's `env_backup_sprawl`, `KEEP_MAX=1`): keep the NEWEST copy, delete only
NAMED files, and BEFORE deleting list each candidate's KEY NAMES, diff them against the
live file, confirm any key unique to a copy has no live reader, and record each sha256.
Skipping the proof is the violation even when a later sweep shows nothing was lost.

- Do NOT create a backup at all when the change is reversible in place. Commenting a line
  out preserves the value, so a fresh `cp` only adds another full copy to the sprawl.
- Backups are never readers: only the live file is read, so a deletion costs
  RECOVERABILITY, never a running service. State that distinction plainly when reporting —
  it does not substitute for the proof that was skipped.
- A deleted secret value is irreversibly lost. Say so. Do not imply otherwise because a
  surviving copy happens to cover the current keys: "the newest survivor is key-complete
  today" is not "the deleted copies held nothing unique".
- Before declaring loss, search for a stash or snapshot; then report the outcome as
  MEASURED (a hash, a key-name diff), never as reassurance.

### Classify the KEY before suppressing its value — a URL is the diagnostic datum, a token is not

Diagnosing a config failure (which host is the peer, which port, is the key even
present) NEEDS the non-secret values, so a blanket "never read `.env`" is the wrong
rule and leads to guessing. Decide per key:

- **URL / host / port / flag keys** — print the value; it is the datum you are
  diagnosing: `grep -e '^FLEET_BUS_URL=' -e '^FLEET_BUS_FALLBACK_URL=' .env`. Note
  that `grep -E` with an alternation, or any pattern containing `|`, is classified
  write-capable by the shell gate (metacharacters inside quotes still count) — use
  repeated `-e` flags so the read stays lock-free. The same gate refuses `sleep` and
  multi-line `for` loops outright (write-class, refused without a governance lock), so
  a presence survey over several files is one read primitive per file — a single
  `grep -q` per path, or read_file/search_files — never a shell loop.
- **Token / password / credential keys** — print presence only: `search_files` with
  `output_mode='count'` over the file, or `grep -c KEY .env` in the shell, or a
  length, or compare against an expected hash with a tool. Never the value.
- **Verify a bot token's PRESENCE and SHAPE without printing it: one anchored `grep -q`.** A
  Telegram-style bot token is `<digits>:<alnum>_` — `grep -qE '^[0-9]{6,}:[A-Za-z0-9_-]{20,}$' <file>`
  then `&& echo "bot-token shape OK" || echo "not bot-token shape"` prints only the verdict; the
  value never reaches the transcript. A shape mismatch tells you the file holds something else (a URL,
  a bare key) without revealing what — report the verdict, never the content.
- **A `.env.bak-*` sibling holds the same secrets as the live file**, so the same
  classification applies to it — it is a recovery source, not a public file.
- The rule is therefore not "never read the file" but **"know which of its lines
  are secrets"** — and read it with `grep` for the specific keys rather than a
  whole-file read, which both suppresses nothing and floods context.

### Terminal output vs command display
The `terminal` tool shows the `command` parameter in full. Even though this is tool metadata (not standard output), it IS visible to the user and recorded in the session log. Treat it as a broadcast channel.

### Base64 encoding for Basic Auth
When you need HTTP Basic Auth: let curl handle it with `-u "user:$(cat /tmp/pass)"`. The base64 encoding happens on the server side of curl, never in your visible command string.
