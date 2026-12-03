---
name: postfix-docker-relay
aliases: [local-postfix-mail-relay, postfix-mail-relay, rails-local-postfix-mail]
description: Move a dockerized (Rails) app's outbound mail off a paid external SMTP relay (Brevo/SendGrid) onto the host's own Postfix — app config, a tested idempotent hardening script, verification, and a symptom→cause table for the failures that are silent (ufw drops, reload-not-rebind, global mandatory TLS, hostname MAIL FROM). Use when switching ActionMailer off an external relay, hardening a host relay for containers, or debugging "mail stopped sending after a postfix change".
version: 1.1.1
author: Titus
license: MIT
category: devops
platforms: [linux]
metadata:
  hermes:
    tags: [postfix, mail, smtp, actionmailer, rails, docker, ufw, tls, relay]
---
<!-- Renamed from skills/devops/local-postfix-mail-relay (v1.1.0, commit 39927691d): the `local-` prefix is reserved for host-only skills that never live in this repo. Old name kept as an alias. Content unchanged apart from name/version. -->

# Postfix relay for a dockerized app

Use the **host's own Postfix** as the outbound relay. You need no credentials
and pay no third party, and you can enforce TLS to the MX domains you care
about. This was verified on a dockerized Rails 8 app in 2026-12: digests and
distribution mail reached the provider MX with `250 ok`. The bundled script
was also run against real Postfix on Debian bookworm.

> **PII rule:** in docs and skills, write addresses as placeholders
> (`OPERATOR_EMAIL`, `no-reply@<org-domain>`). Never commit personal
> addresses, names, or public IPs.

## When to use

- You are retiring an external SMTP relay (cost, reliability, or expired
  credentials).
- ActionMailer fails, and you first need to know whether it is **auth**
  (`535` = bad creds) or **reachability** (timeout or refused). See the table
  below.
- Container→relay mail stopped silently after a postfix or firewall change.

**Not for a host that receives mail (an inbound MX).** The script removes
the public :25 listener.

## Shape

```
app container ──(private bridge, VERIFY_NONE ok)──> host Postfix :25
   host Postfix ──(TLS: "may" globally, "verify" for probed domains)──> MX
```

- A container's `127.0.0.1` is the container itself, so the app must target
  the **docker-bridge gateway** (e.g. `172.20.0.1`).
- Only the postfix→MX hop crosses the internet, so that is the hop TLS
  policy should protect.

## Procedure

### 1. Survey (read-only)
```bash
postconf -n inet_interfaces mynetworks smtpd_relay_restrictions smtp_tls_security_level relayhost
docker network inspect $(docker network ls -q) --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} gw={{.Gateway}}{{end}}'
dig +short MX <domain>; dig +short TXT <domain> | grep -i spf
sudo ufw status verbose        # "deny (incoming)" => containers time out until the rule in step 3
```
Check that every subnet of the app's networks falls inside
`172.16.0.0/12`. Once docker exhausts that pool it allocates from
`192.168.0.0/16`, and those subnets must go into `RELAY_DOCKER_SUBNETS`.
On cloud hosts, narrow the default `172.16.0.0/12` to the real docker
subnets: it also covers VPC ranges such as AWS's default `172.31.0.0/16`.

### 2. App config (repo change, keep it ENV-driven)
`config/environments/production.rb`:
```ruby
config.action_mailer.delivery_method = :smtp
config.action_mailer.smtp_settings = {
  address: ENV.fetch('SMTP_ADDRESS', '<docker-bridge-gateway>'),
  port:    ENV.fetch('SMTP_PORT', 25).to_i,
  domain:  ENV.fetch('SMTP_DOMAIN', '<org-domain>'),
  # Local hop only: the relay presents a self-signed (snakeoil) cert on a
  # private bridge. The internet hop is protected by postfix's TLS policy.
  openssl_verify_mode: OpenSSL::SSL::VERIFY_NONE,
  enable_starttls_auto: true
}
```
- Mailers: `default from: 'no-reply@<org-domain>'` and operator CC via
  `ENV.fetch('AUTO_MAIL_CC', 'OPERATOR_EMAIL')`. Set it once in
  `ApplicationMailer` and override per mailer only when one really differs.
- **Devise has its own sender** (`config.mailer_sender` in
  `config/initializers/devise.rb`). After any change to the from address,
  run `grep -rn '<old-address>' app/ config/ lib/ test/`.
- Delete the dead relay credentials (ENV vars and `credentials.yml.enc` keys).

### 3. Harden Postfix: run the bundled script
`scripts/harden-postfix.sh` is idempotent and safe to re-run. Everything
that can fail without side effects runs **before** the first write: input
validation, gateway detection and the TLS probes. It then backs up
`main.cf`. **If any later step fails, it restores the backup and restarts
postfix on it**, so a failed run leaves the previous config live.
```bash
sudo RELAY_NO_REPLY=no-reply@<org-domain> \
     RELAY_OPERATOR_EMAIL=OPERATOR_EMAIL \
     RELAY_TLS_DOMAINS="<org-domain> <other domains you must not leak>" \
     bash scripts/harden-postfix.sh
# optional: RELAY_DOCKER_SUBNETS="172.16.0.0/12 192.168.16.0/20"
```
What it sets, and why:

| Setting | Value | Why |
|---|---|---|
| `inet_interfaces` | `127.0.0.1` + bridge gateways present on the host | Never public. A gateway address that doesn't exist on the host is skipped, because binding it stops **all** of postfix, loopback included |
| `mynetworks` | loopback + `RELAY_DOCKER_SUBNETS` | Only containers may relay |
| `smtpd_relay_restrictions` | `permit_mynetworks, defer_unauth_destination` | No open relay |
| SASL / VRFY / banner | off / off / `$myhostname ESMTP` | Less attack surface |
| `smtp_tls_security_level` | **`may`** | See "TLS policy" below |
| `smtp_tls_policy_maps` | `verify` or `encrypt` per **probed** domain | Mandatory TLS where the MX supports it |
| `smtp_tls_CAfile` | `RELAY_CA_FILE` (the same file the probe used) | Read before chroot. `CApath` is looked up inside Debian's chrooted `smtp`, so a probe can pass while postfix says "not trusted" |
| `notify_classes` + `bounce_`/`2bounce_`/`error_notice_recipient` | operator | Failures alert someone, and are not delivered to a local postmaster nobody reads |
| `smtp_generic_maps` | `@<myhostname>` → no-reply | Providers reject hostname MAIL FROM (501) |
| ufw (if active) | allow each subnet → :25 | Default-deny drops container traffic |
| systemd drop-in | `After=docker.service` on `postfix.service` + `postfix@-.service` | At boot the bridge addresses must exist before postfix binds them |
| map type | `default_database_type` (`hash`, `lmdb`, …) | Distros without Berkeley DB have no `hash:` |

It then runs `postfix check`. It **restarts** postfix (through systemd when
present) if `inet_interfaces` changed, and reloads otherwise. Finally it
checks that every gateway has a listener and that :25 listens on nothing
except loopback and those gateways. A wildcard, a public IP or `[::]` all
fail and restore. The script only checks :25; check submission ports
587/465 in `master.cf` yourself.

Test it with `bash scripts/harden_postfix_test.sh`. The test is hermetic: 18
scenarios, 96 assertions, no root, docker or postfix needed. It passes on
bash 3.2, bash 5.2 and Debian. Every key branch was mutation-checked (the
suite fails when the branch is broken). The script also ran against real
postfix on Debian bookworm: a hardened run, an idempotent re-run, an abort
with main.cf unchanged, and an injected failure that restored main.cf
byte-identically.

### 4. TLS policy: do not set `encrypt` globally
- `encrypt` makes TLS **mandatory but does not verify the certificate**.
  Certificate and name checking is `verify` (or `secure`). If you need a
  verified MX, `encrypt` is the wrong level.
- A global `smtp_tls_security_level = encrypt` **defers mail to every
  recipient whose MX has no STARTTLS**. postconf(5) says it "is not an
  appropriate default for systems delivering mail to the Internet." The
  failure is quiet: mail sits in the queue with
  `TLS is required, but was not offered`.
- So keep the global level at `may` and use `smtp_tls_policy_maps` to make
  TLS mandatory per recipient domain. The script probes every MX of each
  `RELAY_TLS_DOMAINS` entry with `openssl s_client -verify_hostname`. All MXes
  verified gives `verify`. If any MX has TLS but an unverified cert, the
  domain gets `encrypt`. If any MX has no STARTTLS or is unreachable, the
  **run aborts before changing anything**. Set `RELAY_TLS_ALLOW_MAY=1` to
  leave that domain at `may` instead, so a flaky probe can't silently
  downgrade a domain on a re-run.
- The probe trusts **openssl's exit code**, not its text. When STARTTLS
  fails, OpenSSL 3 still prints `Verify return code: 0 (ok)` and then
  exits 1.
- Policy keys are next-hop **recipient domains**, matched exactly.
  Subdomains need their own `.example.org` entry. If `relayhost` is set,
  the key must be the relayhost instead, and the script warns about this.
- If an MX's cert changes or expires later, mail to that domain defers
  with `Server certificate not verified` (name mismatch) or `… not trusted`
  (chain or expiry). Re-run the script to re-probe.

### 5. Verify end to end
```bash
docker exec <worker> ruby -rsocket -e 'TCPSocket.new("<gateway>", 25).close; puts :OK'
docker exec <worker> bin/rails runner 'ActionMailer::Base.mail(from: "no-reply@<org-domain>",
  to: "OPERATOR_EMAIL", subject: "relay test", body: "ok").deliver_now!'
sudo grep -E 'status=(sent|deferred|bounced)' /var/log/mail.log | tail   # or: journalctl -u postfix
postqueue -p                                                            # must end up empty
```
The log should show `status=sent (250 …)` with `relay=<MX>` and, for policy
domains, `Verified TLS connection established`. Send **one** real message
through the real code path, then check the app's failure contract:
`deliver_now!` raises, nothing gets marked delivered, and the failure is
audited or alerted.

## Symptom → cause

| Symptom | Cause | Fix |
|---|---|---|
| Container connect **times out** | ufw default-deny drops bridge→host INPUT (docker adds no ACCEPT) | `ufw allow from <subnet> to any port 25 proto tcp` |
| Container gets **connection refused** | postfix not listening on the gateway: you ran `reload` after an `inet_interfaces` change | `systemctl restart postfix`. Check with `ss -tln \| grep ':25'` |
| `4.7.1 … Relay access denied` (a temporary 4xx, because of `defer_unauth_destination`) | Container subnet not in `mynetworks` (often a `192.168.x` pool network) | Add the subnet to `RELAY_DOCKER_SUBNETS` and re-run |
| Rails: `certificate verify failed` on the local hop | auto-STARTTLS against the snakeoil cert | `openssl_verify_mode: VERIFY_NONE` (local hop only) |
| Queue: `TLS is required, but was not offered` | Mandatory TLS for an MX without STARTTLS (global `encrypt` or a stale policy entry) | Global `may`, then re-run the script |
| Queue: `Server certificate not verified` / `not trusted` | `verify` policy and the MX cert changed, expired or broke; or `CApath` inside the chroot | Re-run the script. It sets `smtp_tls_CAfile` and re-probes |
| postfix down after reboot or `compose down/up`, `bind … Cannot assign requested address` | An `inet_interfaces` gateway no longer exists (network recreated, or postfix started before docker) | Re-run the script. Its systemd drop-in orders postfix after docker |
| `501 … Invalid Address` / sender rejected | Hostname-derived MAIL FROM (cron, bounces, scripts) | `smtp_generic_maps`; scripts use `sendmail -r no-reply@…` |
| `535 5.7.8 Authentication failed` (old relay) | Wrong or rotated relay creds. Not an IP block: an unauthorized IP is a different error, e.g. `525` on Brevo | Regenerate the key (or finish this migration) |
| Delivered but lands in spam, `spf=softfail` | Server's public IP not in the domain's SPF | Add `ip4:<public-ip>` to SPF. DKIM/DMARC are also DNS changes: flag them, don't block on them |
| N identical emails per tick | Scheduler registered in `after_initialize` runs in every Rails process (web + each Sidekiq) | Worker-process guard and/or Redis tick lock |

## Gotchas

1. **`reload` does not rebind listeners.** An `inet_interfaces` change
   needs a full restart. The script does this for you.
2. **`smtp_generic_maps` rewrites every address**: sender **and recipient**,
   envelope **and header**. Map only `@<myhostname>`. Never map a real mail
   domain, or all mail becomes no-reply. The script refuses when
   `myhostname` equals the mail domain.
3. **`bounce_notice_recipient` alone is not enough.** Policy, resource and
   software notices go to `error_notice_recipient`, which defaults to a
   local postmaster nobody reads.
4. **Gateways change** when compose networks are recreated, and a missing
   `inet_interfaces` address takes **all** of postfix down. Re-run the
   script after `docker network` changes, and ENV-drive `SMTP_ADDRESS` in
   the app.
5. **SPF/DKIM/DMARC are DNS changes outside this host.** Plan for them
   rather than letting them block the switch.

## Rollback

- A failed run restores automatically. To undo a successful run, restore
  the backup the script printed:
  `cp /etc/postfix/main.cf.bak.<ts> /etc/postfix/main.cf && systemctl restart postfix`.
- App side: the config is ENV-driven, so point the `SMTP_*` variables back
  at the old relay (with credentials) and restart the containers. No
  rebuild is needed.

## Security posture

- Postfix never listens on a public interface. The script verifies this
  and exits 1 if it finds a wildcard listener. Relaying is mynetworks-only
  with SASL off.
- The private bridge hop uses TLS when the relay offers it, with
  `VERIFY_NONE`. Postfix→MX uses `verify` for the domains that matter and
  opportunistic TLS for the rest.
- No SMTP credentials remain anywhere in the app after the switch.

## Files

- `scripts/harden-postfix.sh`: the hardening script. Configure it with env
  vars; the `HARDEN_*` variables are its test seam.
- `scripts/harden_postfix_test.sh`: the hermetic test suite.
