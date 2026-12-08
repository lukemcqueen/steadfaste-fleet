# Runbook: Blocklist Cleanup & DDoS Relaxation — Implement on Each Host

**Date:** 2026-08-08 · **Author:** Esther · **Status:** Implemented on Esther, pending fleet
**Why:** Legitimate users on Kustos/Gisu/Joseph were being blocked — Luke got
kicked off after refreshing a dashboard a few times in a minute.

---

## TL;DR — the four changes

| # | Change | Commit | Agent action |
|---|--------|--------|--------------|
| 1 | DDoS rate-limit bursts relaxed (rates kept) | `dc8d47f2` | Manually apply nginx templates (anti-tamper — agents CANNOT) |
| 2 | Scanner adds ONLY fail2ban-confirmed abusers | `1bb98896` | `fleet-update.sh` deploys the new scanner |
| 3 | Scanner never re-adds allow-listed IPs | `95933111` | `fleet-update.sh` deploys |
| 4 | Evidence-based blocklist classifier (new tool) | `95933111` | Run on Joseph (primary discovery host) |

**Template changes are MANUAL-only** (Luke 2026-08-08: all templates are
manually installed to prevent agent tampering). Only `blocked_ips.add` is
agent-writable. Do NOT attempt to edit nginx templates from an agent.

---

## 1. DDoS burst relaxation (nginx templates — MANUAL)

**Problem:** `limit_req zone=auth rate=5r/s burst=10 nodelay` + `limit_conn 10`.
A dashboard is an SPA: one refresh fires 15-30 parallel requests, blowing the
burst; `nodelay` converts excess to instant 503 = "kicked off."

**Changed in repo templates** (`ops/install/deploy/nginx/`):

| Knob | Before | After |
|------|--------|-------|
| `zone=general` burst | 40 | **150** |
| `zone=auth` burst | 10 | **40** |
| health burst | 10 | **40** |
| `limit_conn conn_limit` | 10 | **50** |
| **Sustained rates** | 20r/s, 5r/s | **unchanged** (this is the DDoS catch) |

**To apply on a host (manual, needs root):**
```bash
sudo cp ~/steadfaste-fleet/ops/install/deploy/nginx/hermes-zone-defs.conf /etc/nginx/hermes-zone-defs.conf
sudo cp /tmp/hermes-services-processed.conf /etc/nginx/sites-available/hermes-services.conf
# or re-run fleet-update.sh to regenerate, then:
sudo nginx -t && sudo nginx -s reload
```
`nodelay` is kept deliberately — excess past the (larger) burst still 503s,
so true floods are still shed instantly. Only the burst tolerance changed.

---

## 2. Scanner: only true abusers (AUTO — deploys via fleet-update)

**Problem:** the old scanner added ANY IP with ≥10 req/60min — no
discrimination. One legit dashboard refresh = 15-30 requests = tripped it.
99.9% of the 19K-entry list is volume-only suspects, never fail2ban-banned.

**New behavior** (`ops/scripts/manage/nginx-security-scanner.sh`):
- Volume-threshold path **removed entirely**
- **fail2ban bans are the sole auto-source** (real attack evidence)
- Reads rotated fail2ban logs (`.log.1`, `.gz`) so history isn't missed
- Allow-list guard: reads `/etc/nginx/allow-ips-manual.conf` (exact + CIDR)
  and skips allow-listed IPs before appending

**Agent action:** none beyond normal `fleet-update.sh`. Verify after deploy:
```bash
grep -c "volume" ~/.steadfaste-fleet/scripts/nginx-security-scanner.sh  # expect 0 hits on old code
grep -c "_is_allowed_ip" ~/.steadfaste-fleet/scripts/nginx-security-scanner.sh  # expect 1
```

---

## 3. Allow-list guard (AUTO — in the same scanner)

The scanner now respects `/etc/nginx/allow-ips-manual.conf`. This file is the
**manual, agent-tamper-proof** surface — agents may READ it but never edit it.
Legit office/VPN/user IPs belong there (human-managed).

Confirmed office IPs removed from `blocked_ips.add` source (commit `95933111`):
the four entries that had been allow-listed (see `/etc/nginx/allow-ips-manual.conf`
— real addresses are kept out of this public repo, PII rule).

---

## 4. Evidence-based classifier (NEW TOOL — run on Joseph)

**Purpose:** answer "which of the 19K blocked IPs are real abusers vs
volume false-positives?" WITHOUT deleting the bad ones.

**New script:** `ops/scripts/manage/classify-blocked-ips.sh`
(registered in fleet-update.sh, deploys to `~/.steadfaste-fleet/scripts/`)

**Run on the host with the fail2ban ban evidence — Joseph is primary
discovery, Gisu/Kustos second/third** (Luke 2026-08-08):
```bash
bash ~/.steadfaste-fleet/scripts/classify-blocked-ips.sh
```

**Output (review-only — NEVER edits or deploys anything):**
- `blocked_ips.confirmed` — fail2ban-banned IPs (STRONG evidence, KEEP)
- `blocked_ips.review` — volume-only suspects (WEAK evidence, review/remove)
- Console summary: strong/stale/weak/allow-listed counts

**Classification tiers:**
| Tier | Evidence | Verdict |
|------|----------|---------|
| STRONG | fail2ban ban in log history | KEEP |
| STALE | banned then unbanned (IP recycled) | review later |
| WEAK | volume-only, never banned | removal candidates |
| ALLOWED | in allow-ips-manual.conf | excluded (never blocked) |

**Result on Esther:** 19,176/19,190 entries (99.9%) are WEAK — volume-only.
Real classification must run on Joseph (that's where the bans are).

**After review, removing confirmed-false-positives:**
```bash
# 1. Confirm the IP is truly legit (user report, office range, etc.)
# 2. Add to /etc/nginx/allow-ips-manual.conf (manual, human action):
#      allow X.X.X.X;   # reason
# 3. Remove from blocked_ips.add source AND stage the removal manifest
#    (ops/install/deploy/nginx/blocked_ips.removals) naming exactly the
#    removed IPs — the pre-commit append-only guard refuses any shrink
#    without a matching manifest (2026-12-08):
grep -vE '^(X\.X\.X\.X)$' blocked_ips.add > /tmp/b && mv /tmp/b blocked_ips.add
echo 'X.X.X.X   # reason for removal' >> blocked_ips.removals
# 4. Commit + push (agent can do this — blocked_ips.add is agent-writable;
#    stage BOTH blocked_ips.add and blocked_ips.removals in the same commit)
# 5. The deploy-time generator strips allow-listed IPs automatically
```

**Safety net:** fail2ban stays armed. Any IP removed from the static list
that is actually attacking gets re-banned automatically within minutes. The
static list should hold only confirmed abusers; fail2ban handles the rest.

---

## Agent implementation checklist (per host)

- [ ] `git pull origin main` + `fleet-update.sh` (deploys scanner + classifier)
- [ ] Verify scanner no longer has volume path (grep above)
- [ ] Run `classify-blocked-ips.sh` — review output, do NOT auto-delete
- [ ] NEVER edit nginx templates or allow-ips-manual.conf (manual domain)
- [ ] Only `blocked_ips.add` is agent-writable — and only for confirmed abusers

---

## Execution log — 2026-08-13 fleet prune (Esther)

**Trigger:** Luke — "prune the blocked IPs; it was set too aggressively, too
many good IPs captured."

**Keep-set (git-evidence technique):** `git diff 95933111..HEAD --
ops/install/deploy/nginx/blocked_ips.add` added-lines = every IP the fleet
pipeline added since the 08-08 pollution fix. Those are fail2ban-confirmed
bans from moses/joseph/kustos/gisu (the pipeline's only post-fix source).
Result: 19,983 → 836 IPs (-96.5%), then +8 from the local scanner's
rotated-log history the same day → 844. This beats the classifier-on-Joseph
approach when you need the answer now and SSH isn't set up: the git history
IS the fail2ban evidence.

**Also fixed (root cause):** the pipeline's Step 2 (direct fail2ban log
collection) had no allow-list guard — the scanner had one since 08-08, the
pipeline didn't. It re-added allow-listed office IPs on 08-10..08-12
(real addresses live only in `/etc/nginx/allow-ips-manual.conf`, never in
this public repo — PII rule). Guard mirrored into
`agent-nginx-threat-pipeline.sh` (commit 8b8e8089). Without this, every
transient fail2ban ban of a legit IP re-pollutes the source forever.

**Fleet deploy:** UPDATE_REQUEST (pull + fleet-update) then
EXEC deploy-blocked-ips.sh to joseph/kustos/gisu/moses — each host must pull
the pruned source BEFORE regenerating its live conf, or it re-deploys the old
19K list.

## Rollback

- Scanner revert: restore old scanner from git, fleet-update.
- Burst changes: re-apply old values manually (templates are manual anyway).
- The blocklist itself is never destroyed — cleanup only ever removes
  allow-listed or weak-evidence IPs, and fail2ban re-bans real threats.

## 2026-12-08 — temporary bans must never become permanent blocks

**Incident:** the operator's own IP was permanently blocked by nginx
(`mweb-stage.<operator-domain>` returned 403). A single fail2ban ban (one of
`hermes-http-auth` / `hermes-limit-req` / `hermes-botsearch`) was copied by
the daily pipeline into `blocked_ips.add` and deployed as a permanent deny —
even though a fail2ban ban is temporary by design, and the IP had hundreds of
successful SSH logins plus normal signed-in app traffic.

**Root causes (all fixed in this change):**
1. `grep -i "Ban"` in the pipeline/scanner also matched `Unban` and
   `Restore Ban` lines.
2. One ban event was enough to qualify an IP for a permanent block.
3. `/etc/fail2ban/jail.local` ignoreip was not kept in sync with
   `/etc/nginx/allow-ips-manual.conf`, so fail2ban could ban an IP the
   operator had already allow-listed in nginx.
4. Nothing checked whether an IP looked like a legitimate user (SSH logins,
   signed-in app traffic) before blocking it.

**New rules (shared via `ops/scripts/manage/fleet_security_lib.py`):**
- Only real `NOTICE [<jail>] Ban <ip>` fail2ban lines count; the jail name
  and ban date are recorded with each event.
- An IP is a permanent-block candidate only if it was banned by a botsearch
  jail OR banned on at least 3 distinct days (`FLEET_MIN_DISTINCT_DAYS`,
  default 3) within the retained logs. One `limit-req`/`http-auth` ban never
  qualifies.
- Exemptions (applied last, logged as reasons): allow-listed (exact or CIDR,
  via the ONE shared parser), successful `Accepted publickey|password` sshd
  logins in `auth.log*`, or authenticated-looking app traffic in the nginx
  access logs (e.g. 303 on POST sign-in followed by 2xx/3xx).
- The allowlist parser is shared by `nginx-security-scanner.sh`,
  `agent-nginx-threat-pipeline.sh`, `classify-blocked-ips.sh` and the
  doctor check; `fix-blocked-ips.py` remains the reference implementation.
- `sync-allow-ips-to-fail2ban.sh` regenerates
  `/etc/fail2ban/jail.d/00-allowlist.local`
  (`ignoreip = 127.0.0.1/8 ::1 <all allow entries>`) and reloads fail2ban;
  the pipeline runs it every tick (Step 3b).
- `fleet-doctor.py` gains a `Blocked-IP false positives` check that FAILs
  when `/etc/nginx/blocked_ips.conf` contains an IP that is allow-listed or
  has a successful SSH login.

**False-positive audit result (2026-12-08):** after removing the incident IP
from `blocked_ips.add`, one remaining entry (an allow-listed office IP, "m"
in the manual allowlist) was flagged. It is stripped at deploy time by
`fix-blocked-ips.py` and NOT currently present in the live conf, but it is
reported for removal from the source list — the incident fix removes nothing
automatically beyond the operator IP.

**Operator steps (root, on the affected host):**
```bash
# 1. Confirm which jail banned the operator IP (evidence):
sudo zgrep -h <OPERATOR_IP> /var/log/fail2ban.log*   # the blocked operator IP

# 2. Dry-run the new pipeline against real logs (must NOT list the operator IP):
sudo python3 ~/.steadfaste-fleet/scripts/fleet_security_lib.py ban-candidates \
  --log /var/log/fail2ban.log --log /var/log/fail2ban.log.1 \
  --allow-file /etc/nginx/allow-ips-manual.conf \
  --auth-log /var/log/auth.log --access-log /var/log/nginx/access.log

# 3. Sync fail2ban ignoreip with the nginx allowlist:
sudo bash ~/.steadfaste-fleet/scripts/sync-allow-ips-to-fail2ban.sh
# verify: sudo fail2ban-client status | grep -c jail ; grep ignoreip /etc/fail2ban/jail.d/00-allowlist.local

# 4. Re-deploy the blocklist and verify nginx:
sudo /usr/local/sbin/fix-blocked-ips.py --repo ~/steadfaste-fleet
sudo nginx -t && sudo nginx -s reload

# 5. Confirm the site answers from an allow-listed IP:
curl -s -o /dev/null -w '%{http_code}' https://<stage-host>/  # the operator's stage host
```
No IP in `blocked_ips.add` is removed by automation beyond the incident IP;
everything else is reported for operator decision.
