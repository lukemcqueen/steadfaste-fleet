# Postfix Relay for Docker Apps (outbound)

<!-- Renamed from docs/local-postfix-mail-relay.md (commit 39927691d) with the skill rename; content unchanged apart from title and paths. -->

This page is a summary. The full procedure, the hardening script and its
hermetic test live in the skill, which is the single source of truth:
**`skills/devops/postfix-docker-relay/`** (`SKILL.md`, `scripts/`).

## What it is

Replace a paid external SMTP relay (Brevo/SendGrid) with the docker host's
own Postfix for application outbound mail. This means no credentials and no
third-party cost, and TLS is enforced per recipient domain. It was verified
on a dockerized Rails 8 app in 2026-12, and the script was also run against
real Postfix on Debian bookworm.

```
app container ──(private bridge)──> host Postfix :25 ──(TLS policy)──> MX
```

## Steps

1. **Survey:** postfix settings, docker subnets and gateways, MX/SPF, ufw.
2. **App:** ENV-driven `smtp_settings` pointing at the docker-bridge
   gateway, port 25, no credentials, `VERIFY_NONE` for the local hop only.
   Use a no-reply `from` (Devise has its own `mailer_sender`).
3. **Harden:** run `scripts/harden-postfix.sh` with `RELAY_NO_REPLY`,
   `RELAY_OPERATOR_EMAIL` and `RELAY_TLS_DOMAINS`. It is idempotent, backs
   up `main.cf`, runs `postfix check`, restarts when listeners change and
   verifies them.
4. **Verify:** container TCP probe, then one real message, then check
   `status=sent` in the mail log and an empty queue.

## The non-obvious parts

- **Do not set `smtp_tls_security_level = encrypt` globally.** It defers
  mail to any MX without STARTTLS, and it does not verify certificates
  anyway. Keep `may` globally and add per-domain `verify` or `encrypt` via
  `smtp_tls_policy_maps`, chosen by a live probe.
- **`postfix reload` does not rebind `inet_interfaces`.** You need a
  restart.
- **ufw default-deny drops container→host:25 silently.** The client times
  out.
- **A bridge address in `inet_interfaces` that does not exist takes ALL of
  postfix down,** loopback included. This happens at boot before docker,
  or after a network is recreated. The script orders postfix after docker
  and skips gateways that aren't on the host.
- **A failed run restores `main.cf` automatically.** A domain listed in
  `RELAY_TLS_DOMAINS` whose MX can't do STARTTLS aborts the run before any
  change.
- **`smtp_generic_maps` rewrites recipients too.** Map only
  `@<myhostname>`.
- **Policy, resource and software notices go to `error_notice_recipient`,**
  not to `bounce_notice_recipient`.
- **SPF/DKIM/DMARC need DNS changes outside the host.** Flag them; don't
  block on them.

See the skill's **Symptom → cause** table for diagnosis and its
**Rollback** section for backing out.
