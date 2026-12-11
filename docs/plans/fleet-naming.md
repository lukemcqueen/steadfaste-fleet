# Plan — fleet-wide things stop carrying the Hermes name

> Status: PROPOSED. Operator direction: change anything Hermes-named that is for
> the whole fleet. Companion to `docs/plans/off-hermes.md` (naming only, no change
> in behaviour).

## Rule
A thing keeps `hermes` only when it belongs to Hermes: Hermes reads it, or it
installs, updates, watches or adapts Hermes. Everything else becomes `fleet`.

**Kept:** `HERMES_*` variables that Hermes itself reads (`HERMES_HOME`,
`HERMES_TIMEZONE`, ...), paths under `~/.hermes`, `fleet_gateway/hermes_backend.py`,
`check-hermes-upstream-fix.py`, `install-hermes-mcp.sh`, `agent-hermes-update.sh`,
the `hermes` harness folder, the offline Hermes corpus, the `ai.hermes.gateway`
launchd label and `hermes-gateway.service`.

## Invariants for every stage
1. One host never has both the old and the new copy of anything that conflicts
   when duplicated (nginx server blocks and zones, a launchd or systemd service,
   or a log written by two names). Two gateway services would poll one bot twice.
2. A host that has run `fleet-update` but not the manual step keeps working.
3. Old names that a person or another host may set or call are accepted for one
   release. Script-internal variable names are simply renamed.
4. Each stage is its own commit with failing tests first, on macOS and Linux.

## Stage 1 — Python helpers (no host action)
Every caller imports `fleet_lib.paths`, `fleet_lib.tz` or `fleet_lib.models`.
`hermes_paths.py`, `hermes_tz.py`, `hermes_models.py` remain as shims for one
release. A test fails if any tracked file other than the shims imports them.
A script copied away from the repo must still find `fleet_lib`: each rewritten
caller is checked in the deployed layout, not only in the repo.

## Stage 2 — variables (no host action)
`HERMES_SERVICES` becomes `FLEET_SERVICES`, and `HERMES_AGENT_NAME` becomes
`AGENT_NAME` (the name `agent.env` already uses); both old names are still read.
A name that is read from the environment keeps its old name as a fallback; only
shell or Python locals are renamed outright. Names that point at fleet
paths (`HERMES_STATE`, `HERMES_SCRIPTS`, `HERMES_TZ_PATH`,
`HERMES_CRONS_SCRIPT`, `HERMES_FLEET_REPO`, `HERMES_FLEET_ENV`) are renamed.
Names that point at Hermes paths stay.

## Stage 3 — background services (no sudo on macOS)
`com.hermes.<name>` becomes `com.fleet.<name>` for every service the fleet
creates; systemd `hermes-{fleet-dashboard,health-server,user-boot,agent-worker}`
become `fleet-*`. A single function moves one service: stop and unload the old
one, confirm it is gone, write the new one, start it; if the new one does not
start, restore and restart the old one. Doctor, health push and remediation
sensor look the service up under either name.

## Stage 4 — nginx (one sudo command per host)
`hermes-services.conf`, `hermes-zone-defs.conf`,
`hermes-services-shared-defaults.conf`, `orch-hermes-services.conf`,
`hermes-services-apply.py`, `.hermes-htpasswd` and the Ansible template become
`fleet-*`. `fleet-update` detects which name is installed and keeps updating
that one, so nothing changes on a host until it is migrated. Fresh installs use
the new names. `sudo bash migrate-nginx-names.sh` migrates: back up every file it
touches, move, rewrite the `include` line and symlink, run `nginx -t`, and on any
failure restore the backup and verify the restored config. It reloads only after
a passing test and is safe to run twice.

The password file needs its own care, because `nginx -t` does not open it. The
script rewrites every `auth_basic_user_file` line in every config it migrates,
copies the password file to the new name with the same owner and mode, and
leaves a symlink at the old path for one release, so a config it did not know
about still authenticates. After the reload it requests one protected location
with a made-up user, which forces nginx to open the file (a request with no
credentials never does). It passes only on 401 **and** the error log saying that
user "was not found in" the new path; a missing file (403), an unreadable file
(500) or no such log line restores the backup. A test runs a real nginx on a
migrated config, logs in with a test password, and shows that a missing and an
unreadable file each fail the check and restore the backup.

## Stage 5 — root helpers and sudo rules (one sudo command per host)
`hermes-plugin-lock` and `hermes-nginx-clean-restart` become `fleet-*`;
`/etc/sudoers.d/hermes` becomes `/etc/sudoers.d/fleet`; the enforcement audit log
becomes `fleet-enforcement.log` (old content kept). Callers use the new helper if
present, else the old. The migration script installs the new helpers, installs
the new sudoers file only after `visudo -cf` passes, verifies `sudo -n` for the
new helper, and only then clears immutable flags on the old helper and removes
the old files. The new helper keeps the same targets, tokens and audit
behaviour, and protects itself.

The two sudoers files overlap for a few seconds. That is safe: they hold only
`NOPASSWD` lines with no aliases, so nothing can collide, and the overlap is
what guarantees there is never a moment without a working helper. Invariant 1
does not apply to it. If the script stops part way, running it again finishes.

## Cleanup (next release)
Remove the shims, the old-name fallbacks and the old-name detection.

## Review
Two rounds by the fleet reviewer (cycle 13096). Each found one high finding,
both about the password file; both are fixed above. The second fix has had no
further round (one re-review is the limit), so Stage 4's real-nginx test is its
proof.

## Known limits
- Linux stages are tested in a container: no real systemd, root sudoers or
  production nginx. The first server migration is run with the operator watching.
- Evidence files and historical documents keep the old names.
