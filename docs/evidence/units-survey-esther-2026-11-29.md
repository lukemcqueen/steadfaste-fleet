# units/1 — Live-unit survey: esther

**Date:** 2026-11-29
**Host:** esther0001 (esther)
**Surveyor:** orch-bus-worker cron

## User unit directory listing

`ls -1 ~/.config/systemd/user/` (service files only, excluding `.wants`/`.d` dirs):

```
fleet-bridge-agent-auto-save-sessions.service
fleet-bridge-agent-auto-save-sessions.timer
fleet-bridge-agent-bus-retry-sweep.service
fleet-bridge-agent-bus-retry-sweep.timer
fleet-bridge-agent-cron-failure-watchdog.service
fleet-bridge-agent-cron-failure-watchdog.timer
fleet-bridge-agent-cron-quality-watchdog.service
fleet-bridge-agent-cron-quality-watchdog.timer
fleet-bridge-agent-daily-bible-reading.service
fleet-bridge-agent-daily-bible-reading.timer
fleet-bridge-agent-deploy-drift-audit.service
fleet-bridge-agent-deploy-drift-audit.timer
fleet-bridge-agent-governance-auditor.service
fleet-bridge-agent-governance-auditor.timer
fleet-bridge-agent-hermes-update.service
fleet-bridge-agent-hermes-update.timer
fleet-bridge-agent-ip-submission.service
fleet-bridge-agent-ip-submission.timer
fleet-bridge-agent-langfuse-health-watchdog.service
fleet-bridge-agent-langfuse-health-watchdog.timer
fleet-bridge-agent-learning-collector.service
fleet-bridge-agent-learning-collector.timer
fleet-bridge-agent-llm-judge-scorer-weekday.service
fleet-bridge-agent-llm-judge-scorer-weekday.timer
fleet-bridge-agent-llm-judge-scorer-weekend.service
fleet-bridge-agent-llm-judge-scorer-weekend.timer
fleet-bridge-agent-loop-gov-lock-watchdog.service
fleet-bridge-agent-loop-gov-lock-watchdog.timer
fleet-bridge-agent-mcp-health-watchdog.service
fleet-bridge-agent-mcp-health-watchdog.timer
fleet-bridge-agent-md-prune-scan.service
fleet-bridge-agent-md-prune-scan.timer
fleet-bridge-agent-memory-to-brain-sync.service
fleet-bridge-agent-memory-to-brain-sync.timer
fleet-bridge-agent-message-handler.service
fleet-bridge-agent-message-handler.timer
fleet-bridge-agent-model-health-watchdog.service
fleet-bridge-agent-model-health-watchdog.timer
fleet-bridge-agent-mycortex-retention.service
fleet-bridge-agent-mycortex-retention.timer
fleet-bridge-agent-mycortex-sync.service
fleet-bridge-agent-mycortex-sync.timer
fleet-bridge-agent-nginx-threat-pipeline.service
fleet-bridge-agent-nginx-threat-pipeline.timer
fleet-bridge-agent-no-verify-audit.service
fleet-bridge-agent-no-verify-audit.timer
fleet-bridge-agent-offline-code-index.service
fleet-bridge-agent-offline-code-index.timer
fleet-bridge-agent-pending-cycle-watchdog.service
fleet-bridge-agent-pending-cycle-watchdog.timer
fleet-bridge-agent-push-metrics.service
fleet-bridge-agent-push-metrics.timer
fleet-bridge-agent-remediate-apply.service
fleet-bridge-agent-remediate-apply.timer
fleet-bridge-agent-remediation-sensor.service
fleet-bridge-agent-remediation-sensor.timer
fleet-bridge-agent-review-queue-sweep.service
fleet-bridge-agent-review-queue-sweep.timer
fleet-bridge-agent-scoring-activity-watchdog.service
fleet-bridge-agent-scoring-activity-watchdog.timer
fleet-bridge-agent-secret-leak-watchdog.service
fleet-bridge-agent-secret-leak-watchdog.timer
fleet-bridge-agent-security-posture-check.service
fleet-bridge-agent-security-posture-check.timer
fleet-bridge-agent-service-recovery.service
fleet-bridge-agent-service-recovery.timer
fleet-bridge-agent-session-cache-build.service
fleet-bridge-agent-session-cache-build.timer
fleet-bridge-agent-session-correction-scan.service
fleet-bridge-agent-session-correction-scan.timer
fleet-bridge-agent-session-mine.service
fleet-bridge-agent-session-mine.timer
fleet-bridge-agent-skill-drift-reconcile.service
fleet-bridge-agent-skill-drift-reconcile.timer
fleet-bridge-agent-stale-ref-watchdog.service
fleet-bridge-agent-stale-ref-watchdog.timer
fleet-bridge-agent-steadfaste-fleet-sync.service
fleet-bridge-agent-steadfaste-fleet-sync.timer
fleet-bridge-agent-swap-refresh.service
fleet-bridge-agent-swap-refresh.timer
fleet-bridge-agent-system-alert-watchdog.service
fleet-bridge-agent-system-alert-watchdog.timer
fleet-bridge-agent-unannounced-probe.service
fleet-bridge-agent-unannounced-probe.timer
fleet-bridge-fleet-bus-failover-watchdog.service
fleet-bridge-fleet-bus-failover-watchdog.timer
fleet-bridge-local-clickhouse-log-cleanup.service
fleet-bridge-local-clickhouse-log-cleanup.timer
fleet-bridge-orch-autonomy-digest.service
fleet-bridge-orch-autonomy-digest.timer
fleet-bridge-orch-bus-audit-watchdog.service
fleet-bridge-orch-bus-audit-watchdog.timer
fleet-bridge-orch-bus-confirmation-alert.service
fleet-bridge-orch-bus-confirmation-alert.timer
fleet-bridge-orch-bus-confirmation-poller.service
fleet-bridge-orch-bus-confirmation-poller.timer
fleet-bridge-orch-bus-forwarder-sync.service
fleet-bridge-orch-bus-forwarder-sync.timer
fleet-bridge-orch-bus-inbox-relay.service
fleet-bridge-orch-bus-inbox-relay.timer
fleet-bridge-orch-bus-recover-timeouts.service
fleet-bridge-orch-bus-recover-timeouts.timer
fleet-bridge-orch-clean-health-queue.service
fleet-bridge-orch-clean-health-queue.timer
fleet-bridge-orch-daily-regression-gate.service
fleet-bridge-orch-daily-regression-gate.timer
fleet-bridge-orch-fleet-watchdog.service
fleet-bridge-orch-fleet-watchdog.timer
fleet-bridge-orch-health-report-saturday.service
fleet-bridge-orch-health-report-saturday.timer
fleet-bridge-orch-health-report-weekday.service
fleet-bridge-orch-health-report-weekday.timer
fleet-bridge-orch-restic-backup.service
fleet-bridge-orch-restic-backup.timer
fleet-bridge-orch-skill-report-request.service
fleet-bridge-orch-skill-report-request.timer
fleet-bridge-orch-weekly-cost-report.service
fleet-bridge-orch-weekly-cost-report.timer
fleet-bus.service
fleet-dashboard.service
fleet-gateway-esther0001.service
fleet-gateway.service
health-vector.service
hermes-gateway.service
ollama.service
xdg-desktop-portal-gtk.service
xdg-desktop-portal.service
```

## Failed units

`systemctl --user list-units --state=failed`: **0 loaded units** (all clean).

## Canonical vs expected_user_units deltas

| Unit in expected_user_units | Live on esther | Status |
|---|---|---|
| `fleet-dashboard.service` | ✅ EXISTS | Match |
| `steadfaste-fleet-langfuse.service` | ❌ MISSING | False exemption — langfuse runs under Docker, not a user unit |
| `fleet-bus.service` | ✅ EXISTS | Match |

## Notes

- The `steadfaste-fleet-langfuse.service` entry in `expected_user_units` is a false exemption — langfuse runs via Docker Compose (`fleet-bridge-*-langfuse*` services provide watchdog/health checks). This unit does not exist on esther.
- All fleet-bridge-* services are present and no units are in failed state.