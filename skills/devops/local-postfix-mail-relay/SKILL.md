---
name: local-postfix-mail-relay
aliases: [postfix-mail-relay, rails-local-postfix-mail]
description: Move a Rails app's outbound mail from a paid external SMTP relay (Brevo/SendGrid) to the host's local Postfix relay — config, hardening, verification, and the gotchas that break it silently (reload vs restart, ufw+docker INPUT drops, self-signed cert verification). Use when switching ActionMailer off an external relay, hardening an outbound relay, or debugging "mail stopped sending after a postfix change".
version: 1.0.0
author: Titus
license: MIT
category: devops
platforms: [linux]
metadata:
  hermes:
    tags: [postfix, mail, smtp, actionmailer, rails, docker, ufw, tls, relay]
---

# Local Postfix Mail Relay for a Rails app

Replace a paid external SMTP relay (Brevo/SendGrid) with the **host's own
Postfix** as the outbound relay — no credentials, no third-party cost, TLS
to the receiving MX. Verified end-to-end on a dockerized Rails 8 app
(2026-12): digests and distribution mail delivered via postfix → provider
MX with `250 ok`.

> **PII rule:** write addresses in docs/skills as placeholders
> (`OPERATOR_EMAIL`, `no-reply@<org-domain>`); never commit personal
> addresses, personal names, or public IPs.

## When to Use

- Retiring an external SMTP relay (cost / reliability / credential expiry)
- ActionMailer fails with `535 5.7.8 Authentication failed` — an external
  relay is rejecting creds that were "working" (first diagnostic: is the
  failure **auth** (535, bad creds) or **reachability** (timeout/refused)?)
- After ANY postfix `inet_interfaces` change, when container→relay mail
  silently fails
- Debugging "mail stopped sending after a postfix change" — see Gotchas

## The shape of the solution

```
Rails container (ActionMailer) ──> host Postfix (172.16/12 bridge, private)
        ──> MX (TLS encrypt + CA verified) ──> recipient inbox
```

- The app runs in containers; a container's `127.0.0.1` is ITSELF, so the
  app must target the host's docker-bridge gateway (e.g. `172.20.0.1`).
- Postfix relays to the real MX itself — this is the hop that must be
  encrypted and verified (not the container→host hop).

## Procedure

### 1. Survey before changing
- `postconf -n inet_interfaces mynetworks smtpd_relay_restrictions smtp_tls_security_level`
- Container gateways: `docker inspect <worker> --format '{{json .NetworkSettings.Networks}}'`
- MX + SPF for the domain: `dig +short MX <domain>` / `dig +short TXT <domain> | grep -i spf`

### 2. App config (repo change, tested)
`config/environments/production.rb`:
```ruby
config.action_mailer.smtp_settings = {
  :address => ENV.fetch('SMTP_ADDRESS', '<docker-bridge-gateway>'),
  :port => ENV.fetch('SMTP_PORT', 25).to_i,
  :domain => ENV.fetch('SMTP_DOMAIN', '<domain>'),
  # container->host hop carries the relay's SELF-SIGNED cert; verification
  # is intentionally off for THIS hop (private trusted bridge). The hop that
  # matters (postfix -> MX) is enforced by postfix itself.
  :openssl_verify_mode => OpenSSL::SSL::VERIFY_NONE,
  :enable_starttls_auto => true
}
```
Keep it ENV-driven so stage/prod differ without a rebuild. Mailers:
`default from: 'no-reply@<org-domain>'`, operator CC via
`ENV.fetch('AUTO_MAIL_CC', 'OPERATOR_EMAIL')` — one global default, per-mailer
overrides only when a mailer legitimately differs (external societies).
Devise has its OWN sender: `config/initializers/devise.rb`
`config.mailer_sender` — grep the repo for leftover old senders after any
from-address change (`grep -rn '<old-address>' app/ config/ test/`).

### 3. Harden postfix (operator-run script — idempotent)
Bind to loopback + docker bridges ONLY (never the public interface),
mynetworks = loopback + `172.16.0.0/12`, relay restrictions
`permit_mynetworks`, SASL off, VRFY off, banner masked, outbound TLS
`encrypt` (probe the MX for STARTTLS first — do not assume), bounce notices
to the operator, and `smtp_generic_maps` so hostname-derived envelope
senders are rewritten to `no-reply@<org-domain>` (many providers reject
hostname MAIL FROM with 501). A working reference implementation lives in
the project's `tools/harden-postfix.sh` + `tools/harden_postfix_test.sh`
(the test is hermetic — fakes docker/openssl/postconf via a `HARDEN_*` env
seam, no root needed).

### 4. ufw / firewall (the silent killer)
An active ufw with `default deny (incoming)` DROPS container→host:25
(docker adds no INPUT ACCEPT for bridge traffic → the client TIMES OUT, not
refused — indistinguishable from "nothing listening").
```bash
sudo ufw allow from 172.16.0.0/12 to any port 25 proto tcp
```

### 5. Restart, don't just reload
`postfix reload` does NOT rebind `inet_interfaces` — listeners keep the old
addresses. After any `inet_interfaces` change:
```bash
sudo postfix stop && sudo postfix start   # or: service postfix restart
```
Verify: `ss -tlnp | grep ':25 '` must show the bridge IPs.

### 6. Verify end-to-end
- From a container: `TCPSocket.new('<gateway>', 25)` must connect.
- Send ONE real mail through the app (e.g. a mailer action with an
  attachment) and confirm in `/var/log/mail.log`:
  `status=sent (250 ok …)` with `relay=<MX>`.
- The app's fail-closed contract should hold: `deliver_now!` raises on
  failure, nothing is marked delivered, the failure is audited/alerted.

## Gotchas (each one cost a round-trip on prod)

1. **`535 5.7.8` = bad credentials**, not an IP problem. An unauthorized IP
   is a different error (`525` on Brevo). A relay that answers AUTH and
   rejects the password means the creds are wrong/rotated — regenerate the
   relay's key, don't whitelist IPs.
2. **`postfix reload` ≠ rebind.** `inet_interfaces` changes need a full
   stop/start; detect it by checking each bridge gateway listener.
3. **ufw + docker:** default-deny INPUT drops container→host silently
   (timeout). Add the docker-subnet allow rule.
4. **Self-signed cert:** the container's SMTP client auto-STARTTLS and
   fails cert verify → `VERIFY_NONE` for the local-relay hop only.
5. **SPF:** direct-to-MX delivery softfails unless the server's public IP is
   in the domain SPF (`ip4:`). Without it: spam-folder risk. Requires DNS —
   an external change; flag it, don't block on it. DKIM/DMARC likewise
   external.
6. **Hostname MAIL FROM:** providers reject 501 — always an explicit
   envelope sender (`-r no-reply@…` for scripts; generic maps for postfix
   itself).
7. **Cron duplication:** `after_initialize` runs in EVERY Rails process
   (web master + each Sidekiq worker) — a scheduler registered there fires
   once per process. Guard with a worker-process predicate and/or a Redis
   tick lock, or a "once per tick" digest becomes N identical emails.

## Security posture

- The private bridge hop: TLS when the listener offers it, `VERIFY_NONE` is
  acceptable (both endpoints trusted) — the real boundary is postfix→MX.
- No SMTP credentials anywhere in the app after the switch — delete dead
  relay env vars.
- Bounce visibility: `notify_classes = bounce, 2bounce, …` +
  `bounce_notice_recipient = OPERATOR_EMAIL`.
- Never expose postfix on the public interface; relaying is
  mynetworks-only, SASL off.
