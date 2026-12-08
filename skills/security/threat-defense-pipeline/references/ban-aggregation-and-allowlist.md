# Ban aggregation & allowlist sync — mechanics

Topical depth for the shared threat-pipeline security logic
(`ops/scripts/manage/fleet_security_lib.py`). The always-on rules live in the
skill's SKILL.md; this file carries the shapes, commands and operator steps.

## fail2ban ban-line anatomy

A real ban line:

```
2026-12-04 05:00:01,123 fail2ban.actions [901]: NOTICE  [hermes-limit-req] Ban 1.2.3.4
^date      ^time      ^component      ^pid  ^level  ^jail           ^action ^ip
```

Parsing rule: match `^YYYY-MM-DD HH:MM:SS,mmm <component> [<pid>]: NOTICE
[<jail>] Ban <ip>` — anchored, with the `[pid]:` between component and
NOTICE. A naive `\S+\s+NOTICE` fails because the pid bracket sits in
between. Lines to EXCLUDE: `Unban`, `Restore Ban`, `Found`, `Banned`
(fail2ban.filter).

## Library CLI (what the scripts call)

```bash
# bare IP/CIDR entries from allow-ips-manual.conf (one shared parser)
python3 fleet_security_lib.py allow-entries [--allow-file PATH]

# IPs qualifying for a PERMANENT block, one per line
python3 fleet_security_lib.py ban-candidates \
  --log /var/log/fail2ban.log [--log ...]      # plain + .1 + .*.gz accepted
  --allow-file /etc/nginx/allow-ips-manual.conf
  --auth-log /var/log/auth.log                 # sshd exemptions
  --access-log /var/log/nginx/access.log       # app-traffic exemptions
  --min-distinct-days 3 --botsearch-jail hermes-botsearch

# fail2ban jail.d drop-in content
python3 fleet_security_lib.py ignoreip-content [--allow-file PATH]
```

Env knobs (bash scripts read these): `FLEET_MIN_DISTINCT_DAYS` (default 3),
`FLEET_BOTSEARCH_JAILS` (space-separated, default `hermes-botsearch`),
`ALLOW_MANUAL` (default `/etc/nginx/allow-ips-manual.conf`).

All read paths are overridable — hermetic tests pass fixtures for every one.
An unreadable allowlist yields `[]` (empty is the safe side for a blocker).

## Exemption signals (per IP, applied after ban aggregation)

- **Allowlist:** exact entry or inside an allowed CIDR (`ipaddress`
  containment, `strict=False`).
- **SSH:** `Accepted publickey|password for <user> from <ip>` in auth.log.
- **App traffic:** a POST to a sign-in path (`/users/sign_in`, `/signin`,
  `/login`, `/sessions`) answered 303, or any 2xx/3xx on an app content path
  (`/users`, `/societies`, `/songs`, `/members`, `/admin` with optional
  locale prefix). 4xx/5xx never counts.

## Sanctioned removal from blocked_ips.add

The append-only pre-commit guard refuses any shrink. To remove an IP:

1. Delete the line from `ops/install/deploy/nginx/blocked_ips.add`.
2. Append the IP to `ops/install/deploy/nginx/blocked_ips.removals` (one per
   line; `#` comments describe the reason; the file is the audit trail).
3. Stage BOTH files and commit together. The guard computes the removed set
   (`comm -23 HEAD staged`) and requires it to equal the manifest's IP lines
   exactly — no manifest, unstaged manifest, mismatch, or extra entry all
   refuse the commit.

Guard semantics to remember when editing it: the manifest check runs only on
the shrink branch; a sanctioned removal must also skip the newline/prefix
checks (they are about APPENDS, and the manifest is the removal verification).
The guard tests live in `tests/test_blocked_ips_append_only.py`, extracted
live from `ops/scripts/pre-commit-score` — extend the tests, never hand-edit
the extracted copy.

## Operator steps (root, on the affected host)

```bash
# which jail banned an IP (evidence)
sudo zgrep -h <OPERATOR_IP> /var/log/fail2ban.log*

# dry-run the new ban rules against real logs (IP must NOT appear)
sudo python3 ~/.steadfaste-fleet/scripts/fleet_security_lib.py ban-candidates \
  --log /var/log/fail2ban.log --log /var/log/fail2ban.log.1 \
  --allow-file /etc/nginx/allow-ips-manual.conf \
  --auth-log /var/log/auth.log --access-log /var/log/nginx/access.log

# sync fail2ban ignoreip from the allowlist (drop-in + reload)
sudo bash ~/.steadfaste-fleet/scripts/sync-allow-ips-to-fail2ban.sh

# redeploy the blocklist and validate nginx
sudo /usr/local/sbin/fix-blocked-ips.py --repo ~/steadfaste-fleet
sudo nginx -t && sudo nginx -s reload
```

Real operator IPs and stage-host domains NEVER go in committed docs — the
runbook uses `<OPERATOR_IP>` / `<stage-host>` placeholders (the PII gate
refuses the real values on the shared surface).

## Doctor check registration

A new `fleet_doctor` check is wired in `fleet_doctor/cli.py` in TWO places:
the import list at the top AND the `all_checks` list in `main()` (plus the
`--quick` list if it belongs there). A check registered in only one place
never runs. The `Blocked-IP false positives` check loads the shared library
by path relative to `checks.py` (`parent.parent / "fleet_security_lib.py"`)
so it works from the repo tree and the deployed tree alike.
