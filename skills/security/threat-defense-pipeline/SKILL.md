---
name: threat-defense-pipeline
description: "Layered defense system: fail2ban jails + nginx IP blocking + daily auto-deploy pipeline. How to add blocked IPs, check jails, and deploy."
version: 1.0.0
author: Steadfaste Fleet (steadfaste-fleet)
platforms: [linux, macos]
trigger: when adding blocked IPs, checking threat activity, or troubleshooting blocked connections
---

# Threat Defense Pipeline

## Overview

Steadfaste Fleet runs a **three-layer defense** against port scanning and brute force:

```
Layer 1: fail2ban (sshd + nginx-badbots jails)  → auto-bans at OS/nginx level
Layer 2: nginx-security-scanner (fail2ban ban collector) → adds CONFIRMED abusers only
Layer 3: threat-pipeline cron (daily 5AM)        → deploys + commits blocked IPs
```

## How to Add a Blocked IP

The single source of truth is **`ops/install/deploy/nginx/blocked_ips.add`** in the steadfaste-fleet repo. One IP per line.

### Quick add (for agents with repo access):

```bash
cd ~/steadfaste-fleet
echo "1.2.3.4" >> ops/install/deploy/nginx/blocked_ips.add
```

**Check the IP is not already present before appending.** The append-only
pre-commit guard prevents SHRINK but does not dedup, so the daily pipeline
and earlier sessions can have added the same IP already (the list carries
hundreds of duplicated entries from exactly this). Grep HEAD for the IP
before editing, and read the pipeline's own auto-commits (`git log -1 --
ops/install/deploy/nginx/blocked_ips.add`) to see whether a candidate local
edit is a stale third copy. Committing a duplicate bloats the list and is
rejected only by review, never by the guard.

### Commit and deploy immediately:

```bash
cd ~/steadfaste-fleet
git add ops/install/deploy/nginx/blocked_ips.add
# SKIP_SCORE=1 has been REMOVED. Use _create_gov_lock instead
# (see nginx-threat-pipeline.sh for the temp lock pattern)
git commit -m "auto: block <reason> [pipeline]"
# No SKIP_PRE_PUSH needed — the pipeline scripts create a temp
# governance lock before pushing (see nginx-threat-pipeline.sh)
git push origin main
```

Then deploy live:

```bash
# Deploy blocked IPs (minimal-root)
bash ~/.hermes/scripts/deploy-blocked-ips.sh
```

### Remove a blocked IP (sanctioned removal)

The pre-commit append-only guard refuses ANY shrink of `blocked_ips.add` —
including a legitimate removal. The sanctioned path:

1. Remove the line from `blocked_ips.add`.
2. Append the IP to `ops/install/deploy/nginx/blocked_ips.removals`
   (one per line, `#` comments allowed; the file is the removal audit trail).
3. Stage BOTH files and commit them in the SAME commit. The guard passes
   only when the manifest names EXACTLY the removed IPs — a missing,
   unstaged, or extra-entry manifest is refused.

Never bypass the guard (`--no-verify`, marker games) — the manifest IS the
sanctioned path, and it is what keeps the shared list from silently shrinking.

### OR let the daily pipeline handle it:

The pipeline runs at **05:00 KST daily**. It automatically:
1. Collects fail2ban-confirmed bans (sole source since 2026-08-08 — the old
   ≥10 req/60min volume threshold was removed because legit dashboard users
   trip it: one SPA refresh = 15-30 parallel requests). Ban collection runs
   through the SHARED library `ops/scripts/manage/fleet_security_lib.py` —
   never a raw `grep` of the log (see the aggregation rules below).
2. Adds new IPs to `blocked_ips.add` (skipping allow-listed IPs)
3. Commits and pushes to GitHub
4. Deploys to nginx (reloads config)
5. Reloads fail2ban nginx-badbots jail

If the pipeline finds no new IPs, it stays silent (watchdog pattern).

## Ban aggregation — a temporary ban never becomes a permanent block

The pipeline, the scanner, the classifier and the doctor share ONE parser
and ONE aggregator (`ops/scripts/manage/fleet_security_lib.py`, deployed to
`~/.steadfaste-fleet/scripts/`). Rules:

- **Only real ban events count.** A fail2ban ban line has the shape
  `... fail2ban.actions [<pid>]: NOTICE  [<jail>] Ban <ip>`. Never
  substring-match `Ban` — `grep -i "Ban"` also matches `Unban` and
  `Restore Ban` lines, which is how one temporary ban became a permanent
  block. Parse the NOTICE + jail + `Ban <ip>` shape.
- **A permanent block needs evidence.** An IP qualifies only when banned by a
  botsearch jail (confirmed scanner) OR on >= 3 distinct days within the
  retained logs (`FLEET_MIN_DISTINCT_DAYS`, default 3). One http-auth /
  limit-req / sshd ban never qualifies.
- **Legitimate users are exempt, last.** Allow-listed (exact or CIDR via the
  one shared parser), a successful `Accepted publickey|password` sshd login
  in auth.log, or authenticated-looking app traffic (303 on POST sign-in,
  2xx/3xx on app paths) — each exemption is logged with its reason.
- **fail2ban ignoreip is generated from the allowlist** by
  `sync-allow-ips-to-fail2ban.sh` (writes
  `/etc/fail2ban/jail.d/00-allowlist.local` and reloads fail2ban); the
  pipeline runs it every tick so an allow-listed IP can never be banned and
  then permanently blocked.
- **The doctor fails on false positives.** The `Blocked-IP false positives`
  check FAILs when `/etc/nginx/blocked_ips.conf` holds an allow-listed or
  SSH-login IP. A new doctor check must be registered in
  `fleet_doctor/cli.py`'s import list AND its `all_checks` list, and load
  shared logic via the library — never a third parser.

Commands, log anatomy and operator steps:
`references/ban-aggregation-and-allowlist.md`.

## ⚠ Private IP Filtering (RFC 1918)

All three IP collection paths in the pipeline **reject private/reserved IPs**:

| Path | File | Filter |
|------|------|--------|
| nginx log scanner | `ops/scripts/manage/nginx-security-scanner.sh` | `^127.\|10.\|172.(16-31).\|192.168.\|0.\|169.254.\|224.\|240.` |
| fail2ban extraction (scanner) | `ops/scripts/manage/nginx-security-scanner.sh` | Same regex — added 2026-07-07 |
| fail2ban extraction (pipeline) | `ops/scripts/manage/nginx-threat-pipeline.sh` | `grep -vE` on private ranges — added 2026-07-07 |
| agent-submitted IPs | `ops/scripts/manage/nginx-threat-pipeline.sh` step 0 | Same `grep -vE` — added 2026-07-07 |
| Config generator | `ops/install/deploy/nginx/fix-blocked-ips.py` | `PRIVATE_RANGES` regex in `is_valid_public_ip()` |

**Why this matters:** fail2ban can ban a LAN IP (your gateway/router) when attackers hit your server through its NAT. Without filtering, the pipeline blindly adds gateway IPs to the blocklist. These filters prevent that.

**Testing the filter:** Python's `ipaddress` marks the documentation ranges
`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24` as `is_private`, so a
"public-only" filter silently drops test fixtures that use them. Use
plainly global addresses (e.g. `8.8.8.8`) in fixtures for code that filters
private ranges.

**If you ever need to add a private IP to the blocklist** (unusual — only if nginx is behind an internal reverse proxy), add it to `/etc/nginx/allow-ips-manual.conf` instead to ensure it's never blocked.

## fail2ban Jails

| Jail | Target | Ban Action |
|------|--------|------------|
| `sshd` | SSH brute force | nftables ban (moses) / iptables (other hosts) |
| `nginx-badbots` | Bad bot HTTP traffic | nftables ban (moses) / iptables (other hosts) |

### Check jail status:

```bash
sudo fail2ban-client status                  # list all jails
sudo fail2ban-client status sshd             # sshd ban list
```

Jail-detail status, `/var/log/fail2ban.log` and the sqlite DB are root-only —
state only what you actually verified.

**Banaction is per-host, not a fleet constant.** moses runs `banaction = nftables`
(`/etc/fail2ban/jail.d/defaults-local.conf`), so `iptables -L f2b-*` finding nothing
there is expected, not a defect. The nft sets `inet f2b-table addr-set-<jail>` are
created **on demand at the first ban** (`actionstart_on_demand` defaults true): a
fresh fail2ban start has no table at all — that is normal, not a broken enforcement.
And `nft list set`'s "No such file or directory" cannot distinguish a missing table
from a missing set; read it as "no ban sets exist right now" and confirm against the
jail's ban list (operator).

## Pipeline Self-Healing

The threat-pipeline script (`ops/scripts/manage/nginx-threat-pipeline.sh`) uses `deploy-blocked-ips.sh` for minimal-root deploy:
- Generates `blocked_ips.conf` from `blocked_ips.add` using `fix-blocked-ips.py` (no root)
- Deploys with a single tight `sudo cp` rule (one specific path only)
- Validates with `sudo nginx -t`, reloads with `sudo nginx -s reload`
- Git commits use a temp governance lock (see nginx-threat-pipeline.sh `_create_gov_lock` pattern) — no bypass flags needed
- Git pushes (SKIP_PRE_PUSH=1 has been removed — pre-push hook is mandatory)

## Blocklist Classification & Cleanup (2026-08-08)

**Only true abusers belong in `blocked_ips.add`** (Luke directive). The list
was polluted with legit users by the old volume threshold — see runbook
`docs/runbooks/blocklist-cleanup-ddos-relax.md` for the full story.

**Allow-list (manual, agent-tamper-proof):** `/etc/nginx/allow-ips-manual.conf`
is the ONLY surface that protects a legit IP from the blocklist. Agents may
READ it (the scanner skips allow-listed IPs) but never EDIT it — that's a
human action. Templates are manually installed for the same reason.

**Classifier tool:** `classify-blocked-ips.sh` (deployed by fleet-update)
splits the list into STRONG (fail2ban-banned, keep) vs WEAK (volume-only,
review) vs stale vs allow-listed. Run it on the host with the ban evidence
(Joseph is primary discovery host):

```bash
bash ~/.steadfaste-fleet/scripts/classify-blocked-ips.sh
```

Review-only — never edits or deploys. The safety net: fail2ban stays armed,
so any IP removed that is genuinely attacking gets re-banned automatically.

## Manual Deploy (for agents with sudo access)

```bash
# Deploy blocked IPs (minimal-root — only needs sudo cp)
bash ~/.hermes/scripts/deploy-blocked-ips.sh

# Or from the repo directly:
bash ~/steadfaste-fleet/ops/scripts/manage/deploy-blocked-ips.sh
```

Generates `blocked_ips.conf` from `blocked_ips.add`, deploys with `sudo cp`,
validates with `nginx -t`, and reloads nginx. No broad sudo script needed.

## Architecture

```
     fail2ban ──> iptables ban (immediate)
         │
    nginx scanner ──> blocked_ips.add ──> pipeline ──> git commit/push
                                                    │
                                             install-nginx-full.sh
                                                    │
                                              nginx reload
                                              fail2ban reload
```
