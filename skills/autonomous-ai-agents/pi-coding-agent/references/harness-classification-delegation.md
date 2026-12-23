# Making a harness gate delegate its classification (and proving it)

A harness-owned write gate holds **no rules of its own**. The whole decision (what a
command is, which repo it writes in, whether a lock or a review receipt covers it, the
refusal text) is `ops/scripts/lib/write-gate.py`; an adapter translates the harness's
event for it and blocks with its message. See "The interactive write gate" in
`docs/design/agent-interop.md` for the event contract.

## The adapter shape

1. One mapping from the native event to the normalized one. Resolve a path exactly as the
   host's own tool does (`~`, `file://`, relative to the session's cwd), or the gate
   checks a different file from the one that is written.
2. One spawn of the gate, in its own process group, with a limit above the gate's worst
   case. rc 0 with a parsable `allow`/`deny` = a verdict; anything else = **REFUSE**.
3. **Keep exactly the RECOVERY recognisers locally, as literals — never as a table:**
   the explicit-repo `begin_change` and the sanctioned self-update script, used only when
   the gate or its classifier cannot answer. Assert both directions: fires under a broken
   gate; does NOT fire for a relative target, a shell compound, or a copy of the CLI at a
   different path, nor against a refusal the gate decided.

The shared gate asks `loop-gov-classify.py '<the whole command string>'` for
`{read_only, sanctioned, db_mutation}`. Treat that contract as the authority, never "the
other implementation".

## Rewriting a 400+ line adapter from scratch

- Read the whole file before a wholesale rewrite: the edit tool refuses to overwrite
  content it has not seen in full this session. If paging it is impractical, splice it
  by scripted anchors that assert the start/end markers AND print the resulting line
  count — then re-read the result. Never assume a wholesale rewrite landed because the
  tool reported success.
- Fix the header comment in the same edit: a stale header describing the retired allowlist
  is what makes the next reader re-derive the old model.

## The verifier stub — one stub, BOTH CLIs, tagged calls

The gate spawns two things (classify, lock predicate), so an untagged stub makes
"the predicate was never consulted" UNPROVABLE.

- Serve both paths from one stub and append a tagged line per invocation
  (`CLASSIFY <cmd>` / `LOCK <repo>`); assert on the tag, not the total count.
- Drive the stub by VERDICT, not by command name: an env knob
  (`GOV_STUB_CLASSIFY=read|sanctioned|db|write|garbage|rc3`) lets the same corpus
  exercise every mapping branch, including the two fail-closed ones (malformed output,
  rc 3). A corpus keyed to specific commands silently stops covering a branch when the
  contract's rules move.
- Snapshot the LOCK call count before an exempt/allowed case and require it UNCHANGED —
  "not blocked" also passes for a gate that consulted governance and got rc 0, which is
  the opposite of the property being claimed.
- Replace the gate itself with a fake for what only the adapter can get wrong: the exact
  event it sends, and exit 2, garbage, no output, a hang. Let the failing fake print an
  `allow`, so an adapter that ignores the failure is caught.

## The parity driver — one corpus, both implementations

`verify-classify-parity.mjs` shape (rc 0 = all agree, 1 = divergence, 3 = could not
verify):

- A corpus of `{command, expected verdict class}` entries covering every branch, both
  directions of each previously-known drift, and the sanctioned lanes.
- Make the lock predicate ALWAYS refuse in the stub: then an `allow` verdict can only
  have come from the classification, which is the claim under test.
- For each case, run the adapter's REAL gate (stub `pi`, synthetic `tool_call`) and the
  real contract; require identical verdicts, and require the expected invariant about
  which CLI was consulted.
- Print a per-case line and a final tally (`N/N cases agree`); a count, not just a pass,
  so a corpus that fails to run whole is visible.

**Prove the corpus bites.** Materialise each PRE-change artifact from git and require the
driver to FAIL on it, naming the cases that diverge. Pinned literals, not refs: a
baseline read from `origin/main` becomes the fixed artifact the moment the change is
pushed, and a pin that cannot bite is not a pin. Two baselines is the useful minimum —
the immediately-previous adapter (catches the drift this change closes) and a historic
one (catches the longer-standing drift, in both directions).

## Wiring the other harnesses (the coverage half)

- `ops/install/harnesses/registry.yaml` is the single source of harness knowledge; each
  harness declares whether it has a governance gate and names its verify step.
- **A gate must be VERIFIED or DECLARED.** A harness with no gate declares the gap with
  a concrete reason and what it would take (a probe of its interception API, the
  transcript of the attempt) — a silent gap reads as coverage that does not exist.
- Keep `generate-harnesses.py --check` green and the registry's verify lines pointing at
  real repo paths (verifiers live in the repo and are run from it; the deployed source
  is the adapter, not its verifier).
