---
name: rename-sweep
description: Fleet-wide term/artifact renames and decommission sweeps.
version: 1.0.0
category: devops
platforms: [linux, macos]
metadata:
  hermes:
    tags: [rename, sweep, decommission, migration, bulk-edit]
    related_skills: [change-checklist, survey-before-action, enforcement-change-safety, cortex-bus]
---

# Rename Sweep — Fleet-Wide Terminology/Artifact Renames

Systematic method for removing or renaming a term, product name, or artifact
across an entire repo (decommission, rebrand, terminology migration — e.g.
the 2026-08-21 legacy-system→mycortex purge: 168 files, 0 residual tokens). The
hard part is NOT the replacement — it is the compound tokens the catch-all
misses, the mangled tokens the guards create, and the deleted-file
cross-references that silently break tests and indexes.

## When to Use

- User says "remove ALL references to X", "rename X to Y everywhere", or a
  product/component is decommissioned and must be purged.
- A handoff/proposal claims a rename is "done" but the branch never landed —
  you must verify and often redo the sweep fleet-side.
- Don't use for: single-file renames (patch it), or docs-only path fixes
  (documentation-auditing covers stale paths).

## Prerequisites

- A governance lock (`begin_change`) — write tools block without it.
- Adversarial-verifier loaded (pre-commit blocks changed `ops/` paths).
- Enumerate the surface FIRST: `git grep -i <term>`, files named `*<term>*`,
  deployed copies (`~/.steadfaste-fleet/scripts/`), cron jobs (`jobs.json`),
  live configs. 200+ matches across 100+ files is normal for a real sweep.

## Procedure

### 1. Classify every occurrence into three buckets

| Bucket | Meaning | Action |
|--------|---------|--------|
| Functional | Keys, var names, service names, CLI commands, DB/role names, paths in code | Replace with the new term (exact tokens) |
| Dead artifact | Files/dirs/skills whose whole purpose was the old term | `git rm` |
| Historical | Dated docs, transcripts, review reports, design comparisons | Rephrase to a neutral descriptor ("the legacy brain"), never the new term |

Delete the dead artifacts FIRST (git rm), then sweep references to them — but
verify a suspected DUPLICATE tree is really a duplicate before `rm -rf` (see
Pitfalls: a copy can hold the only copy of some files).

**There is a FOURTH bucket: GATED — and it is the one you must not sweep.** A completed
migration's own authority docs (the glossary's "known inconsistencies" section, the rename
plan's decision table, the followups doc) record each unfinished item's DISPOSITION, and some
items are explicitly marked gated: changing an identifier needs a scope doc plus operator
review before it lands. Consult that authority doc for every survivor BEFORE editing — it is
also the cheapest work list, because it enumerates the items already classified as
"wording, not renames — safe to fix" and separates them from the gated ones. Sweeping a gated
item is not thoroughness, it is an unauthorized rename: a live unit whose name the operator
has reserved for a reviewed change. Report a gated item as its ONE command, never as a
surprise commit.

**When the operator CLEARS a gated item, the authority doc's disposition must move in the SAME change — and the item's tolerant workaround must be tightened.** The gated list is usually also the work list, so a disposition left reading "gated / rename review pending" after the rename landed is a stale claim in the one doc every future reader consults: the next session re-derives it as blocked, or sweeps it again. Mark each cleared row with what was MEASURED (the new name, the live state, the pushed sha), and re-check the doc's own summary lines — a `Status:` header, a `not yet` section, and any "under review" sentence describing the item you just finished are all the same defect, one level up from the reference you were sent to fix.
  Budget the rename itself as a SWAP, not an edit: write the new artifact, drain the old, promote the new, verify, then remove the old — and keep every CALLER resolving the name so hosts that have not migrated keep working. Then re-run the whole convergence battery and report the count that moved (`N FAILURES -> M`), because the item you just cleared is the one whose check was probably counting against nothing.

Corollary — **do not run a fresh host-wide grep on a finished migration and treat the hits as
the work list.** A completed sweep leaves tens of thousands of legitimate hits in its own
records (dated evidence, transcripts, archives, logs, the migration's own mapping documents,
and every "the retired spelling is X" sentence in a detector). Measure the CONVERGENCE
BATTERY the migration itself defines — its runbook's verify table, the brand lint, the
convergence script — and fix the surfaces that battery flags. A self-invented `grep -r`
re-derives the whole history as "findings" and invites a mass rewrite that would falsify
every record it touched.

### 2. Replacement engine — guards BEFORE catch-all, in one ordered pass

Blind `term → newterm` breaks everything. Use this order per file:

1. **Exact functional tokens** (case-sensitive, applied first): keys
   (`legacy-system_sources_ok`), var names (`V_LEGACY_SYSTEM`), file/service names
   (`import-legacy-system.py`, `com.legacy-system.autopilot`), env vars
   (`LEGACY_SYSTEM_PG_PASSWORD`), issue keys. A word-boundary catch-all
   (`\blegacy-system\b`) MISSES underscore compounds (`legacy-system_search`,
   `legacy-system_legacy_*`, `FIXED_LEGACY_SYSTEM`) — list them explicitly.
2. **Phrase guards** (case-insensitive): "X decommissioned/deprecated" →
   "legacy …", "(X replacement)" → dropped, "X→new" → "legacy→new".
3. **Mode-aware catch-all**: case-preserving replace of the bare word —
   "mycortex" in functional/active files, "legacy brain" in historical files.
4. **Skip surgical files** (register lines, stub removal, service-check
   deletion, test guards) and edit them by hand after the bulk pass.

### 3. Mangle scan (mandatory after the bulk pass)

Guards with spaces mangle compound tokens. Grep for these and fix:

- Space inside a token: `install-legacy sync.sh`, `~/.legacy brain`,
  `com.legacy brain.sync-watch`, `garrytan/legacy brain` (broken URL),
  `main.legacy brain` — re-slug to `legacy-brain`.
- Case-insensitive label guard swallowed a COMMAND: `"Legacy Sync"` guard
  also matched `legacy-system sync --source X` → `"Mycortex Sync --source X"`.
  Scan for title-case command garbles; the CLI command is lowercase.
- Catch-all hit a path that meant the OLD home dir: `~/.legacy-system` →
  `~/.mycortex` (wrong product!) — paths must map to the neutral slug.
- `\bterm\b` misses `term_compound` — the residual grep catches these;
  fix each with an exact-token replacement.
- **A rename landed as TWO SEQUENTIAL sweeps DOUBLES the token in any name that was
  already compound — sweep the repeated token as its own pass.** `hermes-cortex` →
  `steadfaste-fleet` followed by `cortex` → `fleet` turns `hermes-cortex-cortex-bus.service`
  into `steadfaste-fleet-fleet-bus.service`; the same shape yields `mycortex-mycortex`,
  `fleet-fleet`, `steadfaste-steadfaste`. A single sweep can never produce a repeated
  token, so ANY hit is residue — grep `fleet-fleet|cortex-cortex|mycortex-mycortex|
  steadfaste-steadfaste|hermes-hermes` (plus the `_`/`.` spellings) across the repo, the
  deployed tree, the unit dirs AND the cron names. Repair to the SINGLE name (the token is
  the product, not a prefix), and confirm the replacement against the LIVE surface
  (`systemctl --user list-units`, `ls ~/.config/systemd/user/`, `jobs.json`) rather than the
  doc that named it: a doctor's expected-unit list can carry a doubled name indefinitely, so
  the unit it names simply does not exist and the check silently stops covering it.

Finish with `git grep -i <term>` == 0 AND a token-mangle grep
(`legacy brain/`, `install-legacy `, `~/.legacy `) == 0.

### 3b. Sweeping a PATH, not just a bare term

When the target is a file PATH (`~/.dir/old.conf` → `~/newdir/.env`), the
replacement changes BOTH the directory and the basename. A bare-filename
catch-all (`old.conf` → `.env`) then rewrites variable- and call-composed
forms into paths that still aim at the OLD directory:

```python
OLD_HOME / "old.conf"                  →  OLD_HOME / ".env"          # ✗ old dir!
Path.home() / ".dir" / "old.conf"      →  Path.home()/".dir"/".env" # ✗ old dir!
```

Enumerate the FORMS first, then give each its own rule, most specific first:
`$HOME/.dir/old.conf`, `${VAR}/old.conf`, `~/.dir/old.conf`, `%h/.dir/old.conf`,
`Path.home()/".dir"/"old.conf"`, `HOME/".dir"/"old.conf"`, `.dir/old.conf`,
and only then the bare basename.

**A PATH sweep aimed at the home dir must cover the ABSOLUTE spellings too, not just the `~/` form.** A pass that replaces `~/.old` / `.old` rewrites only the tilde spellings; the `${HOME}/.old`, `$HOME/.old` spellings are the SAME physical path under a different token, and a `~/`-grep leaves them untouched — the close reviewer counts them as an incomplete sweep and files a finding. Put every home-expansion spelling in the form list and sweep them ALL in the same pass; then residue-grep each spelling independently.

Finish with the residue grep — the NEW
basename still sitting in the OLD directory
(`grep -rnE '"\.dir" */ *"\.env"'`) — that grep, not the old-name grep, is
what finds these mangles. Dry-run the table and read the plan before writing.

**A file RENAME has the same trap with no path form in it at all.** When the swept token is a
whole path (`docs/templates/skills.yaml` → `skills.yaml`), every site that BUILDS that path
from segments or a variable never contains the token, so a flawless token sweep leaves them
pointing at a file that no longer exists:

```python
template_yaml = REPO / "docs" / "templates" / "skills.yaml"   # survives a token sweep
template_yaml = REPO / "skills.yaml"                          # what it must become
```
```bash
MANIFEST_TEMPLATE="${TEMPLATES_DIR}/skills.yaml"              # survives a token sweep
MANIFEST_TEMPLATE="${REPO_DIR}/skills.yaml"                   # what it must become
```

So the RESIDUE grep must hunt the CONSTRUCTION, not the old token — and it will read clean if
you only grep the old name, because it was clean BEFORE the sweep too. Grep for the last
unchanged segment followed by the basename (`templates.{0,12}skills\.yaml`), for the directory
variable (`TEMPLATES_DIR.*skills\.yaml`), and for the joined-segment form
(`"templates" */ *"skills\.yaml"`). Two consumers were dangling in a nine-reference sweep that
otherwise verified clean; that grep is what found them.

**A THIRD shape survives a path sweep: the BARE-IDENTIFIER import.** When the swept artifact is a
MODULE, consumers that import the module NAME (`from pkg import mod`, `import mod`) carry the token
as an identifier, not a path — no path pattern matches it, the file greps clean, and the damage only
shows at import time: the module fails to COLLECT (`ImportError: cannot import name '<token>'`) and
takes every test in that file down with it. Treat a collection error right after a sweep as this
class's signature, and hunt the identifier forms explicitly — `grep -nE 'import <token>'` plus
`\b<token>\.[a-z_]` for attribute usages — then fix the import AND every call site in that file.
The residue grep for a renamed module must therefore cover the bare identifier, not only the path.

### 4. Deleted-artifact cross-reference sweep

Deleting files breaks things that assert their existence:

- **DOCS-INDEX.md** entries for deleted docs/scripts (remove the rows).
- **Test fixtures** asserting paths to deleted files
  (`test_golden_expected_paths_exist_in_repo` FAILs on stale expected_top3 —
  delete the stale query entry, keep count invariants like "25-30 queries").
- **register() lines** in fleet-update.sh for deleted scripts (remove both
  the line and any update/stub functions that call them).
- **Skills referencing the deleted skill** (governance-sentinel listed
  legacy-system-maintenance) — reword or drop the pointer.
- **Deployed copies**: the deploy COPIES registered files and never DELETES a
  renamed-away one, so a `git mv` leaves the OLD-named file sitting in
  `~/.steadfaste-fleet/scripts/…` and the doctor's `Stale deploy: <old path> —
  not in any register() mapping` lingers (as UNDISPOSED) until you `rm` it.
  Before removing, prove nothing still points at it — `grep -rn '<basename>'
  ops/scripts/fleet-update.sh` shows only the NEW name in the register map, and
  a repo-wide grep finds no live reference — then `rm` the residue; the check
  clears on the next doctor run. Never `rm` a deployed file that IS registered
  (the next deploy restores it and you have learned nothing).

**Not every occurrence is a LIVE reference — committed RECORDS must survive the sweep.**
Evidence captures, transcripts and dated reports quote the old path as the thing that WAS run at
that revision. Rewriting one falsifies a record and breaks the checksum it carries, so exclude those
directories from both the replacement pass AND the residue grep — and PRINT the exclusions beside
the count. A bare "0 residuals" that silently skipped a directory reads as coverage of everything,
which is the same class of over-claim as a stale token left in place. Coverage is also
per-PATTERN-CLASS: a content grep covers content, never filenames, and a content-only lint does
not cover what a future reader can rename — an audit report must either check the filename class
or state explicitly that it did not; an unsourced "every remaining reference is accounted for"
with no bucket list invites the probe that finds the miss.

**A PRINTED remedy is a live reference.** A check or warning that tells the operator to run a command
is held to the same standard as code: if the string names a path that does not exist, the operator
lands on a dead command. Resolve every printed fix/warn path against the DEPLOY MAP's target rather
than the repo layout — deploys flatten and nest differently, so `<deploy>/scripts/manage/<x>.py` can
be wrong while `<deploy>/scripts/<x>.py` is right, in the same file. Sibling printed paths may be
correct exactly as they stand: check each one instead of "tidying" the directory component off all
of them.

**A printed remedy is also DESTRUCTIVE until proven otherwise — it must name the PRECONDITION, not just the command.** A check whose premise is "this artifact is dead weight" prints removal advice that is wrong for the one host shape it never considered: on a Docker host the stale home dir the sweep wanted gone was the bind-mount SOURCE of a running container, so the printed `rm -rf <path>` would have destroyed a live database. The check ITSELF becomes the hazard — it launders a destructive step as maintenance, and the operator following it cannot tell. Before printing a destructive command, resolve the precondition (`docker inspect <c> --format '{{range .Mounts}}{{.Source}}{{end}}'` vs the path) or print the tool that validates it, and give plain removal only for the case actually proven. Fix the message in the SAME change as the sweep: a printed remedy that survives the sweep is live code, and a doctor that instructs data loss is worse than no doctor.

**A doc that ROUTES to a reference file is a live reference too — and a route to a file that was
NEVER committed cannot be repaired by taking the deployed side.** When a skills doc points at its own
`references/<name>.md`, an absent path is NOT the proof: it may be deployed-only, or deleted by the
sweep you are running. Ask git instead — `git log --all --oneline -- '*<name>*'` printing nothing
means the route has been dangling since it was written. Repoint it at the doc that actually covers
that workflow (a sibling skill's reference is a legitimate target; the fleet already cross-references
skills by name), and say in the commit message which doc now carries it. Never author content just
to satisfy a pointer, and never drop the pointer as "stale" without naming its replacement.

### 5. Verification battery

- `bash -n` every changed .sh; `py_compile` every changed .py; validate
  JSON/YAML (deleted files show as FAIL — ignore them, they're gone).
- Adversarial gate A2 on every changed script.
- Run the test suites that touch deleted paths (parity/golden tests).
- Live-service tests fail on deploy-order lag: a running service still
  serves the old label until `fleet-update.sh` redeploys — verify against
  the repo, not the live service, then re-test after deploy.
- `git grep -i <term>` == 0, doctor clean, deploy via fleet-update,
  then push.
- **Run the residue grep against every SURFACE — and know that a home-wide search is
  blind to hidden dirs.** `search_files` reports matches in visible files only and
  silently skips `~/.hermes/`, `~/.steadfaste-fleet/`, `~/.config/`, so a repo-root grep
  reads 0 while the deployed copy, the systemd units and the cron jobs still carry the
  token. Pass each hidden path as its OWN search root, and read a
  `0 matches in visible files, N in hidden or gitignored file(s)` footer as NOT VERIFIED —
  never as a clean sweep.

### 6. Land it fleet-wide — 0 residuals is NOT done

A sweep that only changes files is finished on YOUR host and broken
elsewhere. A fleet-wide rename/config move is done when every other host
converges without a human, and agents can see what changed. Ship all four
with the sweep, in the same change:

1. **An automatic per-host migration** on the update path — make the deploy
   script RUN the consolidation (idempotently) before anything reads the moved
   thing, and make the migration script seed the new location from the old one
   rather than failing when it is absent. A host that still has only the old
   layout must self-heal on the next `fleet-update.sh`.
2. **An enforcement check in the doctor** — FAIL on the new invariant (target
   exists, right perms, old path absent or a symlink to it, and a `fix:` line
   naming the exact script to run). A sweep with no check silently regresses
   the first time someone recreates the old artifact.
3. **A runbook** (`docs/runbooks/<topic>-migration.md`) — the convention table
   (which path is canonical, which are symlinks, which are not ours), how to
   apply on Linux AND macOS, how to verify, the changes to implement, and a
   symptom→cause→fix table. Index it in DOCS-INDEX.
4. **Agent-facing skill notes** — update the setup/troubleshooting skill the
   agents actually load, and fix any prose your own sweep mangled (check every
   line you rewrote reads sensibly; a rename can turn a sentence into a
   tautology).

5. **A per-host file the deploy APPENDS to is never pruned.** A deploy that writes a
   line only when absent (`grep -q '^NEW=' f || printf 'NEW=…\n' >> f`) cannot remove a
   line an earlier release wrote, so a retired name survives every deploy forever and the
   host reads as half-migrated indefinitely (measured: a legacy interpreter line sat in a
   per-host env file through months of deploys). The deploy must REWRITE that file to the
   new invariant — read it, drop the retired lines, write it back — and the doctor needs a
   FAIL naming the retired name with the repair command.

   **A rename that changes an ENV-KEY a store/gate reads must migrate the host `.env` in the SAME
   release — or the reader resolves an EMPTY value and every downstream gate that reads the store fails
   with no red token anywhere.** When the code's env-key changes (`MYCORTEX_MEM_PASSWORD` →
   `MYFLEET_MEM_PASSWORD`) but the host `.env` still carries the old name, the store's resolver finds
   nothing, `psql` says "no password supplied", and a gate that answers off that store (the pre-commit
   reflexion `session_loaded_skill` check) refuses EVERY governed commit on the host — while `git grep`
   reads clean because the sweep renamed the code only. Two checks catch it: grep the host `.env` KEY names
   for the retained family after the sweep (`grep -nE '^MY(FLEET|CORTEX)_MEM_PASSWORD=' ~/<env>` — values
   masked, never printed), and when a gate fails with a "store unreachable" flavor that has no matching
   residual token, test the store's own connectivity (`Store().available()` / `psql` auth) before assuming
   the gate logic regressed. The host `.env` is gitignored, so it is never covered by a repo grep — a
   host-env-key sweep is a separate surface from the repo sweep.
6. **Fix the GENERATOR, not its output — then gate the generator.** When the swept names
   live in GENERATED artifacts (per-harness READMEs, unit files, generated manifests),
   editing the artifact is a no-op: the next regeneration restores the old names. Fix the
   generator's template, regenerate, and commit both. Then add the generator's own
   `--check` to the lint, because a generator whose input was renamed but that was never
   re-run keeps shipping the retired names behind a GREEN repo grep — the generated file
   exists and reads plausibly. A content sweep of generated files is not coverage of the
   generator.
7. **Classify the surviving names, and let only EXTERNAL CONTRACTS survive.** After the
   final release the legitimate keeps are: the converter/forwarder tool that must name the
   spelling it converts, comments describing the migration, and the names a runtime you do
   NOT own injects across the process boundary. Whitelist those BY NAME in the lint; every
   other surviving token is residue. **A vendor's name is only sacred in CONTENT.** When the swept
   token belongs to a third-party product you do not own, our own FILE NAMES are still ours to
   change: the vendor's CLI, plugin name and runtime paths must keep their spelling inside files
   (that is the external contract — renaming them changes no vendor binary, it only breaks the
   call), while a file of OURS named after the product should be renamed to what the file IS.
   State which side of that line each survivor falls on, and expect the content count to stay
   non-zero by design — a sweep reporting "0 residual tokens" on a host with a live vendor
   integration has swept the wrong thing. Report live surfaces separately from test/record ones
   so one repo-wide count does not mix deliberate keeps with real stragglers.

The user WILL ask "will agents be able to implement this?" if you skip 1–7 —
treat that as part of the deliverable, not a follow-up.

## Pitfalls

- **A file rename is not done until the CONSUMER layers that reference the artifact by name are swept — doctor's harness-verify + MCP-wiring checks are the canaries.** Renaming a deployed artifact (an MCP script, a harness extension file) while its registry/verify/installer entries and the per-host MCP registration still name the old path leaves a GREEN repo grep and a RED doctor: `Harness (x)` FAILs on the missing old path, `MCP wiring (y)` FAILs because a registered script path no longer exists. Sweep EVERY layer that writes the name in the same change — `harnesses/registry.yaml`, the verify/governance-check scripts, installer `resolve_ext`/OURS tool lists, tests, docs, skills — plus the per-host `~/.hermes/config.yaml` MCP `args` path (`hermes config set mcp_servers.<name>.args.0 <new-path>`, never a raw config write; hosts converge on next install). Then read the FAIL taxonomy: a checksum FAIL on an edited file is just "not yet deployed," but a harness/`MCP wiring` FAIL is real drift that survives deploy.
  **A verifier that PATH-RESOLVES the renamed artifact is part of the sweep, and it only FAILS on hosts that can execute it.** A harness verifier whose default-under-test path joins `extensions/<renamed>.ts` (or the mjs entry that imports it) breaks at the import on the hosts that have the loader (an npm-managed pi install), while a host without that loader SKIPS before reaching the path — so a LOCAL green (or a SKIP) is not evidence the sweep reached the verifier, and neither is a repo grep that finds no old token in your own files. Fix the verifier SOURCE path AND re-run it on a loader-capable execution; a verifier that silently skips on the host that ran it leaves the class broken for every host that can.
  **A check that ASSERTS a renamed name reports FAIL against NOTHING — it keeps failing while covering zero, which is worse than a green it does not deserve.** A golden-path verifier looped over "expected active" units including a retired unit name; the unit no longer existed, so `systemctl is-active` answered `inactive` and the check went red — while the service it exists to protect was genuinely down and nobody noticed, because a permanent red reads as noise. Sweep every check that asserts an artifact by NAME in the same change, and have it RESOLVE the artifact among the installed spellings (list them explicitly, break on the first that exists) instead of naming one. Two mechanical traps: `list-unit-files <short>.service` returns the LONG name too, so filter with an EXACT match (`awk '{print $1}' | grep -qx "$u"`) and prove it with a prefix-negative probe — `fleet-dashboard` is a substring of `steadfaste-fleet-dashboard`, so a bare `grep` silently selects the wrong unit; and a resolution loop must set a flag/report `none of the known names` when nothing matches, or a missing unit reads as success.
  **The tolerant multi-name resolver is a TRANSITION mechanism with a DEADLINE: when the rename actually lands, TIGHTEN it to the canonical name alone — a check that accepts alternatives cannot detect a regression back to a retired one.** Sweeping the assertion from the dead name to "any of the three installed spellings" fixes the FAIL-against-nothing, but leaves a check that CANNOT FAIL, so it silently tolerates the very drift the sweep existed to remove. Once the artifact is renamed for real, assert the canonical name AND the absence of the superseded one — `is-active`, `is-enabled`, and `list-unit-files <old> | wc -l` == 0 — and let the tolerant form survive only on hosts that have not migrated yet, keyed off their own state rather than yours. Both halves are needed: an active canonical name proves you landed the rename, the zero-count proves you retired the old one. A resolver left tolerant after the migration is the same defect class as the stale assertion, one level up.
  **Assert ABSENCE POSITIVELY — `! -e` AND `! -L` — never as "the old assertion no longer fires".** `[[ -L <p> ]] && [[ $(readlink <p>) = <target> ]]` cannot fail on a half-removed state: a dangling symlink, a real dir left behind, or a re-created artifact all pass it. Assert both negations (`-L` is true for a dangling symlink while `-e` is false, so either alone is a hole), then PROVE the new form discriminates by running it once with the path absent and once with it present. A check that cannot fail is the defect you are replacing.
  **A caller that hardcodes ONE spelling behind `|| true` silently no-ops and reports SUCCESS — sweep the CALLERS, not only the artifact.** An installer's enable/restart/is-active block named a unit spelling the host did not have, every call ending `|| true`: the block did nothing for months and the service was never enabled, invisibly, because the guard that made it "safe" also made it silent. Any `|| true` (or a swallowed `2>/dev/null`) wrapped around a name lookup converts a wrong name from an error into a no-op — resolve the name first, then guard the call. When a service is found disabled AND down, suspect this before suspecting the service.
  **Do the bulk edit with a COUNT-ASSERTING, IDEMPOTENT script — never a blind `sed` loop.** Give every edit an expected occurrence count and REFUSE the whole run on a mismatch, then make it skip an edit whose replacement is already present so a re-run reports "already applied" rather than double-editing. This is not ceremony: it caught two of the author's own miscounts in one pass, and a mismatch is the cheapest possible signal that a file drifted or the pattern is broader than intended. Pair it with `bash -n` / `py_compile` on every touched script, and prefer running the same snippet the production code will run (`bash -c '<snippet>'`) over eyeballing the logic — resolve-and-report beats reading.
  **Rename-aware TEST FIXTURES assert the tool's CANONICAL name list, not the pre-rename spelling.** An audit fixture that registers the old server/extension name (or an installer test that probes preservation through the old name) makes a healthy synthetic host read FAIL once the tool under test requires the new name — and the reverse: a fixture asserting the pre-rename name passes vacuously when the tool no longer writes it. Re-derive fixture names from the tool's REQUIRED/owners list (the audit's required-set, the installer's written-server loop, the preservation probe's canonical names), not from the history of what the names used to be.
- **Renaming an MCP server registration name is a sweep with its own traps** — every name
  writer in one commit (installers, audits, watchdog maps, enforcer text, doctor wiring maps,
  tests), rename-not-add by probe binary, `hermes mcp add` is interactive (pipe `printf 'Y\n' |`),
  and the rename kills the live session's own `mcp__<old>__*` tools mid-cycle (CLI close-out
  with an explicit session_id is the fallback). Full recipe: `references/mcp-server-name-rename.md`.
- **A directory that LOOKS like a duplicate copy is not provably one — diff it
  file-by-file before deleting anything.** The same sub-path appearing twice
  (`<dir>/docs/…` alongside `<dir>/docs/new/<project>/docs/…`) usually means a
  stale copy, but the copy can hold files the canonical tree lacks. Hash both
  trees (`find <a> <b> -name '*.md' -exec md5sum {} + | sort`) and print BOTH
  the duplicate hashes AND the files present in only one tree — in the real
  case 15 of 38 files were byte-identical while **23 existed only in the copy**,
  so deleting on the assumption of duplication would have destroyed the only
  copy of real content. Procedure: merge the uniques up into the canonical tree
  (preserving relative paths — some may land OUTSIDE the subtree you are
  keeping, e.g. a sibling `spec/`), then delete only the residual duplicates.
  The proof is `duplicate hashes == 0` afterwards, not the deletion itself.
- **A prefix-INSERTION sweep is not idempotent — the new text still contains the
  old pattern.** Renaming a bare term never re-matches itself; INSERTING a path
  segment does (`docs/<x>/` → `docs/older/<x>/`), so a second rule in the same
  pass — or any re-run — matches inside the already-rewritten string and produces
  `docs/older/older/<x>/`. Guard the replacement with a negative lookbehind
  (`(?<!older/)docs/<x>/`) or match only the un-prefixed form, then assert exactly
  one pass's worth of change before writing.
- **git stash pop without `--index` silently unstages everything** — the
  staged index is lost; re-stage with `git add -A` before re-committing.
- **A sync tool's AUTO-STASH can reintroduce pre-rename content — classify a
  peer's restored working tree by CONTENT, not by trust.** The git-main-sync
  flow auto-stashes the tree before pulling and pops it after; a stash taken
  BEFORE the rename and restored AFTER brings the OLD tokens back into the
  index/worktree (measured: a staged set reverting `FLEET_DEPLOY_HOME` →
  `CORTEX_DEPLOY_HOME` (STALE retired spelling) and re-adding `CORTEX_*` guidance). When the tree
  then carries a large "peer's staged set" overlapping the merged origin,
  diff the overlapping file's staged content against the merge's version
  before preserving it — the restored side is often STALE and the merged tree
  is authoritative. Prove the WHOLE set's direction cheaply before deciding:
  grep each file's ADDED lines for the old-token family
  (`git diff HEAD -- <f> | grep -cE '^\+.*CORTEX_'`) — when the additions are
  almost entirely old-token reverts, and one file carries another host's
  absolute paths (a foreign `.mcp.json`), the set is stale residue: restore it
  to HEAD (`git restore --worktree -- .`), and a clean
  `git grep <old-token>` afterwards is the proof the repo was already migrated.
  Resolve stash-apply conflicts by CONTENT (the side
  carrying the new names wins, whatever "ours/theirs" label git printed), and
  after integrating, sweep the AGENT-FACING SKILLS for the reintroduced old
  env names: code and docs migrate, but a restored skill snapshot keeps
  teaching the retired tokens, which is the highest-leverage residue (agents
  re-apply the old names from the skill they load).
- **`git checkout --ours/--theirs <file>` during rebase restores the WHOLE
  file from that side** — auto-merged hunks in that file are reverted (a
  `--ours` on install.sh reverted an entire 16-file sweep's changes to it).
  Prefer per-hunk resolution or re-apply and re-verify with grep after.
- **A sibling push can land mid-sweep** (Moses committed Titus's resend
  while the sweep ran). The pre-push dogfood gate then blocks with
  "Deploy sync — HEAD ahead of last deploy". Fix: `git pull --rebase`,
  resolve (the sweep is usually a superset — origin's hunks are fine where
  cosmetic, re-apply yours where they conflict on substance), deploy,
  doctor, re-push. Check `git log origin/main -3` before pushing a big
  change. If `git pull --rebase` refuses on UNSTAGED changes a peer left in
  flight, `git pull --rebase --autostash` carries them through and re-applies
  them automatically — never `checkout`/`stash` the peer's working tree away,
  and never commit their edits alongside your sweep. After the rebase,
  `git status` should still show their edits uncommitted.
- **When history has DIVERGED and your local base carries a local-only commit whose content already
  landed on origin, `git pull --rebase` fails on that commit — replay only your task commits with
  `git rebase --onto`.** Classify the split before touching anything: `git merge-base --is-ancestor
  <your-base> origin/main` (is your base even on origin?), and read both directions — `git log --oneline
  HEAD..origin/main` (what the sibling brought) vs `git log --oneline origin/main..HEAD` (what you
  uniquely have). A reconciler/chore commit can live ONLY on your side while origin received the same
  content through a sibling's differently-shaped commit; replaying it conflicts with no purpose. Skip
  it: `git rebase --onto origin/main <that-commit> main` replays everything AFTER the fork-point (your
  real task commits) and drops the superseded one — do NOT reach for merge. Verify with
  `git rev-parse HEAD origin/main` that only your intended commits sit ahead. `git pull --rebase`
  ALSO refuses outright when a peer/reconciler left an uncommitted churn file in the tree — `git stash
  push -- <that one file>`, rebase, `git stash pop`, and never commit the peer's capture yourself.
- **Attribute a shared-repo commit to a sibling only after verifying the identity — git author is
  metadata, the agent registry is the identity.** An author `<name>@fleet.local` (older commits:
  `<name>@hermes.local`) marks a fleet agent, but "sibling peer" specifically means a registered host; before telling the user "sibling X
  did Y", confirm X is in the operative agent registry (`ops/install/deploy/agent-registry*.json` —
  role + hostname + platform) and that the author matches that agent. Two DIFFERENT siblings can land
  topically-adjacent commits on the same shared config (one depins a reviewer in docs, another
  re-anchors the same JSON); attribute each commit to its actual author rather than lumping them under
  a single label, since the resolution may need to honor one and reconcile the other.
- **Fence corruption is pre-existing, not yours**: the pre-commit fence
  check may flag an unbalanced file you merely touched. Verify at HEAD
  (`git show HEAD:<file> | grep -c '^```'`) before fixing; a dangling
  opener at EOF gets removed, not closed.
- **The word count in PII scans includes pre-existing patterns** — diff
  the flagged lines against what you actually changed before claiming
  your sweep introduced PII.
- **Exclude the tool that PERFORMS the migration.** A script that merges the
  old artifact into the new one legitimately references the old name (its
  idempotency check depends on it). A blanket rename breaks the very mechanism
  you are migrating to — add it to the skip list explicitly, and say so in the
  commit message so a later reader does not "fix" it.
- **Exclude the tool that DETECTS and REPORTS the old artifact.** A checker or
  doctor check whose *message* names the old path must keep that literal — there
  the old name is the SUBJECT of the sentence, not a reference to a path. A
  blanket replace turns `stray ~/old/dir/.env` into a message naming the
  CANONICAL file: a tautology that now misreports which path is wrong.
- **Exclude the skill that TEACHES the sweep itself.** A how-to/rename skill whose worked example uses the old term as the EXAMPLE (a mapping line, a migration command) must be kept out of the blanket sweep: a path-token replace rewrites BOTH sides of its `old → new` mapping to the new term — the mapping inverts to `new → new` and the worked example silently disappears (measured: a device's own rename-sweep example corrupted this way; revert the file and re-exclude it). Pull such a file to a fixed baseline before sweeping, keep it out of the residue grep, and say so in the commit message so a later reader does not "finish" the sweep on it. **Keep it out of the residue LINT too — and expect that lint to re-flag the file long after the sweep.** A gate that greps `skills/` for the retired token has no concept of a teaching reference, so it fires on this file on every run; when the sweep is long finished and the ONLY failure is that reference, the choice between generalizing its sample tokens to the wildcard family form (which does not match a `PREFIX_[A-Z0-9_]+` pattern) and exempting it by path in the lint is an operator gate-scoping call — report it with the one action that clears it, never re-scope the gate yourself and never wave the file through as obviously-fine residue.
  **Nothing re-reddens a finished sweep faster than a later skill-lesson BACKPORT.** A lesson file copied into the repo from the deployed tree carries whatever tokens it was written with, so it can turn the brand lint red long after a green sweep with every host surface still clean — attribute a fresh lint failure with `git log --diff-filter=A --oneline -- <flagged file>` before suspecting the original sweep.
- **A stranded (deployed-only, repo-source-missing) skill you inherit is a PRE-RENAME SNAPSHOT until the grep says otherwise — classify DELETE vs sweep+backport per file before "making it local".** A dir in `~/.steadfaste-fleet/skills/<cat>/<name>/` with no `git ls-files` source is exactly what the deploy never pruned. Classify each: a dir whose frontmatter duplicates a live repo skill (same `description`, a rename runbook documents it) or that teaches a fully-superseded layout is DEAD — delete the deployed dir, ship no backport; a genuinely-distinct skill keeps its value but its body carries the old brand (`~/old-name`, `OLD_*` env vars, `old-<tool>.sh`, `author: Old Brand`), so sweep the tokens to the new spelling, VERIFY each new path/flag/env actually exists (the sanctioned unlock flag is `--<new>-update`, the env `FLEET_DEPLOY_HOME`, the script `<new>-dogfood.sh` — never invent an equivalent), then backport and RE-RUN the brand lint: a reused old env token turns the retired-spelling gate red on the newly added files. `reconcile-stranded-skills.py` will NOT list these — it reports same-file SKILL.md DRIFT (a deployed superset to backport), never a whole dir missing from the repo; find missing dirs with `comm -13 <(ls <repo>/skills/<cat>) <(ls <deployed>/skills/<cat>)` plus `git ls-files | grep -i <name>`.
- **A stale CLI reference in a doc is fixed with the ACTUAL entry point, not the doc's claim — grep the tool's own usage and the dispatcher before writing the corrected command.** `git grep` the alleged subcommand in the real command module; if absent, read the implementing script's own `--help`/usage line and write that invocation verbatim.
- **A clean residue grep does not prove the surviving text is TRUE.** It only
  proves no old token survives. This is the code-side twin of the prose-mangle
  check in step 6.4 — re-read every string the run changed, error/warning
  message strings included, and confirm each still describes what it claims.
- **Tool output can REDACT credential-shaped strings, so a replacement that reports 0 matches for a string you can SEE is a red herring — compare BYTES before believing the file differs.** An env-var name such as `$FLEET_BUS_TOKEN` renders intermittently redacted (e.g. `$CORTE...KEN`) across tool outputs, and trusting the rendered read made a sweep mis-target a replacement for several turns. Assert every replacement count against the RAW read (`txt.count(needle)`), and when any comes back 0, re-read the exact bytes (`repr(segment)` / `needle.encode()`) — the count, not the display, is what proves whether the token is present and where.
- **When the swept term is a REAL WORD (not an acronym/slug), the catch-all renames
  it inside unrelated domain language — and the residue sits under the NEW token,
  so the old-name grep reads clean.** `cortex` is a medical/neurological term as
  well as a product name: a `cortex → fleet` sweep rewrote "auditory cortex",
  "motor cortex", "prefrontal cortex" into "auditory fleet", "motor fleet", … in
  an EEG/BioSignal reference doc — a healthy-looking mangle the old-token grep
  cannot see because the token is gone. Grep the NEW token in NON-code/prose and
  domain-specific files (`skills/health/…`, any doc full of the plain noun) and
  re-read occurrences that were never the product token; better, scope the
  catch-all to the token CLASS (uppercase `CORTEX_*`, the slug `cortex-`
  compounds) and sweep the bare lowercase word only in code/var contexts, never
  in prose. A word-boundary catch-all on a shared English word is the highest-
  entropy mangle class because the residue is invisible to its own proof grep.
- **Renaming a BARE IDENTIFIER (a var/function name) needs a full word-boundary
  on BOTH sides — a space-anchored replace splits assignments from usages into
  NameErrors you introduced.** `term ` (word + trailing space) rewrites `x = …`
  assignments but not `x.attr`, `x)`, `{x}`, or `x.method(…)` usages (no space
  after the token), so the renamed assignment and the untouched usages diverge.
  Rewrite with `(?<![A-Za-z0-9_])term(?![A-Za-z0-9_])`, then AUDIT for split
  files: grep every touched code file for the NEW identifier in an assignment
  position AND a bare OLD identifier, and fix both sides consistently (a sweep
  that changes the same local name across 60+ tests and scripts is exactly where
  this bites).
- **When the swept token is a DIFFERENT abbreviation in some files, don't force
  the target's new name — give the colliding local variable a DESCRIPTIVE
  name.** A token that is the product/CLI name in most files (e.g. `hc` the bus
  CLI) can be an unrelated local abbreviation elsewhere (`hc` = a HealthCheck
  instance, `hc` = hymn count). Renaming those to the CLI's new name (e.g.
  `fleet`) is misleading scope-drift an adversarial reviewer will flag; use a
  name that states the variable's meaning (`healthcheck`, `hymn_count`) instead.
- **Exclude same-basename files in other directories.** `~/.dir/conf.d/old.conf`
  and `~/.other/old.conf` are DIFFERENT files; a basename rule rewrites them
  happily. Guard per-line on the full distinguishing path, and verify the
  genuine ones survived.
- **After a path sweep the repo can still WORK while being wrong.** A symlink
  at the old location hides every missed reference until the symlink is
  removed — so residue-grep the source, then remove the symlink deliberately,
  never assume "the tests pass" means the sweep is complete.
- **A home-dir rename leaves PHANTOM old paths in compiled bytecode — a traceback naming the
  old dir with `??` source lines is `.pyc`, not source.** Python's `__pycache__` caches modules
  compiled before the rename; the bytecode embeds the pre-rename absolute path, so a failing
  test or import after a clean sweep still raises `FileNotFoundError: …/old-dir/…` (or a
  failing test asserts a deliberately-removed constant and reads as a phantom regression).
  Confirm with `strings <file>.pyc | grep <old-path>` — a source grep returns 0 while the pyc
  greps hit — then delete the `__pycache__` dirs: they regenerate on next import, and removal
  is the only fix that makes the phantom disappear. Sweep host-wide, not just in the repo: the
  deployed tree's stale pyc files are what a live traceback actually shows.
- **A home-dir rename leaves venv console-script shebangs pointing at the OLD
  interpreter — every wrapper dies with `bad interpreter` on first use.** A venv
  re-created at the new path still has `bin/*` wrappers whose `#!` line names
  the pre-rename interpreter, so `pytest`, `pip3`, `uvicorn`, … fail with exit
  127 while the venv's own `bin/python3` is fine — and the first tool a
  verification run reaches (pytest) is exactly the one that dies, so the suite
  looks broken before it starts. Immediate workaround: `bin/python3 -m <tool>`
  (the interpreter itself is unaffected). Fix in place, never re-create the
  venv: `grep -rl '<old>/venv/bin/python3' ~/.steadfaste-fleet/venv/bin | xargs
  sed -i "s|#!.*<old>/venv/bin/python3|#!${HOME}/.steadfaste-fleet/venv/bin/python3|"`,
  then re-grep → 0. The sed replacement must be DOUBLE-QUOTED so the shell
  expands `${HOME}` — a literal `${HOME}` can never stand in a shebang (the
  kernel does not expand variables there). Add this to the migration runbook's
  cleanup list; it is a distinct residue class from stale `__pycache__`.
- **A home-dir rename leaves the venv's ACTIVATE scripts pointing at the dead path — sourcing them
  sets `VIRTUAL_ENV` to a location that no longer exists.** Fixing console-script shebangs does NOT
  repair `activate{, .fish, .csh, .bat, .nu}`, which embed the venv path used at creation; the venv
  then activates into a ghost. Repoint all five in one pass with backups (`sed -i
  's#<old>/venv#<new>/venv#g'`), re-grep → 0, and PROVE activation end-to-end FROM the activated
  shell: `$VIRTUAL_ENV` resolves to the new path, `python -c 'import sys; print(sys.prefix)'`
  matches it, and one real call runs through the venv interpreter (a psycopg import or a fleet
  function) — a grep-0 proof shows file text, never that sourcing works. In the same pass purge
  ORPHANED bytecode (`.pyc` with no matching source beside its `__pycache__`, venv and data trees
  excluded) and report the count honestly — an honest 0-orphan result is a finding, not a skip.
- **Deployed launcher SYMLINKS silently survive a directory rename and break every cron that calls them.** A `~/.hermes/bin/<tool>` symlink whose target still points into the renamed home (`~/hermes-cortex/…` after the tree became `~/steadfaste-fleet`) makes the cron fail with "CLI not found at <path>" while the symlink itself exists — the target is dead, so `-f` / `-x` on the link fails. The sweep surface includes symlink TARGETS, not just files: `find ~/.hermes/bin -type l -exec readlink {} + | grep <old-home>` finds them; re-point with `ln -sfn <new-target> <link>`. A "not found" error on a path that exists as a symlink is a dead-target signature, never a missing-file assumption.
- **A background result can be SUPERSEDED — check it is the latest run before
  acting.** A long test/deploy run finishing late reports the tree from when it
  STARTED. Two completion notices can disagree (an older 7-failure run landing
  after the fixed 5-failure run). Compare against the current HEAD and re-run
  the pair/suite if in doubt; never report a stale FAIL list as the state, and
  never "fix" what a superseded run complained about.

- **`git mv` needs the destination's PARENT directory to exist, and the error names the SOURCE.**
  `git mv a/b/c a/b/bin/c` answers `fatal: renaming 'a/b/c' failed: No such file or directory` —
  pointing at a file that is right there. `mkdir -p` the new directory first. Once the rename is
  staged, the OLD path can no longer appear in a pathspec (`git add <old>` / `git commit -- <old>`
  → `pathspec '…' did not match any files`): stage/commit the live paths, or omit the pathspec and
  let the staged rename carry the deletion.
- **`git diff --cached --name-only` collapses renames to their NEW path — a
  pathspec commit of a rename sweep silently leaves the deleted sources staged
  and uncommitted.** When you commit with `git commit -m … -- $(git diff
  --cached --name-only)` (the name-your-paths gate route), rename detection
  drops the deleted `old/…` entries from the list, so HEAD still contains them
  and the old dir survives the commit. Collect the pathspec with
  `--no-renames` (`git diff --cached --name-only --no-renames`) so deletions
  are included, then verify after the commit that `git ls-tree HEAD
  -- <old-dir>` is empty and `git status` is clean.
- **A `git commit --only -- <pathspec>` on a RENAME is only atomic when the pathspec names BOTH the old and new paths — listing just the source name commits the deletion and leaves the new file staged-but-absent from HEAD; naming just the NEW path is the mirror failure — the add commits while the retired path's deletion stays staged, so `git status --short` keeps showing `D  <old path>` and HEAD goes on serving the retired filename.** Rename detection pairs a delete+add, but `--only` builds a temporary index from the named paths: a pathspec containing only `ops/scripts/manage/old.py` carries the deletion and NOT the add of `new.py`, so the commit lands "delete old" while `new.py` stays staged and the tree is broken (its consumers point at a file HEAD lacks). List old and new together in the same `--` list; then verify all three — the new file IS in HEAD (`git show HEAD:<new-path> >/dev/null`), the retired path is GONE from it (`git ls-tree HEAD -- <old path>` empty), and `git status --short` is EMPTY. That last check is the only cheap tell: a non-empty status after a rename commit means the other half is still staged, while `git status` reads as "one rename" either way. `git log --stat -1` should read as a 100% rename, not delete+orphan-add.
- **A renamed FILE and the TEST that targets it must land in the SAME commit, or the TDD Iron-Law gate refuses the later one.** If a rename is split across two commits — a test updated to reference `new.py` in commit A, then `new.py` itself added in commit B — commit B triggers "TDD IRON LAW VIOLATION — new production code without a test", because the gate requires the test file in the SAME diff as the new file. Make the rename atomic (file + test + refs in ONE commit); if you already split it, `git reset --soft` back and re-commit as one pathspec commit listing both rename paths plus the test.
- **A launcher or executable moved into a subdirectory needs its self-relative module resolution
  changed in the SAME commit.** See `shell-scripting` → "Moving an executable": without it the
  script silently runs a different tree's module through its known-path fallback, and every test
  that runs the installed copy still passes.

- **A green doctor does NOT mean a home-directory rename ran.** Renaming a live
  deployment's dirs (`~/hermes-cortex` → `~/steadfaste-fleet`, `~/.hermes-cortex`
  → `~/.steadfaste-fleet`) ships a guarded migration script + a golden-path
  verifier, but deploying the code does not execute the rename. Verify on the
  host: `FLEET_DEPLOY_HOME` still unset ⇒ `fleet-update.sh` still defaults to
  the OLD `~/.hermes-cortex`; no transition symlink yet; the old dirs are real
  dirs, not symlinks. Those symptoms mean "the code landed, the rename has NOT".
  A host that still runs everything off the old paths is not a failed rename —
  it is a host that is correctly NOT yet migrated.
- **The local-dir rename is gated: dogfood host FIRST, fleet in a SEPARATE rollout
  cycle, and the code-default path change is held back until the fleet migrates.**
  A rename plan written for one dogfood host (verifier named `verify-rename-
  <host>.sh`) deliberately does NOT apply to the rest yet. Before "finishing" a
  rename on any non-dogfood host, check the plan's rollout step: it may mandate
  esther-green first and a separate fleet dispatch, with the deploy default in
  `fleet-update.sh` (`FLEET_DEPLOY_HOME="${HOME}/.hermes-cortex"`) deliberately
  unchanged until every host has migrated (so the 4 agents' next deploys stay
  consistent).
- **Confirm the repo rename landed by `git ls-remote` on BOTH the old and new
  URLs returning the same HEAD** — GitHub auto-redirects the old name, so equal
  HEADs prove the native rename happened and the old URL is an alias, not a
  second repo. But note the renamed repo's HEAD can be AHEAD of a given host's
  last pull; pull to current before running any migration script so you deploy
  from the latest version.
- **Never run a home-dir migration under an in-flight deploy writing to that same
  dir.** A `fleet-update.sh` mid-run is reading/writing `~/.hermes-cortex`;
  moving the directory out from under it breaks both the deploy and the rename.
  Wait for the deploy to finish (poll its log for `UPDATE_EXIT=0` and the doctor
  verdict) before `migrate-home-dirs.sh`. `migrate-home-dirs.sh` also refuses to
  run from inside a source dir (`cwd` guard) — run it from a stable workdir. A migration script documented as `sudo bash <script>` must resolve the INVOKING user's home, not `$HOME` — see `shell-scripting` → `references/exit-status-and-sudo-home.md`.
  - **Copying a LIVE datastore is not a migration — quiesce the writer first, and verify the copy by COUNT AND SIZE, treating any mismatch as INVALID rather than close enough.** A TSDB/blob store mounted into a running container keeps writing during the copy, so the destination is a mid-write snapshot with a different file count and byte total than the source you measured a moment earlier (measured: 134 files/1.1M read from the source, 457/4.0M landed at the destination). Never reconcile that with "roughly the same" — compare both figures and abort on disagreement. And NEVER leave the partial copy in place: a half-populated destination is worse than none, because the next migration run reads it as already-migrated and the data loss only surfaces later. Remove it, say so, and confirm the SOURCE is still intact and the consumer still serving from it — the source is the only copy you actually have until the swap verifies.
    **A root task you cannot `sudo` may still be reachable through GROUP membership — check the identity before reporting it impossible.** `sudo -n <cmd>` answering "a password is required" is an ABILITY gate, not an authorization one: operator approval does not unlock it, and the vault rule forbids typing a password. Before concluding a root step is blocked, read `id -nG` for groups that confer root-equivalent power on the host (the `docker` group can mount `/` and act as root inside a container; `lxd` similarly) and test it with a harmless read. Report the distinction plainly when handing over: "an ability gate, not a policy gate" tells the operator exactly why their authorization did not help, and which one command or credential would.
- **`install-crons.sh` regenerates the bridge/bus units but NOT the Hermes-owned
  gateway + dashboard units — hand-patch those, or the golden-path "0 old tokens"
  unit scan stays red.** After regenerating units with `FLEET_DEPLOY_HOME`
  overridden to the new path, `grep -Rl '\.hermes-cortex' ~/.config/systemd/user`
  still returns the `fleet-gateway.service` + `hermes-cortex-dashboard.service`
  live units (plus the gateway's `default.target.wants` symlink), which the cron
  installer never writes. Rewrite their `ExecStart`/`WorkingDirectory`/log paths
  to the new deploy-home directly. Discrimination that matters: the verifier
  greps the DOTTED deployed-home token (`\.hermes-cortex`), so a bare repo-path
  token (`%h/hermes-cortex`, no leading dot) is ALLOWED through the transition
  — it resolves via the symlink; only the dotted token must reach zero.
- **A golden-path verifier FAIL can be a host-layout difference, not a rename
  regression — verify the service by port/process before treating a unit-state
  FAIL as a break.** A verifier written for the dogfood host assumes a service
  runs as a systemd unit; the same service can run as a loose process on another
  host with its unit never enabled (`systemctl --user is-enabled …` → disabled,
  pre-existing). Before calling the rename failed on an `inactive` unit check,
  confirm the service is actually alive its own way (`pgrep -f <server>.py`,
  `curl -fsS` to its port → 200) and note the difference as an environmental
  host difference, not a regression.
  **Never narrate a state you did not measure before your change — "inactive by design" is a claim, and a unit that has NEVER RUN looks identical to one you deliberately stopped.** `systemctl show <unit> -p ExecMainStartTimestamp` returning EMPTY proves it has no start time at all: never enabled, never started. Its absence is then UNFINISHED WORK, not a safety posture. Separate the three states explicitly — never-started (`is-enabled`=disabled + empty `ExecMainStartTimestamp`), intentionally-stopped (a start time present, plus a documented reason), running — and read the unit's own header comments and any `ExecStartPre` guard for the REASON rather than inferring intent from `is-active`. Getting this wrong in a record is the stale-reference defect in another costume: it teaches the next reader that a missing capability is deliberate.
- **Residual old-name tokens are CLASSIFIED, never blanket-swept.** After the bulk pass, the leftover tokens in NON-record files fall into two classes: FUNCTIONAL keeps (one-release shim files, doctor checks that verify the deployed legacy name still works, the enforcer's dual-accept regex, restore/migration utilities, a legacy exception flag the enforcer still accepts) and DOCUMENTARY stragglers (a prose line whose sibling on the same line was renamed, a docstring still naming the pre-rename function or command). A blind word-sweep of the residue breaks the migration contract it exists to preserve — the close reviewer flags exactly the documentary class, file by file, and passes the functional keeps. Fix the flagged lines precisely, never the keeps.
- **A template being clean does NOT prove the generated STATE file is clean when the generator
  refuses to overwrite.** A setup-style generator (`setup-agent-registry.sh`) exits early when its
  target already exists (`if [ -f $TARGET ]; then exit 0`), so a state artifact created BEFORE the
  rename keeps the old tokens (`repo_path: ~/hermes-cortex`, `doctor_path`, `tool_scope`)
  indefinitely — the repo template greps clean, `git grep` reads 0, and an agent resolving a
  peer's repo path via the bus registry gets a deleted directory. Sweep the state file ITSELF
  (force-regenerate by removing the target, or patch the JSON in place) and have a check assert
  the ARTIFACT's content, not the template's.
- **A generated state artifact carries the whole NAME FAMILY, not just the bare product token — a bare-token grep reads 0 while the family survives.** A product rename usually renames the subsidiary names too: `hermes-cortex`→`steadfaste-fleet` also turned `update_method: cortex-update`→`fleet-update` and `doctor_path: .../cortex-doctor.py`→`.../fleet-doctor.py` inside the SAME agent-registry.json. Grepping the artifact for `hermes-cortex` alone reads clean after the path fix while `cortex-update`/`cortex-doctor` still teach the old family — the "0 residuals" claim is per-pattern-class, and this class is the family. Enumerate the family shapes from the template's canonical values BEFORE patching (`repo_path`, `update_method`, `doctor_path`, `tool_scope` here), replace each by exact token with an asserted per-shape count, then verify per-AGENT that no shape remains (walk the parsed JSON, not the text).
- **After a repo/product rename, the agent's OWN identity and instruction files keep teaching the
  old name — they load every session and are invisible to repo greps.** `~/.hermes/SOUL.md` (the
  mission line naming "the shared hermes-cortex repo"), `memories/MEMORY.md` and
  `memories/USER.md` (a "only hermes-cortex repo is ours" boundary), and `data/TODO.md` (a
  `cat ~/.hermes-cortex/...` load instruction) all carried the pre-rename name after the sweep
  finished. When the operator asks "will anything still confuse agents?", survey those
  agent-facing surfaces IN ADDITION to config.yaml / jobs.json / MCP scripts — and classify the
  deliberate STALE-path literals (verify-rename-local.sh, migrate-home-dirs.sh, fleet-set-origin.sh,
  the doctor's stale-home check, the transition `hc` shim) as KEEPS, never as residue.
  Fix MEMORY.md / USER.md through the MEMORY TOOL, not a file edit: USER.md entries live in the
  `user` target and MEMORY.md in `memory`, patches must match the entry text VERBATIM, and a batch
  is all-or-nothing — a wrong target or a stale quote fails the whole batch. When a batch refuses,
  read the on-disk memories file for the exact current text, then split per target; verify by
  grep-counting the old token in the file afterwards (the tool reports the patch, the grep proves
  the file).
- **A transition shim is a DEADLINE, not a fixture — when the operator declares the migration
  done, remove the shim and every layer that registers it in the SAME change.** A compat alias
  kept "for one release" outlives its purpose and keeps the old name alive: the file, its
  register line, brand-lint fixtures, and any skill lesson teaching "keep the alias" must all
  be inverted (transition alias REMOVED) in one commit, or agents keep recreating it from the
  docs. The definitive completion proof is destructive and operator-driven: delete the old
  artifact (shim, folders) and re-run the whole battery — a green old-name grep is not proof
  the old path is not still load-bearing somewhere bytecode or config names it.
  **A transition SYMLINK retires the same way, and the order is REPOINT → PROVE → REMOVE — never
  remove-then-hope.** Before deleting an old path, repoint every LIVE reader and prove no reader
  remains: grep the deployed tree for code/config references (excluding logs, `state/`, `data/`
  archives and dated evidence), check no unit/cron/nginx config names it, confirm nothing has it as
  `cwd` (`ls -l /proc/*/cwd | grep -c <old>`), and confirm any running container's bind-mount SOURCE
  names the REAL new path rather than resolving through the symlink. The readers a repo grep misses
  are: the DEPLOYED tree's host-local configs (NOT in the deploy manifest), a config `argv` whose
  target was ALSO renamed one directory deeper (fixing the path PREFIX alone still leaves a dead
  path — validate the whole path against the live tree, and expect the MIDDLE segment to be the
  stale part), and a symlink consumed as a container mount SOURCE, which is safe to delete only
  because the mount already names the real path. Record the removal as REVERSIBLE (`ln -s` restores
  it) and state that no data was moved — that is what makes "remove it" a defensible instruction.
- **A residue grep that matches CONTENT cannot see a FILENAME — enumerate the filename class separately and guard it in the lint.** A brand lint whose patterns are all content (`ops/scripts/<old>/`, `scripts/<old>.py`, `\b<old> <verb>\b` invocations) leaves every file NAME carrying the old brand untouched: live tests named `test_<old>_*.py` whose docstrings already say "Tests for `<new>`" pass the whole battery — only the name is stale (measured: three `test_hc_*` files survived a hermes-cortex→steadfaste-fleet sweep whose lint was 5/5 green). Sweep filenames with a name-based pass (`find tests -name 'test_<old>_*'`, `git ls-files | grep -i <old>`), migrate every reference that names them (evidence-runner subprocess lines, comments pinning "pinned by tests/<old>.py"), then ADD a filename guard to the lint itself (`find ... -name 'test_<old>_*'` fails the suite) so the class cannot silently return. Content coverage does not imply name coverage — say which one the verification actually checked.
- **A WRONG-BUT-PLAUSIBLE spelling of the product's own name is a residue class no sweep created — every old-name grep reads clean, and only a deliberate near-miss search finds it.** A file can carry a misspelling that was never a sanctioned name (`<product>-steady-<ts>.bak` when the product is `steadfaste`): no migration retired it, so the old-token grep, the residue lint and the brand lint all pass, and the next reader treats it as an accepted spelling. Sweep for it explicitly — enumerate the near-miss family from the name's own syllables (a truncation, a homophone, a dropped/added suffix) and search the NAME class as well as content (`find . -iname '*<nearmiss>*'`, `git ls-files | grep -i <nearmiss>`), never a content-only grep. Then fix it NARROWLY: when the near-miss is also an ordinary word used correctly elsewhere ("steady state", "holds steady"), a blanket replace mangles legitimate prose — rewrite the name-like uses and the FILENAMES only, say so in the commit, and note the change in whichever committed record invoices the old string (state which occurrences are pre-rename, or the record keeps naming a file that no longer exists). A user correcting the product's SPELLING is a sweep trigger, not a one-off typo — and it is a naming-agreement signal, so do not explain it away with a guessed etymology.
- **A residue COUNT is inflated by every KEEP that CONTAINS the swept term — anchor the family pattern, and check the guard's CASE.** A swept term that is a SUBSTRING of a deliberately-kept sibling is the normal shape (`cortex` inside `mycortex`, `hc` inside a longer word), so a loose pattern counts the keep as residue and overstates the work: the family pattern `CORTEX_[A-Z0-9_]+` matches the `CORTEX_` inside `MYCORTEX_COMPOSE_DIR` and `_MYCORTEX_CACHE`. The fix is a left boundary a word character blocks — `\bCORTEX_`, equivalently `(?<![A-Za-z0-9_])CORTEX_` — because the character before that `C` is itself a word character, so the keep no longer matches. The same trap survives a negative-lookbehind guard whose CASE does not match the family's: a guard written `(?<!my)` never fires against the `MY` in `MYCORTEX_X`, silently re-inflating the count it was added to prevent. Report counts as `N raw - M keep-substring` and NAME the keep, so a reader can check the subtraction instead of trusting the total.
- **"Where are we with the migration?" is answered by MEASURED SURFACES, never by a plan's status header.** A rename lands in commits, package dirs, unit names, cron entries and per-host env files; the plan / runbook / followups docs keep whatever status line they were written with (`Status: PLAN - not started`, `Release 2 - not yet`, `IN PROGRESS since <date>`) long after the landing, so reading them reports the migration backwards. Measure, then report with the source named: `git log --oneline` (did each sweep land, and when), the renamed package/script dirs, the unit names under `~/.config/systemd/user/`, the cron names in `jobs.json`, and a COUNT of the old spelling in each host's `.env` (grep names only, never values). Scope the answer to the hosts actually measured and say which ones you did not reach — a single-host measurement is not a fleet-wide claim.
  **A doc whose status header contradicts the landed state is a FINDING, not context** — the same class as a superseded "kept"/"deferred" row. Patch the header and any `not yet` / `not started` section in the sweep's own commit (see `references/env-namespace-rename.md` section 6), or the next reader re-derives work that is already done.
- **Replace a measured FIGURE by VALUE across the whole file, never by the sentence you happened to
  be editing — a doc that states the same count twice must move BOTH.** A doc test asserting the new
  numbers asserts them where its own grep lands; a second paragraph carrying the OLD pair sails
  through green, and the close reviewer files the contradiction as an inconsistency YOUR range
  introduced. After any count change: `grep -n '<old value>' <doc>` and reconcile every hit, then
  report how many occurrences you moved. Re-measure the underlying map with the doc test's OWN
  parser rather than trusting the doc's arithmetic — a half-updated figure is exactly the failure
  the test exists to prevent, and a passing test does not prove the doc is consistent.
- **An exemption token is PER-LINE — it must sit on the same line as every reference it
  protects, and the sentence must stay on ONE physical line.** A lint that ignores lines carrying a date token (a migration-record line) judges
  each line independently: wrapping a long reference onto a continuation line moves the token
  off the flagged line and the lint fails with no text change. Keep the token on every line
  that names the old path and re-run until the whole surface is 0 — the clean count is the sum
  of the per-line decisions. When fixing a flagged record, write the sentence as a single
  un-wrapped line so a re-flow can never separate the date from the old-path token again.
- **Live systemd units are part of the sweep surface — and the generator does NOT repair them.** The deploy's orphan-sweep deletes old-named deployed scripts; any live unit whose ExecStart names them fails en masse (one renamed bridge-run script took down 26 generated bridge units at once). Generators that wrote those units SKIP existing ones, so re-running the generator changes nothing. Hand-patch the unit files (new script path + renamed `--script` names), `systemctl --user daemon-reload`, `reset-failed`, then assert 0 failed units and the timers active.
- **A swept repo can still run new code under OLD-named live systemd units — measure the systemd namespace separately, and expect the renamed unit's import to be coupled to a bytecode-only shim.** After the repo/env/deployed-scripts all carry the new name, `old-bus.service` / `old-gateway.service` / `old-bridge-*` can keep firing the migrated module (`fleet_bus.server`, `fleet-bus-bridge-run.py`) under the old unit file; the doctor does NOT flag a working unit, so a green doctor is not proof the unit namespace is swept (`git grep` of 0 old tokens covers content, and `ls ~/.config/systemd/user/` / `systemctl --user list-unit-files` is the only list that covers unit FILENAMES). Renaming a live unit is usually COUPLED: its `ExecStart` still imports `old_pkg.server`, which only resolves because a bytecode-only `core/old_pkg/` dir (`__pycache__/` + no `.py`) survived — so removing the shim without renaming the unit breaks the unit's NEXT restart. Delete the shim and rename the unit in the SAME change, and flip with no outage: create+enable the new unit first, `stop` the old, `start` the new, verify the port's health, then disable+remove the old + `daemon-reload`.
  **When the two units SHARE A LISTENING PORT you cannot start-new-before-stop-old — that order fails to bind, so accept a short gap and verify the port immediately after.** Write the new unit (byte-identical but for the name), `daemon-reload`, `disable --now <old>`, `enable --now <new>`, then assert `is-active`+`is-enabled` AND a health probe on the port before removing the old unit FILE and reloading again. The old unit's `default.target.wants` symlink is cleared by `disable` and the new one's created by `enable` — confirm both, since a stale `wants` symlink leaves the retired unit resurrecting on next boot. Hardcode nothing in the callers: leave install/update scripts RESOLVING the name so they keep working on a host that still carries a legacy spelling. Where one of the old units is the gateway the agent session runs through, that restart is operator-only (an agent cannot restart the gateway it runs inside) — hand that unit to the operator. Re-running a bridge GENERATOR while the old `old-bridge-*` units are still enabled makes every migrated job fire twice: disable the old timers before enabling the new ones, or accept a brief pause rather than a double-fire.
- **Closing a large rename range is a long governed grind — budget for it, and only the lock-owning session can drive it.** The `end_change` blob-close loop judges ~4 blobs per wave (one 240s window), so a 350-file range is ~90 serial waves (an hour-plus), not minutes. Verdicts are content-keyed: blobs already CLEAN are never re-judged, so each further swept commit only adds its own new blobs to the grind. The per-blob reviewer REFUSES the close on any documentary straggler it finds — fix the named file (a content change re-opens only that blob), commit, call `end_change` again; the loop continues from where it stopped. A subagent CANNOT grind it: a child session's `end_change` with your task_id finds no pending cycle in its own session and mints empty MOVE_ON cycles (ledger pollution) instead of judging — the loop only advances from the session that holds the lock.
  **A close-gate FINDING may be stale — recorded against an OLDER blob than the current tree — verify the current content before grinding a fix.** Verdicts are keyed to blob content, so a finding the reviewer filed against a pre-fix version (evidence citing a duplicated var, a `CORTEX` literal, a mangled comment) can describe code your later sweep commits already corrected. Before fixing a named finding, compute the file's current sha (`git hash-object <file>`) and look up its verdict in the review store — if the current sha has no verdict (or a CLEAN one), the finding is stale and the file may need no change at all; re-emit the close to have the gate re-judge the changed blobs. Checking `blob_reviews` against `git hash-object` first separates the real remaining defects from the historical ones and stops a grind that would otherwise "fix" already-fixed files.
- **A close-gate finding can be CURRENT but its RECOMMENDATION mechanically wrong — verify it against the live function before adopting.** The per-blob reviewer audits the DIFF with quotes stripped, so its "revert to the original form" and "restore the removed line" suggestions can be wrong or even break the test (it asked to restore a duplicate fixture line that the converter demonstrably does not dedupe — restoring it fails the idempotence assertion the test exists to check). Before adopting a recommendation, run the test against the LIVE function (extract it into a harness with `sed -n '/^func()/,/^}/p' <src>`, add the `warn()` stub, feed the proposed fixture) and adopt only what holds; when you deviate deliberately, say so in a test comment so the re-review sees intent instead of re-flagging the deviation.
- **A blanket rename damages code and tests in PREDICTABLE shapes — audit for all of them, not just residual tokens.** (a) DEAD SUBSTITUTION: placeholder-`sed`/template code whose placeholder the sweep renamed away replaces nothing, and may read a STALE duplicate copy of the artifact — a sweep that fixed the kept template copy but not the consumer's source path leaves the installer consuming the un-swept copy (which can still hardcode a per-user absolute path). Point consumers at the kept copy and drop the dead substitution; flag an out-of-range stale copy as a separate issue rather than growing the range. (b) DUPLICATE COLLAPSE: a two-name fallback tuple `("LEGACY_X", "NEW_X")` collapses to `("NEW_X", "NEW_X")` when the legacy name matches the replacement — the lookup silently checks one var twice and error messages duplicate the name; grep for doubled tokens. (c) CONVERSION TESTS: a test that exercises a converter must keep the OLD spelling in its FIXTURES — blanket-renamed fixtures make it test a no-op — and a "OLD dropped" assertion must grep for the OLD spelling (renaming the pattern to the NEW token inverts it into always-fail). Stale headers and labels ("X ↔ X" tautology, "mirror" labels on a conversion) read as fabrication findings on re-judged blobs — fix them in the same commit as the fixtures.
- **The close-loop window has NO rename detection — a git-mv file reads as a BRAND-NEW file, and that refusal is un-fixable in content.** The per-blob reviewer materialises a rename pair as delete+add and judges the add as "new file added to a rename task" (fabrication/scope-drift). Every fix commit re-emits that blob and re-audits the SAME artifact, so feeding changes to a renamed file is a loop that does not converge. The resolutions that terminate: (a) commit metadata + an in-range authorization/evidence record (a committed note that the renames are `git mv` token-swaps and which names are intentionally deferred, with the operator's one exception) for scope-drift findings, (b) operator acceptance of the tooling limitation for the pure new-file artifact, and (c) fix the REVIEWER'S CONSTITUTION when the findings are the reviewer's own blindness, not your content — see the pitfall below. Do NOT keep re-emitting the blob hoping for a fresh verdict on the artifact.
- **A reviewer-constitution edit is the terminating resolution for a rename-range review flood — and it is an enforcement-layer change in its own right.** When the per-blob reviewer keeps filing the renamed files' PRE-EXISTING teaching as unverified-claim/fabrication ("new file, unverified install claims", "file teaches the old brand") and its recommendations drift into renaming live contracts, the loop does not converge no matter how much evidence you paste — each rereview clears 2 blobs, each close pass re-judges the next batch under the same blind rules. The fix (governance-closeout's "fix the reviewer's constitution"): add a rule to the reviewer prompt template — `docs/templates/adversarial-reviewer-prompt.md` (ORCHESTRATOR-ONLY) AND its deployed copy `~/.steadfaste-fleet/templates/` (the reviewer reads deployed-first; the two must be byte-identical), in the same commit. The rule shape that works: "a renamed file's pre-existing content is CONTEXT, not a claim — judge only what THIS range changed about it (old-brand tokens swept, STALE labels correct, renamed identifiers consistent); the keep-list authority doc (e.g. docs/rename-followups-*.md) is the contract, and tokens it documents as deliberately kept (a live short-name family, a separate live product name, a deliberately-kept service name) are NOT findings." The template's text is sha256-fingerprinted as the rules revision, so ANY template edit re-sends every previously-refused blob under the new rules — that is the unblock. Plan-review the template change first (it is enforcement-layer), and note that the new rule must NOT weaken the existing fabrication/unverified-claim standards for content the range actually authored.
- **Never put a rename-provenance claim in a renamed file's DOCSTRING — the window reads it as fabrication.** A header comment "renamed from `<old>` via git mv" contradicts the window's new-file view ("the diff shows ADD, the claim says rename") and is refused even on the exact wording that cleared once. The rename record belongs in the commit metadata (`git log --follow`) and an in-range evidence doc — point the docstring there, or say nothing about the rename at all.
- **The close reviewer audits renamed scripts' LEGACY internals, and each fix re-opens that file's whole re-audit.** Renamed .sh/.py that predate the sweep get their pre-existing error-swallowing, unverified claims, and external docstring references raked in full — and fixing any one re-emits the blob, re-auditing the rest. Batch the concrete fixes (real trailing-newline, missing dependency pre-check, swallowed `2>/dev/null`, docstring cites to sibling files the window cannot verify) into ONE commit per file, make docstrings self-contained with NO cross-file citations (the window cannot verify a sibling file), and stop after the concrete ones — the deterministic artifacts will not clear.
- **A gate's KEEP-LIST goes stale the moment the migration lands — sweep it in the same change.** A reviewer constitution, brand lint, or allow-list that still names the swept family as a "deliberate keep" is a gate that AUTHORIZES the exact drift it exists to catch: the close reviewer passes the residue, and the residue lint stays green. The only legitimate keeps after the final release are the EXTERNAL CONTRACTS (names a runtime you do not own injects across the boundary), the converter tool itself, and dated records — whitelist those BY NAME and let everything else fail. When a family is renamed, grep the gate surfaces for its name as part of the sweep; a keep entry is not neutral documentation, it is enforcement.
- **A residue lint must prove it is not blind — and must never swallow its own failure.** Three cheap properties, each of which has been the difference between a real gate and a green tick: (a) ASSERT the surfaces it greps exist — a missing directory or a renamed search root returns no matches, which reads as a clean sweep over nothing; (b) PLANT the exact shape in a temp fixture and require a hit — a detector that never fires is indistinguishable from a clean tree; (c) never `2>/dev/null` the grep — a failed search reads as zero residue. Scope the lint to the INSTRUCTION surface and NAME the excluded directories (dated records, plans, design rationale) beside the result, so the coverage claim is checkable rather than implied.
- **Red tests are residue too — and a rename-caused stale test can end up testing NOTHING.** Two mechanisms worth sweeping: a test that patches a RETIRED module attribute (`c.OLD_HOME = tmp`) silently CREATES a new attribute while the code reads the renamed one, so the test then exercises live host state and its verdict means nothing (the check reads the real host — the failure detail names real paths, which is the tell); and tests asserting retired log markers or strings go red and STAY red unnoticed when no runner references them (a test file nothing invokes is not coverage). Before declaring any failure pre-existing, reproduce it in a pristine worktree of the range base (`git worktree add --detach <tmp> HEAD`, same interpreter, same command, both sides) — most rename-caused failures are the test encoding the OLD contract, and rewriting them to the new one converts a long-red suite green. Remove the temporary worktree when done.
- **A bulk pass must exclude BINARY artifacts and NEGATIVE-ASSERTION tests — both look like ordinary text files to `grep -rl`.** A Python sweep run over `grep -rl <term>` picks up `__pycache__/*.pyc` (a text write corrupts the bytecode) and any test asserting the old term is ABSENT (`assert "oldterm" not in raw`) — replacing the token inside that assertion deletes the regression guard and turns the test into a permanent fail, or worse a no-op that now asserts the new name. Exclude `__pycache__` from the edit pass (delete and regenerate, never rewrite) and keep negative-assertion tests verbatim; after the pass, `git status` reveals the binary files you accidentally touched — revert them immediately.
- **A host's agent name in a shared repo is a sweep trigger, and the fix is a GENERIC name + host-derived identity, never another host's name.** When the operator says a name "is NOT CORRECT" in committed code/docs/config, relocating one host's references to another host's name just moves the bug. Docs and prose get a generic label ("the Claude Code agent"); config (e.g. `.mcp.json` env, installers) reads identity from the host's canonical `agent.env` at runtime with a generic fallback; the only surviving literals are the negative-assertion tests guarding against regression.
- **A blanket sweep silently breaks the detector's own NEGATIVE FIXTURE — restore the PLANTED token, not the lint.** A lint that proves it is not blind by planting the retired spelling in a temp fixture and requiring a hit gets its plant RENAMED by the same catch-all (the planted `OLD_X=` becomes `NEW_X=`), so the negative test then plants a legitimate token the detector rightly ignores and reports "the lint is BLIND" on a healthy gate. The lint's own grep PATTERN usually survives (the regex literal `OLD_[A-Z0-9_]+` is not itself a match), but the planted string is — after any bulk pass, grep the negative fixtures for the retired spelling and restore the plants.
- **A token-pattern sweep misses three shapes by construction — enumerate them in the residue grep.** (1) EXTENSIONLESS files (a git hook with no suffix) are skipped by `*.py`/`*.sh` include globs; (2) the asterisk PROSE form — a doc that says "set your `OLD_*` vars" survives because `*` is not in the token class `[A-Z0-9_]`; (3) the sweep's own REGEX LITERAL in the lint (`OLD_[A-Z0-9_]+` as a pattern string) is not a match. Fix each class with its own grep, never a re-run of the same pattern.
- **Before choosing the REPLACEMENT token, grep for it — if it already means something else, pick a specific name.** A mechanical `OLD_HOME → NEW_HOME` can collide with a pre-existing `NEW_HOME` convention meaning a DIFFERENT thing (user home vs deploy home across a dozen scripts). Verify the proposed target's current meaning; on a collision, disambiguate per concept (`NEW_USER_HOME`, `NEW_DEPLOY_HOME`, `NEW_REPO_HOME`) — the standard is ONE specific name per meaning, never one generic name for two. A rename that folds two concepts under one token is a naming bug the sweep itself introduces.
- **When the thing being named is a FAMILY, name it as a PREFIX family so the whole set is enumerable in one scan — a per-instance name that happens to be unique is not a convention.** The tell that a family has no convention is that the same concept carries several ad-hoc spellings, so the survey (step 0) of any N-instance config must count them before you pick one: the spellings in the tree ARE the evidence of what to unify, and the registry doc (`docs/env-vars.md` and siblings) is the authority to extend, never to bypass. Prefer `<NOUN>_<ITEM>_<KIND>`-style prefixing of the CANONICAL primary name (`PRIMARY_TOKEN`, `PRIMARY_TOKEN_<NAME>`) over `<NAME>_PRIMARY_TOKEN`, because a prefix family lets a gate assert "every member of this family holds a distinct VALUE" with one anchored scan and no hand-maintained list. Finish by applying it: rename the instance in the live env, repoint the config's reference in the same change, and re-run the resolver/guard that consumes it — a family renamed in the doc but not in the host env is a reader resolving an EMPTY value. Name the family in the SAME commit as the first member you move, or the next member invents a fourth spelling.
- **A residue lint's FALSE POSITIVE is fixed in the lint, not by renaming the artifact it over-matches.** A substring marker (`"_CANDIDATES = ["`) flags a legitimate prefixed list (`_ENV_CANDIDATES` = host env-file paths, not the repo-resource list the check exists to catch). Word-bound the marker (`\b_CANDIDATES\s*=\s*\[`) and keep the artifact; renaming the variable to dodge the marker hides the check's over-matching and is a probe fix in the wrong layer.
- **A sweep that touches the enforcement chain (plugins/governance-enforcer) commits it, then every LATER commit is blocked by the DOGFOOD deploy-sync gate** ("deployed copy differs from committed repo source") until the enforcer is deployed — the sanctioned unblock is the full `fleet-update.sh`, never a manual copy. Budget the deploy before the next commit, or land the enforcer change separately and deploy it immediately.
- **Commit a large sweep in LOGICAL CHUNKS (source → tests → docs), not one giant commit — the operator's explicit preference.** Per-chunk commits keep each blob reviewable by the close gate and give the operator checkpoints to react to; when a deploy gate blocks one chunk, the rest can still land and the deploy happens once.
- **A host-wide core.hooksPath fires the fleet pre-commit inside pytest temp repos and REFUSES bare/AGENTS.md-less commits — isolate the suite with a session-autouse GIT_CONFIG_GLOBAL fixture.** Point `GIT_CONFIG_GLOBAL` at a minimal config (identity only, no hooksPath) so throwaway repos commit freely; the fleet repo is unaffected (its hooksPath is repo-local), and hook-behaviour tests opt back in per-repo (`core.hooksPath = …/hooks`). This one fixture clears the whole class of temp-repo setup failures that look like a dozen unrelated test bugs.

- **`git fetch origin` is write-class and trips the lock gate — don't pre-check
  for new commits with it.** Opening a full governance cycle just to see whether
  the remote moved is overkill; `git rev-parse origin/main` reads the last
  fetched ref and the pull itself fetches. If you must compare before opening a
  cycle, read the lock-free primitives (`git rev-parse HEAD origin/main`,
  `git status -sb`) and treat that `behind N` as "open the cycle and pull", not
  a reason to fetch first.

## Verification

- `git grep -i <term>` returns 0 (tracked tree).
- Token-mangle grep returns 0.
- Tests that assert paths/fixtures pass.
- Deployed copies clean; doctor shows no ❌; push landed on origin.

See `references/legacy-system-to-mycortex-2026-08-21.md` for a worked example:
token list, guard table, every mangle class with its fix, and the
concurrent-push rebase sequence. See `references/package-rename-with-shim.md`
for renaming a python package with a one-release compatibility shim.