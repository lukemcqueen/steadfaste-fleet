---
name: sync-allow-ips-to-fail2ban
version: 1.0.0
description: Sync IPs from allow-ips-manual.conf to fail2ban ignoreip
---

# Sync Allow IPs to fail2ban

## Trigger
User says "add/remove an allow IP" or "sync IPs to fail2ban".

## Workflow — 3 steps (always do ALL):

### ⚠️ Prerequisites — verify BEFORE promising the change (measured on esther + moses, 2026-11-23)

**Adding an allow IP is a ROOT action. An agent normally CANNOT do it — report that plainly instead of implying success.**

- The canonical sync script is **registered and deployed**: `ops/scripts/manage/sync-allow-ips-to-fail2ban.sh` → `~/.steadfaste-fleet/scripts/sync-allow-ips-to-fail2ban.sh`. (The old `~/.hermes/scripts/local-sync-allow-ips-to-fail2ban.sh` plan never shipped — do not recreate it.) It generates the drop-in via the SHARED allowlist parser (`fleet_security_lib.py`), not its own regex, so the fail2ban list can never disagree with the scanner / pipeline / doctor.
- **Neither host has `/etc/fail2ban/jail.local`, and neither carries any `ignoreip` line** (`grep -rn '^ignoreip' /etc/fail2ban/` → empty). Both drive fail2ban from `/etc/fail2ban/jail.d/*.conf`; the effective ignoreip is fail2ban's built-in `127.0.0.1/8 ::1`. So a `sed -i 's/^ignoreip = .*/…/'` **no-ops** — there is no line to replace.
- `/etc/nginx/allow-ips-manual.conf` and `/etc/fail2ban/jail.d/` are `root:root` and **not writable** by the agent, and **both hosts demand a sudo password** (`sudo -n true` → `a password is required`). esther's NOPASSWD list has no `fail2ban-client reload` and no write primitive; moses grants `(ALL) ALL` but not NOPASSWD.
- The repo runbook `docs/runbooks/blocklist-cleanup-ddos-relax.md` treats the allow file as the **manual/human domain** — "NEVER edit nginx templates or allow-ips-manual.conf" by automation. The deploy strips allow-listed IPs automatically but never writes the file.

Confirm your footing first:

```bash
sudo -n true 2>&1 || echo "NO passwordless sudo — this change needs the operator"
test -w /etc/nginx/allow-ips-manual.conf || echo "allow file NOT writable"
ls /etc/fail2ban/jail.local 2>&1; grep -rn '^ignoreip' /etc/fail2ban/ | head
```

### Direct procedure — use this when you hold root

Run on **EACH** host whose fail2ban you want to whitelist — esther and moses run fail2ban independently, so one host does not cover the other:

```bash
# 1. add to the source allow list (manual/root action)
echo 'allow 203.0.113.45;   # <who / reason>' | sudo tee -a /etc/nginx/allow-ips-manual.conf

# 2. create the ignoreip drop-in (fleet hosts have no jail.local; jail.d/*.conf is the mechanism)
printf '[DEFAULT]\nignoreip = 127.0.0.1/8 ::1 203.0.113.45\n' | sudo tee /etc/fail2ban/jail.d/00-allowlist.local

# 3. apply — REQUIRED; editing the file alone changes nothing until reload
sudo fail2ban-client reload

# 4. verify
sudo fail2ban-client status sshd      # the banned 'IP list' must not contain the allowed IP
grep -n '^ignoreip' /etc/fail2ban/jail.d/00-allowlist.local
```

fail2ban's ban is only a **rate limiter** (default `maxretry=5` / `findtime=10m` / `bantime=10m`); whitelisting an operator IP is what prevents self-lockout, and it must be repeated on every fail2ban host.

### Step 1 — Use the deployed sync script (no local copy to create)

The script ships with the fleet repo and is deployed by fleet-update:

```bash
bash ~/.steadfaste-fleet/scripts/sync-allow-ips-to-fail2ban.sh            # deploy drop-in + reload
bash ~/.steadfaste-fleet/scripts/sync-allow-ips-to-fail2ban.sh --check    # print the generated drop-in
```

It writes `/etc/fail2ban/jail.d/00-allowlist.local`
(`ignoreip = 127.0.0.1/8 ::1 <every allow entry>` — a jail.d drop-in, since
fleet hosts have no `jail.local`) and runs `fail2ban-client reload`. Both
writes need root; without passwordless sudo it prints the exact
`sudo tee` / `sudo fail2ban-client reload` commands and exits 2. The threat
pipeline runs it every tick (Step 3b), so it is not a one-time manual step.

### Step 2 — Add an allow IP
Append the IP or CIDR to `/etc/nginx/allow-ips-manual.conf` (one per line):

```nginx
allow 203.0.113.45;
allow 198.51.100.0/24;
```

Then run the sync script to propagate to fail2ban:

```bash
bash ~/.steadfaste-fleet/scripts/sync-allow-ips-to-fail2ban.sh
```

### Step 3 — Verify
Confirm both layers picked up the IP:

```bash
# nginx layer — should show the allow line
grep -c "allow 203.0.113.45" /etc/nginx/allow-ips-manual.conf

# fail2ban layer — ignoreip should contain it
grep "^ignoreip" /etc/fail2ban/jail.d/00-allowlist.local

# fail2ban reload succeeded
fail2ban-client status | grep -i "number of jail"
```

## Pitfalls

- **Confirm you actually hold root before starting** — on esther and moses you do not (`sudo -n true` fails), and the allow file plus `jail.d/` are root-owned. Reporting "added" without the write landing is a false claim; verify with `grep -n '^ignoreip' /etc/fail2ban/jail.local` afterwards.
- **There is no `jail.local` on fleet hosts** — the mechanism is a
  `/etc/fail2ban/jail.d/00-allowlist.local` drop-in; a `sed` against a
  non-existent `jail.local` silently does nothing and looks like success.
- **The drop-in is regenerated from the allowlist, never hand-edited** — the
  sync script overwrites `/etc/fail2ban/jail.d/00-allowlist.local` from
  `allow-ips-manual.conf` each run, so a manual edit is silently lost.
- **`fail2ban-client reload` is part of the change, not an afterthought** — and it also needs root.
- **Whitelist every host that runs fail2ban** — esther and moses are independent; adding the IP on one leaves the operator bannable on the other.
- **Never add `127.0.0.1` or `::1` to the manual file** — they're always in `ignoreip` by construction; adding them is harmless but noisy.
- **A `fail2ban-client reload` failure inside the sync script is NOT a failed sync.** The script swallows the reload error (`>/dev/null 2>&1`) and prints "run manually: sudo fail2ban-client reload"; the drop-in is already written and takes effect on the next fail2ban restart, and the pipeline's allow-exemption already stops an allowlisted IP from being re-blocked — so it is an in-flight sync, not a safety gap. To diagnose a swallowed reload failure, first verify fail2ban is active (`systemctl is-active fail2ban`) and that every jail's referenced filter/action exists (`ls /etc/fail2ban/filter.d/ /etc/fail2ban/action.d/`), then hand the operator `sudo fail2ban-client reload` plus `sudo tail -40 /var/log/fail2ban.log` — the log is root-only (0600), so the agent cannot read the real error itself.
- **When the reload error is `'NoneType' object has no attribute 'flush_matches'` (or `'wait'`), the drop-in is NOT the cause — it is the known fail2ban 1.1.x systemd-backend bug.** The sshd jail on Arch uses `backend = systemd` (`paths-arch.conf` sets `sshd_backend = systemd`); the mechanism is structural: on the reload path `filtersystemd.closeJournal()` sets `__journal = None`, then `resetJournalMatches()` calls `__journal.flush_matches()` on it unconditionally — grep the installed `filtersystemd.py` to confirm. Do not debug the drop-in (the journalmatch and `python-systemd` are fine; journald being active proves the log source works). The bypass: **`sudo systemctl restart fail2ban` loads the drop-in where `reload` crashes** — verify with `sudo fail2ban-client status` and the log tail; on fleet hosts the restart and jail-detail checks are operator-only, and the one-off client `Failed to access socket path` right after a restart is a startup race, not a fault. A full restart is safe and is the sanctioned exit for this bug; report the sshd-jail failure as pre-existing, not caused by the sync.
- **`invalid:` lines in the fix-blocked-ips.py output are usually NOT bugs.** `invalid: <ip> (allow-listed)` means the exemption logic correctly excluded an allowlisted IP from the rebuilt blocklist — working as intended. `invalid: <ip>` with no suffix means a malformed line (e.g. an octet > 255) in `blocked_ips.add` was skipped at generation — harmless to nginx but worth cleaning via the sanctioned `blocked_ips.removals` manifest, never by hand-editing `blocked_ips.add`.
- **Jail names differ per host and deployment.** Read `ls /etc/fail2ban/jail.d/` before assuming the jail names from an incident report or another host — one host may run `nginx-auth`/`nginx-badbots` while another runs `hermes-*` jails; the jail set is a deploy-time choice, not a fleet constant.
- **The allow file is nginx `allow` directives, not raw IPs** — the extractor strips the `allow ` prefix and trailing `;`. A malformed line (missing `;`) silently drops the IP.
- **`sed` replaces the whole `ignoreip` line** — if jail.local is absent or lacks an `ignoreip` line, the script no-ops; create the line first with `sed -i "s/^ignoreip = .*/ignoreip = 127.0.0.1\/8 ::1/" "$JAIL_LOCAL"`.
- **fail2ban reload is required** — editing the drop-in without `fail2ban-client reload` has no effect until the next service restart.
- **Daily threat-pipeline cron** (5AM) deploys blocked IPs from `deploy/nginx/blocked_ips.add` — this allow-list flow is the complementary whitelist; keep them separate.
- **Absent nft ban sets right after a fail2ban (re)start are expected, not a defect — `actionstart` is on-demand.** `nft list set inet f2b-table addr-set-<jail>` returning `Error: No such file or directory` means no ban has fired yet: the table/sets are created at the FIRST ban and `actionstop` deletes them at shutdown, so an empty tree right after `systemctl restart fail2ban` is the normal state. Verify health by the jail count (`fail2ban-client status` → `Number of jail`), not by set existence, and re-probe only after a ban has actually fired.

## Related
- `threat-defense-pipeline` — the blocking side (fail2ban jails + nginx IP blocking)
- `linux-server-hardening` — broader server security posture
