# Push sequence: doctor gate, receipt, unscored close, bare push, verify

The end-to-end order that works for a governed push to the shared fleet repo
(verified: doctor -> receipt -> close -> push -> verify).

## 1. The doctor gate — 0 FAIL, and 401 means HEALTHY

Run `fleet-doctor.py` BEFORE the push (it is an interpreter invocation, so it needs a
lock — open the cycle first). A push requires **0 FAIL**.

- The three external probes (Dashboard / Langfuse / Agent Bus) answer **HTTP 401** when
  healthy — they sit behind nginx auth, so 401 = reachable, NOT a FAIL.
- Warns that carry an existing disposition (skill drift `deferred <owner> since <date>`,
  provider exclusions `deliberate`) do NOT block the push; only FAIL does.
- Deploy-sync `content-current` + all hook-drift checks matched means no
  `fleet-dogfood.sh --force` rerun is needed.
- The doctor is read-only — nothing changes in the repo under it.

## 2. The review receipt — must be REAL, not just CLEAN

A CLEAN verdict alone is not enough: a receipt with an empty `reviewed_blobs` map is
HOLLOW (the review never ran) and must not be trusted. Verify all three:

- `verdict` == CLEAN
- `base_sha` == the push range's base (merge-base with origin/main)
- `tip_sha` == HEAD
- `reviewed_blobs` is populated with per-file content hashes

Find it at `~/.steadfaste-fleet/state/.reviewed-steadfaste-fleet-<tip>.json` for the
CURRENT tip. A receipt found there can already authorize the push — no new close needed.

## 3. Cycle opened only for the doctor closes UNSCORED

If the lock was opened just to run the doctor, close it with
`unscored_reason='read-only doctor gate verification; no repo files changed'` — the
pre-existing CLEAN receipt for the tip still authorizes the bare push. No publish cycle
needed unless the bare push actually refuses.

## 4. Push BARE, then verify with BARE read primitives

The carve-out recognises only a lone `git push origin main`. After the push, the lock is
RELEASED — a verification compound (`git fetch` + `$(...)` + `&&`) is then refused as
write-class with the generic "GOVERNANCE LOCK REQUIRED" block. `git fetch` is write-class
because it mutates refs; `$(...)` is a non-read substitution. The push output itself
(`<base>..<tip> main -> main`) already proves the range, and a successful push updates
origin/main locally — so verify with three separate read-only calls:

- `git rev-list --count origin/main..HEAD`  -> 0 means nothing unpushed
- `git status --short`                       -> empty means clean
- `git log --oneline -1 origin/main`         -> equals local HEAD
