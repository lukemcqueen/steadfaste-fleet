"""
CLI entry point for fleet-doctor.

Parses arguments, runs checks, optionally fixes issues,
sends bus alerts, and prints summaries.
"""

import sys
import time

from .results import Results
from .router_layer import check_jev_layer, check_provider_policy
from .mcp_names import check_mcp_role_names, check_mcp_command_paths
from .mcp_identity import check_mcp_server_identity
from .stale_premigration_home import check_stale_premigration_home
from .env_backup_sprawl import check_env_backup_sprawl
from .lane_outcomes import check_lane_models
from .test_lanes import check_test_lanes
from .container_socket import check_container_socket, check_docker_caller_ratchet
from .checks import (
    check_claude_automode_scope,
    check_mcp_manifest,
    check_repo,
    check_deployed_gate_smoke,
    check_adversarial_review,
    check_dev_repo_agents,
    check_dev_repo_claude,
    check_claude_no_verify_hook,
    check_session_store_guard, check_candor_guard, check_shared_rules, check_heavy_slot_guard, check_deploy_run_time, check_write_gate,
    check_claude_usage_defaults,
    check_restart_pending,
    check_stale_enforcer_plugin,
    check_user_template,
    check_skills,
    check_crons,
    check_scripts,
    check_services,
    check_metrics_arrival,
    check_system,
    check_doubled_tokens,
    check_config,
    check_nginx,
    check_nginx_dir_purity,
    check_blocked_ip_false_positives,
    check_governance,
    check_hook_drift,
    check_local_hooksPath_overrides,
    check_pinned_hooks_fresh,
    check_install,
    check_install_sh_refs,
    check_stale_deploys,
    check_repo_local_cortex_dir,
    check_stale_skills,
    check_deploy_checksums,
    check_script_naming,
    check_skills_version,
    check_skills_loadable,
    check_skill_fences,
    check_skill_stubs,
    check_task_db,
    check_task_lifecycle_v2,
    check_skill_drift,
    check_mycortex_parity,
    check_mem_plugins,
    check_cron_runtime_scripts,
    check_langfuse_observability,
    check_restraint_registry,
    check_bus_grant_expiry,
    check_fleet_gateway,
    check_fleet_env,
    check_cron_bridge_migration,
    check_cron_bridge_ownership,
    check_model_default,
    check_bridge_unit_killmode,
    check_orphan_cycle_resolution,
    check_paused_cron_reasons,
    check_review_provenance,
    check_stale_loop_gov_daemon,
    check_task_id_hygiene,
    check_collector_health,
    check_harness_registry,
    check_harness_doc_conflicts,
    check_source_dir,
)
from .fix import apply_fixes
from .gateway_integrations import check_gateway_integrations
from .bus_alert import dispatch_bus_alerts
from .task_integrity import check_task_model_integrity, check_task_query_scoping
from . import dispositions


def _flag_value(flag: str) -> str:
    """Value of ``--flag <value>`` (or ``--flag=<value>``) from argv, else "".

    The CLI parses its flags as a set, which cannot carry values; this reads the value forms
    without disturbing that.
    """
    argv = sys.argv[1:]
    for i, tok in enumerate(argv):
        if tok == flag and i + 1 < len(argv):
            return argv[i + 1]
        if tok.startswith(flag + "="):
            return tok.split("=", 1)[1]
    return ""


def _print_timings(timings):
    """Print per-check wall-clock, slowest first, with share of total."""
    total = sum(t for _, t in timings) or 1e-9
    print("\n  ── Per-check timing (doctor %i checks) ──" % len(timings))
    print(f"  {'check':<40} {'ms':>8} {'%':>6}   total {total:.1f}s")
    for name, dt in sorted(timings, key=lambda x: -x[1]):
        print(f"  {name:<40} {dt*1000:8.0f} {100*dt/total:6.1f}%")


# The config names derived from the fleet repo (config.py). A check whose code reads
# one of them needs the repo; when no fleet clone was found it SKIPs (fix `fleet
# install`) instead of failing against a placeholder path.
_REPO_NAMES = frozenset({"FLEET_REPO", "SCRIPTS_SRC", "INSTALL_CRONS", "FLEET_UPDATE",
                         "INSTALL_ORCH_CRONS", "INSTALL_DREAM_CRONS", "INSTALL_SCRIPT",
                         "INSTALL_OLLAMA", "INSTALL_SCORE_HOOK", "SYMLINK_AUDIT",
                         "MCP_SERVERS_DIR", "REPO_OWNERS_TEMPLATE"})


def _needs_repo(fn) -> bool:
    code = getattr(fn, "__code__", None)
    if code is None:
        return False
    names = set(code.co_names)
    for const in code.co_consts:          # nested functions / comprehensions
        if hasattr(const, "co_names"):
            names |= set(const.co_names)
    return bool(names & _REPO_NAMES)


def _repo_guard(fn):
    from . import config
    if config.FLEET_REPO_FOUND or not _needs_repo(fn):
        return fn

    def skipped(res):
        res.add(fn.__name__.replace("check_", "").replace("_", " ").capitalize(), "SKIP",
                f"no steadfaste-fleet clone found ({config.FLEET_REPO_WHY})",
                "fleet install (from your clone: ops/install/install.sh or quick-start.sh "
                "records it)")
    skipped.__name__ = fn.__name__
    return skipped


def main():
    args = set(sys.argv[1:])
    res = Results()
    res.json_mode = "--json" in args
    res.show_fixes = "--quiet" not in args
    do_fix = "--fix" in args
    do_watch = "--watch" in args
    do_bus_alert = "--bus-alert" in args
    do_quick = "--quick" in args
    do_timing = "--timing" in args
    compact = "--quiet" in args
    list_dispositions = "--dispositions" in args
    want_disposition = _flag_value("--disposition")
    # FAIL-SOFT read (see fleet_doctor.dispositions): an unreadable store reports everything as
    # undisposed, which is the visible direction, and must never stop a doctor run.
    res.dispositions = dispositions.load()

    all_checks = [
        check_repo,
        check_deployed_gate_smoke,
        check_adversarial_review,
        check_dev_repo_agents,
        check_dev_repo_claude,
        check_claude_no_verify_hook,
        check_session_store_guard, check_candor_guard, check_shared_rules, check_heavy_slot_guard, check_deploy_run_time, check_write_gate,
        check_claude_automode_scope,
        check_claude_usage_defaults,
        check_lane_models,
        check_test_lanes,
        check_restart_pending,
        check_user_template,
        check_skills,
        check_crons,
        check_scripts,
        check_services,
        check_metrics_arrival,
        check_system,
        check_doubled_tokens,
        check_config,
        check_nginx,
        check_nginx_dir_purity,
        check_blocked_ip_false_positives,
        check_governance,
        check_harness_registry,
        check_harness_doc_conflicts,
        check_source_dir,
        check_mcp_manifest,
        check_local_hooksPath_overrides,
        check_install,
        check_install_sh_refs,
        check_stale_deploys,
        check_repo_local_cortex_dir,
        check_stale_premigration_home,
        check_env_backup_sprawl,
        check_stale_skills,
        check_deploy_checksums,
        check_script_naming,
        check_skills_version,
        check_skills_loadable,
        check_skill_fences,
        check_skill_stubs,
        check_task_db,
        check_task_lifecycle_v2,
        check_skill_drift,
        check_mycortex_parity,
        check_mem_plugins,
        check_jev_layer,
        check_mcp_role_names,
        check_mcp_command_paths,
        check_mcp_server_identity,
        check_hook_drift,
        check_cron_runtime_scripts,
        check_langfuse_observability,
        check_restraint_registry,
        check_bus_grant_expiry,
        check_fleet_gateway,
        check_gateway_integrations,
        check_fleet_env,
        check_cron_bridge_migration,
        check_cron_bridge_ownership,
        check_model_default,
        check_provider_policy,
        check_bridge_unit_killmode,
        check_orphan_cycle_resolution,
        check_paused_cron_reasons,
        check_review_provenance,
        check_task_model_integrity,
        check_task_query_scoping,
        check_stale_loop_gov_daemon,
        check_stale_enforcer_plugin,
        check_task_id_hygiene,
        check_collector_health,
        check_container_socket,
        check_docker_caller_ratchet,
        ]

    if do_quick:
        all_checks = [
            check_repo,
            check_dev_repo_agents,
            check_dev_repo_claude,
            check_claude_no_verify_hook,
            check_session_store_guard, check_candor_guard, check_shared_rules, check_heavy_slot_guard, check_deploy_run_time, check_write_gate,
            check_claude_usage_defaults,
            check_lane_models,
            check_restart_pending,
            check_stale_enforcer_plugin,
            check_crons,
            check_scripts,
            check_services,
            check_system,
            check_doubled_tokens,
            check_config,
            check_governance,
            check_harness_registry,
            check_source_dir,
            check_hook_drift,
            check_local_hooksPath_overrides,
            check_pinned_hooks_fresh,
            check_install,
            check_skill_stubs,
        ]
        if not res.json_mode:
            print("Steadfaste Fleet Doctor — Quick Check")

    all_checks = [_repo_guard(fn) for fn in all_checks]

    if list_dispositions:
        store = dispositions.load()
        if not store:
            print("No doctor dispositions recorded — every warning/info check is UNDISPOSED.")
            sys.exit(0)
        for name in sorted(store):
            entry = store[name]
            print(f"  {name}: {dispositions.describe(name, store)}"
                  f"  reason: {entry.get('reason', '')}")
        sys.exit(0)

    if want_disposition:
        # Run the checks FIRST, so the record is validated against the CURRENT state: a name that
        # does not exist must not create a phantom disposition, and 'fixed' must not be claimed
        # while the check still warns (review findings ADV-0-1/ADV-0-3).
        for fn in all_checks:
            fn(res)
        try:
            rec = dispositions.record(want_disposition, _flag_value("--as"),
                                      _flag_value("--owner"), _flag_value("--reason"),
                                      checks=res.checks)
        except dispositions.DispositionError as e:
            # NOT soft, deliberately (review finding ADV-0-2): an explicit record that failed must
            # be visible and non-zero, or the caller believes a decision was recorded that was not.
            print(f"  ❌ disposition NOT recorded: {e}", file=sys.stderr)
            sys.exit(1)
        print(f"  ✅ recorded: {want_disposition} → {rec['disposition']} (owner {rec['owner']})")
        res.dispositions = dispositions.load()
        print(f"     {len(res.undisposed())} warning/info check(s) still undisposed")
        sys.exit(0)

    if do_watch:
        while True:
            res = Results()
            res.json_mode = False
            res.show_fixes = not compact
            res.dispositions = dispositions.load()
            for fn in all_checks:
                fn(res)
            res.print_summary(compact=compact)

            if not res.json_mode and (res.warn_count > 0 or res.fail_count > 0):
                print("  ═══════════════════════════════════════════════════")
                print("  🔧 REQUIRED ACTIONS — resolve each ⚠️  or ❌ above")
                print()
                needs_fix = [c for c in res.checks if c["status"] != "PASS" and c["fix"]]
                if needs_fix:
                    for c in needs_fix:
                        print(f"    {c['fix']}")
                print()
                print("  After resolving, run doctor again to confirm.")
                print("  ═══════════════════════════════════════════════════\n")
                time.sleep(30)
    else:
        timings = [] if do_timing else None
        for fn in all_checks:
            t0 = time.perf_counter()
            fn(res)
            if timings is not None:
                timings.append((fn.__name__, time.perf_counter() - t0))
        if do_bus_alert:
            dispatch_bus_alerts(res)
        res.print_summary(compact=compact)
        if timings:
            _print_timings(timings)

        if not res.json_mode and (res.warn_count > 0 or res.fail_count > 0):
            print("  ═══════════════════════════════════════════════════")
            print("  🔧 REQUIRED ACTIONS — resolve each ⚠️  or ❌ above")
            print()
            needs_fix = [c for c in res.checks if c["status"] != "PASS" and c["fix"]]
            if needs_fix:
                for c in needs_fix:
                    print(f"    {c['fix']}")
            print()
            print("  After resolving, run doctor again to confirm.")
            print("  ═══════════════════════════════════════════════════\n")

        if do_fix:
            apply_fixes(res)
            res2 = Results()
            res2.json_mode = res.json_mode
            res2.show_fixes = res.show_fixes
            for fn in all_checks:
                fn(res2)
            if not res2.json_mode:
                print("\n  ── Post-fix recheck ──")
            res2.print_summary(compact=compact)

    if res.fail_count > 0:
        sys.exit(2)
    elif res.warn_count > 0:
        sys.exit(1)
    else:
        sys.exit(0)
