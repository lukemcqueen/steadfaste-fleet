# Local Postfix Mail Relay (outbound)

Replace a paid external SMTP relay (Brevo/SendGrid) with the host's own
Postfix for application outbound mail. No credentials, no third-party cost,
TLS to the receiving MX. Verified end-to-end on a dockerized Rails 8 app
(2026-12): digests and distribution mail delivered via postfix → provider
MX with `250 ok`.

> **PII rule:** addresses in docs/skills are placeholders — `OPERATOR_EMAIL`,
> `no-reply@<org-domain>`; never commit personal addresses, personal names,
> or public IPs.

## When to use

- Retiring an external SMTP relay (cost / credential expiry / reliability)
- ActionMailer fails with `535 5.7.8 Authentication failed` — first decide
  whether it is **auth** (535 = bad creds; regenerate the relay key) or
  **reachability** (timeout/refused — see the ufw + reload gotchas below)
- After any postfix `inet_interfaces` change, when container→relay mail
  silently stops

## Topology

```
Rails container (ActionMailer) ──> host Postfix (172.16/12 docker bridge)
        ──> MX (TLS encrypt + CA verified) ──> recipient inbox
```

A container's `127.0.0.1` is itself, so the app targets the host's
docker-bridge gateway (e.g. `172.20.0.1`). The hop that must be encrypted
and verified is postfix → MX — the container→host hop is a private,
trusted bridge.

## Procedure

1. **Survey** — `postconf -n inet_interfaces mynetworks
   smtpd_relay_restrictions smtp_tls_security_level`; container gateways via
   `docker inspect <worker> --format '{{json .NetworkSettings.Networks}}'`;
   `dig +short MX <domain>`.
2. **App config** — ENV-driven smtp_settings (address = docker-bridge
   gateway, port 25, no credentials), `openssl_verify_mode VERIFY_NONE` +
   `enable_starttls_auto` for the local-relay hop (self-signed snakeoil cert;
   the trusted boundary is postfix→MX). Mailer defaults: from
   `no-reply@<org-domain>`, operator CC via `AUTO_MAIL_CC`. Devise has its
   own `mailer_sender` — grep for leftover old senders after a from change.
3. **Harden postfix** — idempotent operator-run script (the companion skill
   `skills/devops/local-postfix-mail-relay/SKILL.md` points at a working
   implementation): bind loopback + docker bridges only (never the public
   interface), mynetworks = loopback + `172.16.0.0/12`,
   `smtpd_relay_restrictions permit_mynetworks`, SASL off, VRFY off, banner
   masked, outbound TLS `encrypt` (probe the MX for STARTTLS first — do not
   assume), bounce notices to the operator, `smtp_generic_maps` rewriting
   hostname-derived MAIL FROM to `no-reply@<org-domain>` (providers reject
   hostname senders, 501).
4. **ufw (silent killer)** — default-deny INPUT drops container→host:25
   (docker adds no INPUT ACCEPT for bridge traffic; the client TIMES OUT,
   indistinguishable from "nothing listening"):
   `sudo ufw allow from 172.16.0.0/12 to any port 25 proto tcp`
5. **Restart, don't reload** — `postfix reload` does not rebind
   `inet_interfaces`; after any such change run
   `sudo postfix stop && sudo postfix start` and confirm
   `ss -tlnp | grep ':25 '` shows the bridge IPs.
6. **Verify** — container TCP probe to the gateway:25 must connect; send ONE
   real mail and confirm `/var/log/mail.log` shows
   `status=sent (250 ok …)` with `relay=<MX>`; the app's fail-closed
   contract (deliver_now! raises; nothing marked delivered; failure
   audited/alerted) holds.

## Gotchas

1. `535 5.7.8` = bad credentials (an unauthorized IP is a different error,
   e.g. `525` on Brevo) — regenerate the key, don't whitelist IPs.
2. `postfix reload` ≠ rebind for `inet_interfaces` — needs stop/start.
3. ufw default-deny drops container→host silently (timeout, not refusal).
4. Self-signed cert: client auto-STARTTLS fails verify → `VERIFY_NONE` for
   the local-relay hop only.
5. SPF: direct-to-MX softfails unless the server's public IP is in the
   domain SPF (`ip4:`) — external DNS change; flag it, don't block on it.
   DKIM/DMARC likewise external.
6. Hostname MAIL FROM is rejected (501) — always an explicit envelope
   sender (scripts: `-r no-reply@…`; postfix: generic maps).
7. `after_initialize` schedulers run in EVERY Rails process (web master +
   each Sidekiq worker) — a cron registered there fires once per process;
   guard with a worker-process predicate and/or a Redis tick lock, or a
   once-per-tick digest becomes N identical emails.

## Security posture

- Private bridge hop: TLS when offered, `VERIFY_NONE` acceptable (both
  endpoints trusted) — the real boundary is postfix→MX (encrypt + CA).
- No SMTP credentials in the app after the switch — delete dead relay env
  vars.
- Bounce visibility: `notify_classes = bounce, 2bounce, …` +
  `bounce_notice_recipient = OPERATOR_EMAIL`.
- Never expose postfix on the public interface; relaying is mynetworks-only,
  SASL off.

_Companion skill: `skills/devops/local-postfix-mail-relay/SKILL.md`._
