---
name: adversarial-verifier
version: 1.0.0
category: software-development
description: >-
  Adversarial verification — systematically attempts to break code BEFORE
  it ships. Covers A0-A5 maturity levels: surface scan, input fuzzing,
  state corruption, dependency sabotage, concurrency attacks, cheat
  detection, invariant violation, and property-based breaking.
pinned: true
related_skills:
  - change-checklist
  - loop-governance
  - agent-contract
---

# Adversarial Verifier — Break Code to Make It Better

**Load this skill during the quality phase of any code change.**

Standard verification asks: *"Does this code work?"*
Adversarial verification asks: *"How can I prove this code wrong?"*

## When to Use

- Before shipping any code change (recommended: A2 for standard, A4 for security-critical)
- During the quality phase (Wave 4) of session orchestration
- As the checker in maker/checker split

## Maturity Levels

| Level | Name | What's Included | Token Cost |
|-------|------|----------------|------------|
| **A0** | None | No adversarial verification | 0 |
| **A1** | Surface Scan | Attack surface enumeration only | ~2K |
| **A2** | Input Fuzzing | A1 + boundary testing + cheat detection | ~10K |
| **A3** | State Sabotage | A2 + state corruption + dependency sabotage | ~25K |
| **A4** | Full Adversarial | A3 + concurrency + invariants + property-based | ~50K |
| **A5** | Certified | A4 + evidence packaging + regression test seeding | ~75K |
| **A6** | False-Done Audit | A5 + swallowed-failure / bare-except / verify-no-fail-path detection; `--dir` sweeps `.py` AND `.sh` | ~90K |

**Default: A2** for standard changes. Use A4 for security-critical. Use A5 for F3 (unattended) agent output. Use **A6** when auditing a script/dir for false-done claims (report-only; not wired into any gate).

## Overview: The 4-Phase Loop

```
Implementer writes code
  → Test suite passes (standard verification)
    → ADVERSARIAL VERIFIER ACTIVATED
      → Phase 1: Attack Surface Enumeration
      → Phase 2: Active Breaking (selected techniques)
      → Phase 3: Evidence Packaging
      → Phase 4: Feedback
  → If findings: Fix → Re-run adversarial → Loop
  → If pass: Code is adversarially certified → Ship
```

---

## Phase 1: Attack Surface Enumeration

Before breaking anything, enumerate the full attack surface. Cover ALL four categories.

### Inputs

For every function/endpoint parameter, list:

| Parameter | Type | Constraints | Failure Modes |
|-----------|------|-------------|---------------|
| `user_id` | string | non-empty, alphanumeric | empty, SQL injection, unicode edge case, max length, null |
| `amount` | integer | 0 < amount < 1000000 | negative, zero, overflow, float, NaN |
| `email` | string | valid email format | empty, no-at-sign, too long, unicode, null |

**Run the `adversarial-verify.py` script** for automated boundary analysis (script lives at `~/.steadfaste-fleet/scripts/adversarial-verify.py`, deployed from the repo at `ops/scripts/quality/adversarial-verify.py` — if the deployed copy is missing, run `bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh` or use the repo path directly):
```bash
python3 ~/.steadfaste-fleet/scripts/adversarial-verify.py --file src/handler.py --level A1
```

**Static detection layers are implemented in the script (2026-08-03):**
- `A2` — input fuzzing + cheat detection + static OWASP patterns (command injection, shell=True RCE, eval/exec, pickle/yaml deserialization, SQL injection via concatenation, dynamic-path deletion, hardcoded credentials)
- `A3` — state corruption + dependency sabotage patterns: `.commit()/.flush()/.save()` with no error handling in the enclosing function (medium), `requests/httpx/aiohttp/urllib` calls with no `timeout=` (medium), `subprocess` with no `timeout=` (low)
- `A4` — concurrency + invariants + property templates: shared mutable global in a threaded file with no lock (high — gate blocker), check-then-delete TOCTOU (medium), division by a param with no zero-guard (medium), bare dict access on a param (low), property-based templates for pure functions (info)
- `A5` — same as A4; evidence packaging via `--output`
- `A6` — same as A5; false-done detection: `cmd || true` / `|| :` / `|| exit 0` standalone (high), `2>/dev/null` on failure-critical commands with no rescue (medium), bare `except: pass` (high), verify/check/validate functions with no failure path (medium). Probe commands (`grep -q`, `which`, `lsattr`, `if`-condition probes, `&&` chains, `$(...)` captures with fallback) are exempt — the exit code is consumed or the fallback is explicit.

Run the appropriate level:
```bash
python3 ~/.steadfaste-fleet/scripts/adversarial-verify.py --file src/handler.py --level A4 --gate
```

**Recovery if the script itself fails:**
- `No such file or directory` → deployed copy missing: run `bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh`, or fall back to `python3 ~/steadfaste-fleet/ops/scripts/quality/adversarial-verify.py ...`
- `unrecognized arguments` → your CLI is too old for `--gate`/`--level A6`: use the repo copy at `ops/scripts/quality/adversarial-verify.py`, which is the newest
- Non-zero exit with findings at `--gate` → treat as a blocked commit; fix the findings (or add inline `# adversarial-ignore: <pattern>` exemptions) — never `--no-verify`

False-positive controls built in: triple-quoted docstring/snippet content is never
scanned (corpus files with PHP/Ruby examples stay silent); string literals and
comments are stripped before threading-evidence detection; inline
`# adversarial-ignore: <pattern>` exemptions work on every pattern.

### State

For every stateful component, list failure states:

| Component | States to Test |
|-----------|---------------|
| Database | Connection lost mid-query, timeout, concurrent write, stale read |
| Cache | Cold start (miss), stale entry, corrupted entry |
| File system | Disk full, permission denied, file locked |
| Network | Connection reset, DNS failure, timeout |

### Dependencies

For every external dependency, list failure modes:

| Dependency | Failures to Simulate |
|------------|---------------------|
| Payment gateway | Network timeout, 500 error, malformed response, auth expired |
| Auth service | Token expired, invalid signature, user not found |
| Queue/Message bus | Send timeout, queue full, message too large |

### Concurrency

Identify race windows:

| Scenario | What Could Go Wrong |
|----------|-------------------|
| Two identical requests | Duplicate, crash, corruption |
| Read during write | Stale data |
| Delete during update | Partial state |
| 1000 concurrent requests | Resource exhaustion |

### Checklist for Phase 1

- [ ] Every function parameter enumerated with failure modes
- [ ] Every stateful component listed
- [ ] Every external dependency listed
- [ ] Race windows identified
- [ ] Results saved for Phase 2

---

## Phase 2: Active Breaking

### Technique A: Input Fuzzing (A2)

For every input boundary, test at and beyond it:

```python
# For a function that accepts 1-100 items
boundary_inputs = [0, 1, 2, 50, 99, 100, 101, -1, "string", None, []]

# For a function that expects valid email
email_inputs = [
    "", "a@b.c", "no-at-sign", "@no-local",
    "a" * 320 + "@b.com", None
]

# For a numeric range 0 < amount < 1000000
numeric_inputs = [
    -1, 0, 1, 500000, 999999, 1000000, 1000001,
    1.5, "not-a-number", None
]
```

**Run the fuzzing script:**
```bash
python3 ~/.steadfaste-fleet/scripts/adversarial-verify.py --file src/handler.py --level A2
```

**🚨 CRITICAL: a static scan returning 0 findings is NOT adversarial verification.** The script is a static analysis pass — it enumerates surfaces but does not execute the function. "0 findings" from `--file X --level A2` means *nothing about runtime boundary behavior*. You MUST ALSO manually execute the function/parser against boundary inputs (including `-1`, `nan`, `inf`, `None`, empty, whitespace, hex, underscores, non-ASCII) and check what it actually returns. Real bugs found this way (2026-07-31, `parse_restart_drain_timeout`): negative → silently clamped to 0.0, NaN → silently 0.0, `inf` accepted, all with no warning because `float()` succeeds. The static scanner reported 0 findings on all of them.

**🚨 A boundary probe of a PUBLISHING CLI must stub the transport first.** Running the real command with a valid-looking input on a live system does not "just test validation" — it performs the side effect. Real case (2026-10-02): a non-ASCII text probe of `agent-reply.py` passed every check and published a signed reply to the live `out_esther` queue, which a running gateway daemon then drained and tried to deliver. Before executing boundaries, monkeypatch the publish/send call (or point the probe at a stub bus) and assert the refusal paths only; make "it published" a deliberate, separately-verified case with cleanup ready. The same probe also showed why static scans are not verification: the whitespace-only case that the static scan called clean was a real unhandled-input bug.

### Technique B: State Corruption (A3)

For every state mutation point, simulate failure:

```python
# After every state mutation, ask:
db.commit()  → what if this throws?
cache.set()  → what if this silently fails?
queue.send() → what if this times out?
file.write() → what if disk is full?
```

**How to test:** Use monkey-patching / dependency injection to replace real calls with failing stubs. Or wrap the call in a try/except and verify the error path.

### Technique C: Dependency Sabotage (A3)

For each external dependency, simulate ALL of:

- Network timeout
- 500 error
- Empty response
- Malformed response format
- Auth failure (token expired)
- Rate limit exceeded

**How to test:** Replace the real dependency client with a mock that raises/spoofs each failure. Verify the code handles each one gracefully.

### Technique D: Concurrency Attacks (A4)

For race conditions, run scenarios:

```bash
# Two identical requests
curl -X POST ... & curl -X POST ... & wait

# Read during write
curl -X PUT ... & curl -X GET ... & wait

# 1000 concurrent requests
seq 1 1000 | xargs -P 100 -I {} curl -s -o /dev/null -w "%{http_code}\n" ...
```

### Technique E: Cheat Detection (A2)

Scan the diff for known cheat patterns:

| Pattern | What to Check |
|---------|---------------|
| Error swallowing | Empty `except:` or `catch {}` blocks over changed lines |
| No-op fix | Test was modified but source was not |
| Fake refactor | Renamed function but old callers still use old name |
| Test relaxation | `toEqual` → `toMatch`, strict → loose assertion |
| Type suppression | `@ts-ignore`, `# type: ignore` over changed lines |
| Assertion drop | Net assertion count in test file decreases |

```bash
# Check for assertion drops in changed test files
grep -c "expect\|assert\|should" tests/old.py  # before
grep -c "expect\|assert\|should" tests/new.py  # after
```

### Technique F: Invariant Violation (A4)

Identify implicit assumptions and break them:

```python
# The code assumes:
assumptions = [
    "user exists in database",
    "transaction is in pending state",
    "cache is populated",
    "third-party API is available",
    "file system has space",
    "clock is monotonically increasing",
    "input is valid (already validated)",
]
for assumption in assumptions:
    violate(assumption)  # what breaks?
```

### Technique G: Property-Based Breaking (A4)

Express properties the code should satisfy and try to falsify:

```python
# Property: sorting returns same-length list
property: len(sort(lst)) == len(lst)
counterexample: sort(non_list) → TypeError ≠ property violation

# Property: idempotent
property: process(data) == process(process(data))

# Property: monotonic
property: timestamp2 >= timestamp1
```

---

## Phase 3: Evidence Packaging

Every finding MUST be reproducible. Package it as:

```json
{
  "finding_id": "ADV-YYYY-MM-DD-NNN",
  "technique": "input-fuzzing",
  "target": "src/handler.py:42-56",
  "input": {"user_id": "'; DROP TABLE users; --"},
  "expected": "400 Bad Request (validation error)",
  "actual": "500 Internal Server Error",
  "reproduction": "curl -X POST -d '{\"user_id\": \"...\"}' http://localhost:3000/api/users",
  "root_cause": "No input sanitization on user_id",
  "classification": "security-injection",
  "severity": "critical",
  "regression_test_template": "def test_rejects_sql_injection():\\n    ..."
}
```

### Severity Classification

| Severity | Meaning | Action |
|----------|---------|--------|
| **critical** | Security vulnerability, data loss, or crash | Block release |
| **high** | Wrong behavior on valid input | Block release |
| **medium** | Wrong behavior on edge case | Fix before merge |
| **low** | Degraded UX, non-critical error path | Fix or document |
| **info** | Design observation, not a bug | Document |

### Checklist for Phase 3

- [ ] Every finding has a reproduction command
- [ ] Reproduction command actually reproduces
- [ ] Severity classified
- [ ] Root cause identified
- [ ] Regression test template provided

---

## Phase 4: Feedback

After adversarial review, update:

1. **Regression test suite** — each finding seeds a regression test
2. **Design rules** — discovered patterns become rules
3. **Attack surface library** — record failure modes for re-use
4. **Implementer brief** — show findings to the implementer

```yaml
feedback:
  regression_tests:
    - test_id: REG-SQL-INJECTION-001
      source: ADV-YYYY-MM-DD-001
      file: tests/regression/test_sql_injection.py
  design_rules:
    - rule: "All user-provided strings must pass through input sanitizer"
      source: ADV-YYYY-MM-DD-001
      file: docs/design-rules/input-sanitization.md
  attack_surface_updates:
    - added: "SQL injection"
      category: input-injection
```

---

## Integration Checklist

### With change-checklist (pre-ship) — MANDATORY

**Adversarial verification is a hard pre-end_change gate (Luke directive 2026-08-04), not advice.** Enforced at three layers:

1. **Pre-commit hook** — runs `--level A2 --gate` on every staged file (A4 for security/guard/hook/enforcer paths), fails closed if the verifier script is missing
2. **Enforcer plugin** — blocks `git commit`/`git push` of `ops/scripts/`, `plugins/`, `skills/`, `hooks/`, `mcp-servers/`, `tests/` until this skill is loaded
3. **change-checklist Phase 1.5** — the agent-level pass

**This layer keys on the TREE, not on your pathspec — a doc-only commit is refused while unrelated
`skills/*.md` edits sit dirty in the working tree.** The refusal names the path CLASS it saw, not the
paths you staged, so do not go hunting for a skills change inside your own commit: a dirty
`skills/` tree is the skill-reconcile pipeline's normal uncommitted state. One `skill_view` of this
skill clears it (credit is kept unless this file's content changed); never stash or clean a peer's or
the pipeline's in-flight edits to silence it, and never `--no-verify`.

Run the gate on every changed script file:

```bash
python3 ~/.steadfaste-fleet/scripts/adversarial-verify.py --file ops/scripts/health/my-changed-script.py --level A2 --gate
# A4 for anything under plugins/, hooks/, mcp-servers/, ops/scripts/manage/,
# ops/scripts/fleet_doctor/, ops/scripts/quality/, tests/, and the
# enforcement scripts themselves (pre-commit-score, fleet-update.sh)
```

If findings are critical/high: block the release.
If findings are medium/low: fix or document before releasing.

**"0 findings" from the static scan is NOT a pass.** A static scan returning 0
findings says nothing about runtime behavior. You MUST ALSO execute the changed
path against boundary inputs and attack its implicit assumptions (Technique F) —
see change-checklist Phase 1.5 for the full verifier step.

### With session orchestration (Wave 4)

Adversarial verification runs in Wave 4 (Quality) AFTER standard tests pass
and BEFORE finalization. If findings:
- Critical/high → block Wave 4 → return to Wave 2 (Impl-Core)
- Medium/low → fix in Wave 4, proceed to Wave 5

### With maker/checker split

The adversarial verifier IS the checker for quality-critical work.
Use a DIFFERENT model for verifier vs implementer (hard requirement).

---

## Anti-Patterns

| Anti-pattern | Why It's Wrong |
|-------------|----------------|
| Running adversarial before standard tests | Standard tests should catch basic failures first |
| Same model for implementer and verifier | Blind spots are shared — defeats the purpose |
| "No findings = no bugs" | Report what was checked and why no failures found |
| Skipping evidence packaging | Unreproducible findings are not findings |
| Concurrency test run once | Non-deterministic — run 3x, report only if consistent |

## Pitfalls

**Question the probe before declaring a bug — it was wrong three times in one
session, and the code was right each time.** A failing assertion usually means the
harness measures the wrong thing. All three were mine: a session id truncated by
splitting on `_`; an epoch integer where the parser expected an ISO timestamp; and
a fixture missing `ttl_seconds`, so the stale-lock purge deleted it before the
argument ran. Each looked exactly like a code defect. Before blaming production
code, verify the probe's own assumptions — input shape, fixture validity,
extraction logic — and re-run with the value the system actually expects.

**A probe that DERIVES an expected value and compares it to the artifact's own output
must reproduce the artifact's exact RENDERING.** The producer printed the figure through
`:.3f` (`$0.350/M`); the probe's extractor carried the parsed JSON float (`0.35`), so a
string comparison failed and reported a defect in correct code. Two rules: compare
PARSED numbers rather than strings, or format both sides through the same spec the
producer uses; and when a claim fails, re-read the claim's own rendering before touching
the code. The same class covers a value the producer rounds, pads, or re-scales — a probe
that reproduces the number but not its spelling is measuring its own formatting, and it
fails loudest exactly where the code is right.

**The probe's ENVIRONMENT is part of the probe — a registry-only verdict is a
verdict about your process, not the artifact.** A validator that resolves names
through a registry (plugins, toolsets, entry points, DI containers) returns
"unknown" for names that are perfectly valid in a real session, because nothing
ran discovery first. Measured: probing toolset validity in a bare interpreter
reported BOTH candidate names invalid, which read as "the config is wrong and
nothing can fix it" — and the "fix" applied on that evidence silently switched
which set of tools resolved (one name resolved 24 toolsets, the other 5). Call the
discovery entry point in the probe *before* the assertion, and when a probe says
two values are equivalent, compare the RESOLVED OUTPUT of each, not a boolean
exit.

**Before reporting a DIFFERENCE between two copies of a thing, prove your
extractor on a fixture.** A capture whose anchors are wrong reports its own offset
as a real delta: a probe comparing a live stored string against the same string in
a source file claimed a 7-character difference that was entirely its regex starting
one field too early. Anchor on an unambiguous boundary (a marker you control, not
"the first quoted line"), parse line-by-line rather than with one nested regex, and
return None for a malformed input instead of a partial value — a truncated answer
reads as a finding. Then drive the parser with a fixture BOTH ways (well-formed
extracts exactly; truncated returns None) and ship that as a committed test; a
probe you retype each time cannot be re-run by the next reader, a test can.

**A test that extracts the code under test with LINE ANCHORS has no contract with the
file it reads.** `sed -n '/^fn() {/,/^}/p'` — or an exact `if`-line +N range — silently
yields EMPTY or truncated text after a reflow, and the test then passes against nothing:
a false green that survives review because every line reads as success. Extract the live
text, then ASSERT it contains every load-bearing token before using it (the initialisers,
the staging command, the call under test, the cleanup) and fail loudly, naming the missing
token. Assert the extracted functions are callable (`command -v <fn>`) before driving them.
When a `case` pattern chains two literals (`*'a'*'b'*`), keep them in DOCUMENT order — a
reversed pair fails against text that contains both. Fixture and extraction recipes: the
`shell-scripting` skill's git-hook-and-fixture-recipes reference.

**A detector whose positive branch has never fired on REAL output is untested — and its
"could not verify" fallback then eats every real finding.** A row detector anchored on the
id shape someone remembered (`^[0-9a-f]{8}\s`) matched NEITHER shape the tool actually
prints (the full uuid, and the bare 8-char prefix), so the check answered "could not
verify" on every run and the defect it existed to catch stayed invisible — while its unit
tests, fed the shape the author had in mind, all passed. Capture the artifact's real
output (BOTH shapes, straight from the live tool, never from memory) and drive the
recognition path with it; and for any check with a fallback verdict, assert the fallback
is reached ONLY by genuinely unrecognized input. A fallback that swallows real data is a
silent pass wearing a warning's clothes — and it hides exactly the class the check was
written for.

**Your own test fixture can be the finding — the gate scans the FILE, not the
intent.** A test that pins a detector by embedding the offending source in a string
literal (an empty `except` body, a `|| true` line, a swallowed command) is read as a
real occurrence and blocks its own commit at HIGH. Assemble the fixture instead of
writing it literally — split the keyword across a concatenation, or build the source
from a line list — so the scanner has nothing to misread while the assertion stays
faithful. Reach for `# adversarial-ignore: <pattern>` only for genuine code, not for
a fixture you can simply stop spelling out.

**A detector that matches on the FIRST body line is a false-positive factory — fix
the detector, not the artifact.** A pattern like `except …: \s*(?:pass|#.*)` cannot
express "and nothing else follows", so a handler whose first line is a comment is
reported as a swallow; moving the comment below the `print` silences the finding and
leaves the rule wrong for the next correct handler. Replace it with a scan that reads
the WHOLE body — walk the block until the indent dedents, then require comment-only
or `pass` — and prove it BOTH ways: the form you removed must still match under the
old rule, comment-only / pass-only / bare-except cases must still fire, and a
re-raising bare handler must stay silent. That is the same evidence shape the static
scan needs for any tightened pattern: a green run proves nothing; only a
demonstrated failure proves the check would notice.

**The gate scans the whole FILE, so touching long-lived code makes its pre-existing
debt YOURS to clear.** Findings are computed over every line of each staged file, not
over the hunks you changed — so editing one function in a large legacy script surfaces
its standing bare `except:`s and its fuzzer noise (a `cfg=None` / `args=None` hit on a
command you never opened) as blocking items, and "no bypass flags" leaves cleanup as
the only way through. Run the scan on the file BEFORE you start editing it
(`--file <path> --level A2`) and either budget the cleanup into the change or choose a
smaller file to touch; discovering this at commit time turns a ten-line change into an
unplanned refactor.

**Severity decides whether it blocks, and the split is bare-vs-typed.** A BARE
`except:` is HIGH (gate blocker) and is a real bug worth fixing regardless: it swallows
`KeyboardInterrupt` and `SystemExit`, so Ctrl-C during the guarded work is silently
ignored. A *typed* handler whose body is only `pass` or comments is MEDIUM — reported,
not blocking. So type the except and put a statement behind it: fixing the four bare
handlers in a 1,300-line CLI cleared the blocker, and each became a stated fallback
rather than a silent one. The detector reads the whole handler body (comment-only or
exactly `pass` counts as empty), so a comment alone does not clear it — the body needs
a statement.

**A refusal is a per-blob verdict keyed by CONTENT, so re-running the close without
changing anything cannot clear it.** Fixing the file produces a new blob that is judged
fresh; a file whose bytes are unchanged keeps its old refusal forever, and the close
reports it as unchanged rather than re-deriving. Two consequences: edit the named file
(the fix IS the new blob), and when a refusal is answered for one file, the next close
judges the NEXT unreviewed blob of the range — expect one round per file rather than one
round for the change. A file whose only problem was an unverifiable CLAIM (a measurement
with no record, a behaviour with no runnable proof) is cleared by pointing it at its
record or its committed test, not by rewording the claim.

**A probe can PASS for a branch it never reached — a false green is worse than a false
red.** The sibling pitfall above is a probe that fails while the code is right; this is
its inverse, and it survives review because every line reads as success. The mechanism
is the COPY's location: when a probe drives the real artifact by copying it somewhere
else and editing one literal per case, the copy's relative paths — `cd "$(dirname
"$BASH_SOURCE")"/../..`, a repo-relative fixture path — resolve against the COPY, not
your repo. The case then exits early (a guard fires on a missing source, the runner is
not found) and the assertions that only check for the ABSENCE of a bad string all pass.
Two rules make it impossible: **pin the working directory explicitly in every case**
instead of deriving it from the copy's path, and **give every case a non-vacuity
assertion beside its behavioural one** — the transcript/output file exists and is
non-empty (`[ -s "$OUT" ]`) — so a case that produced nothing cannot report a pass.
Assert the guard's own exit code too (`rc=2`, not `rc=0`), because an early exit is
exactly what the vacuous path looks like. Measured: a three-case guard probe reported
branches PASS while its copies ran in the wrong tree; the guards were correct the whole
time and the probe was lying, and the FAILs it did report were partly its own fault.

**A second, path-independent mechanism produces the same false green: an early-return
MODE.** A flag whose handler RETURNS before the block you extended — a `--dry-run`
branch, a `--check`/`--quiet` path, an early `return` for a special case — means your
new code never executes, so "driving the change through that mode" proves nothing, prints
a plausible summary, and exits 0. Measured: a new detector was "verified" with `--dry-run`
against a real DB copy, but the dry-run path returned several lines ABOVE the alert
assembly, so the new branch had never run and the green was empty. Two rules close it:
**confirm the invocation actually REACHES the new code** (seed the triggering input, or
drive the real non-dry-run path against a throwaway copy), and **pair every run with a
CONTROL that flips the outcome** (threshold far above the data must go silent; far below
must fire), so "nothing printed" cannot pass as success. A dry-run proves what the code
would do only if the dry-run path contains the code under test.

**A "concurrent" regression whose workers run SERIALLY cannot pin the race it claims — name it concurrency only when the writes truly overlap, and prove RED against the pre-fix code.** A test that spawns two subprocesses calling a shared writer back-to-back (`p1 = run(...); p2 = run(...)`) is a fabrication for a torn-write / interleaved-writer bug: the second process reads the file AFTER the first finished, so the race window never closes and the pre-fix (un-locked, non-atomic) code passes green — the assertion is vacuous and the commit message's "a future revert fails RED" is a false claim the independent reviewer files as HIGH. Drive real overlap with a ready/go barrier (each child creates `<ready>/<pid>` then polls for a `<go>` sentinel; the parent releases both only once BOTH are at the write line), assert BOTH survivors coexist where the bug dropped one, and — because the race is scheduling-dependent and may not collide every run — demonstrate RED separately by driving the SAME barrier against the pre-fix writer and showing it fails (a lone GREEN pass is expected on a race test; the RED harness is what proves non-vacuity). Emulate the barrier portably (file/counter polling) since the stdlib thread barrier is process-local and flock is per-process-fd.

**A differential probe scored against the LIVE artifact becomes a tautology the moment you
ship.** Writing "the before" as the deployed copy, the running daemon, or `HEAD` stops being the
before as soon as the change lands: the deployed copy then IS the fix, so the probe compares the
change with itself and prints success — and re-running it later cannot recover the original
comparison. Pin the baseline to an IMMUTABLE revision and materialise it inside the probe
(`git show <rev>:<path>` into a temp file, or a worktree at the named sha), so the comparison
re-runs correctly forever; then ASSERT the extraction really is the pre-change copy by grepping
it for a symbol the fix INTRODUCED (absent ⇒ the baseline is genuine), because a baseline that
silently starts resolving to the fixed code keeps printing success with nothing to reveal it.
Spend the same probe on a third column: run the pinned baseline, the deployed copy and the
working tree in ONE process against the same fixtures, and require `deployed == working tree`
on every row. That turns before/after into before/after/LIVE, which PROVES the deploy landed
instead of asserting it — the claim a reviewer otherwise files as unverified — and it is the
cheap half of the check, because the expensive half (the fixtures) is already written. Drive all
of it against a THROWAWAY store: repoint the component's state directory at a temp path and
never let the probe read or write live state, or the measurement mutates the thing it measures.

**Pin the baseline as a LITERAL and commit the probe as a TEST in the same range — a baseline that
re-resolves itself is not a baseline.** Deriving "before" from a MOVING ref (`origin/main`,
`HEAD`, `git merge-base origin/main HEAD`) is correct only until the fix is pushed: after that
the ref IS the fix, so the probe compares the change with itself, prints success, and no later
re-run can recover the original comparison. Use a literal pinned sha with an env override for
re-pinning, comment WHY it is a literal, and make two assertions carry the proof: the materialised
copy must REFUSE every case the fix un-refuses (or the corpus was never discriminating), and the
cases that were never broken must keep the SAME verdict in both trees (or you are measuring the
fixture, not the change). Ship it as a test that runs in the range; a transcript only you can
replay is not evidence, and a review window that cannot execute your file will file it
unverified-claim until the captured RUN rides in the range beside it. Parse the failure list for
the DISCRIMINATING count and quote it — "12 checks failed on the pre-fix copy, 0 on the fixed
one" is the shape that proves a corpus bites, where "the tests pass" proves nothing.
**Repointing the state dir does NOT cover a module-level writer that hardcodes a host-global
path — redirect the FUNCTION, not just the directory.** A session-marker function that writes
`~/.hermes/session.id` (or any fixed absolute path) ignores the repointed dir, so a probe that
simulates the module's own hooks (skill_view, begin_change) still clobbers the live file through
the invoked module function. Monkeypatch that function to write into the throwaway path, and
assert the live file's content is byte-unchanged after the probe runs. Sibling trap: when the
probe REPLICATES a writer's raw writes instead of calling it, it must also replicate the
writer's `mkdir(parents=True)` — the module's own function does it, the probe's raw
`marker.write_text("")` does not, and the crash reads as a module bug.
Add boundary cases to the same table while the harness exists — the inputs the existing tests
never drive (a field present but its companion absent, a path that no longer resolves) — because
executing the changed path is the only thing a static scan cannot do for you, and it is where
the second and third faces of one defect surface.

**When the independent reviewer re-judges your change round after round, treat each FINDINGS
verdict as a MATERIAL problem, not just a code problem.** The reviewer reads only what you
assemble, so: (a) put the FULL committed diff in the material — untracked files are invisible
to `git diff`, so `git add -N` (intent-to-add) them first, or the round comes back "not shown";
(b) scope the diff to the committed range (`git diff origin/main HEAD`), because `git diff
origin/main` compares against the working tree and renders a REMOTE that moved mid-cycle as
reverse deletions — the reviewer files that as scope drift / fabrication and the round is
wasted; (c) when a finding is a misreading, answer with the command output that disproves it
AND the requested regression control anyway — the reviewer re-reads the next material, never
your chat, and a bare "wrong" note without a committed test keeps the verdict FINDINGS;
(d) fix → commit → re-review with a note that states what changed and carries the evidence,
never the same note twice (the re-review refuses an unchanged note).

**The review RUNNER is silent on success — the verdict is in the store, not the exit
code.** `ops/scripts/orch-bus/adversarial-review.py --review --cycle-id N --material-file
M` prints nothing and exits 0 on its success path; `rc=0` does NOT mean CLEAN. Read
the verdict from `~/.steadfaste-fleet/data/loop-governance.db` → table
`adversarial_reviews` (latest row per cycle): a `FINDINGS` verdict there is the real
signal. `--review` writes once per cycle (UNIQUE constraint — a second run says
"already reviewed"); after folding findings, re-judge with `--re-review`, which
supersedes the previous findings into history. Two consequences of the store shape:
note-only material (prose, no diff, no committed test) returns `unverified-claim`
FINDINGS — the reviewer judges only what the material carries, so a note-only round
is a blind-window round, not clearance; and each re-review needs the evidence to
advance (a committed test that RUNS in the range, a RED-proof count quoted from the
captured run), because a loop that re-submits the same note keeps the verdict
FINDINGS forever.
