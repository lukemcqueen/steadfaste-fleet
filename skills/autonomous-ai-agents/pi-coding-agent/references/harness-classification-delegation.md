# Making a harness gate delegate its classification (and proving it)

The pattern for `ops/install/harnesses/<h>/extensions/*governance*` after CR4: a
harness-owned write gate must hold **no classification rules of its own** and ask the
fleet's ONE contract for every verdict. Written from the Pi adapter's CR4a/CR4b work so
the next harness (claude-code, codex, …) is a wiring job, not a re-derivation.

## The contract surface you delegate to

```bash
python3 ops/scripts/loop-gov-classify.py '<the whole command string>'
# → JSON: {read_only: bool, sanctioned: <lane>|null, db_mutation: bool, write_reason/…}
```

- It is stdlib-only and spawned per call; it reads
  `ops/services/fleet-governance/write_class.py`.
- The Hermes enforcer spawns the SAME CLI per call, so a harness that delegates is by
  construction consistent with Hermes. Treat the contract as the authority, never
  "the other implementation".
- rc semantics matter: rc 0 with parsable JSON = a verdict; anything else (rc≠0,
  unparsable, CLI absent) = **could not verify → REFUSE**. Do not fall back to a local
  table on the error path — that is how the second implementation survives.
- Cost, measured: **74 ms** per classify call, against the **1276 ms** the lock
  predicate already costs on a write-class call. Quote these when someone objects that
  the delegation is expensive.

## The adapter shape

1. One spawn helper returning a small verdict object (or a typed error), so the mapping
   lives in exactly one place.
2. One mapping function, fail-closed, with a distinct block message per branch:
   - `read_only` or `sanctioned` → allow **without consulting the lock predicate**;
   - `db_mutation` → refuse outright (its own message: the DB, not the lock);
   - otherwise → write-class: consult the lock predicate, which is the gate;
   - classify failure → refuse, and put the reason in the block message.
3. **Delete the local tables** (`READ_ONLY_*`, docker/systemctl sets, compound/curl/env/
   git predicates, `toolNeedsLock`). Leave the deletion visible in the change so a reader
   can see no allowlist remains, and make the guard grep for those symbols.
4. **Keep exactly the RECOVERY recognisers locally, as literals — never as a table:**
   the invocation that CREATES coverage (an explicit-repo `begin_change`) and the repair
   lane (the sanctioned self-update script). A wedged contract fails closed, so these two
   must work with the contract unreachable. Assert both directions: fires under a wedged
   contract; does NOT fire for a relative target, a non-repo absolute path, a shell
   compound, or a copy of the CLI at a different path.

## Rewriting a 400+ line adapter from scratch

- Read the whole file before a wholesale rewrite: the edit tool refuses to overwrite
  content it has not seen in full this session. If paging it is impractical, splice it
  by scripted anchors that assert the start/end markers AND print the resulting line
  count — then re-read the result. Never assume a wholesale rewrite landed because the
  tool reported success.
- Fix the header comment in the same edit: a stale header describing the retired allowlist
  is what makes the next reader re-derive the old model.

## The verifier stub — one stub, BOTH CLIs, tagged calls

The adapter now spawns two things (classify, lock predicate), so an untagged stub makes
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
- Assert the ABSENCE of the local tables by name, so a later "helpful" re-introduction
  fails the guard instead of shipping.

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
