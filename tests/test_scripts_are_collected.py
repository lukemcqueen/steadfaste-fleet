"""Every tests/**/test_*.py must hold a test pytest can collect.

A plain script named test_*.py is collected as nothing: pytest passes, its failures are never seen, and no
test receipt can cover a change that selects it. Two of them failed on main unnoticed until 2026-12-28.
"""
import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent

# Scripts from before this check. The list only shrinks: give a script a pytest test, then delete its line.
KNOWN_SCRIPTS = {
    "test_agent_remediate_apply.py",
    "test_autonomy_classifier.py",
    "test_blob_cap_message.py",
    "test_deploy_drift_audit.py",
    "test_derived_close.py",
    "test_dogfood_landing_evidence.py",
    "test_extract_human_messages.py",
    "test_governance_lock_lifecycle_claims.py",
    "test_loop_gov_db_lock_recovery.py",
    "test_loop_gov_lock_watchdog.py",
    "test_loop_gov_multi_session.py",
    "test_loop_gov_review_leak.py",
    "test_loop_gov_stale_purge.py",
    "test_mcp_health_watchdog.py",
    "test_no_verify_audit_dedup.py",
    "test_orch_skill_lifecycle_contracts.py",
    "test_pending_cycle_watchdog.py",
    "test_push_receipt_hook_live.py",
    "test_readme_references.py",
    "test_reconcile_stranded_skills.py",
    "test_repo_local_cortex_dir_check.py",
    "test_review_queue_sweep.py",
    "test_review_receipt_gate.py",
    "test_review_receipt_writer.py",
    "test_stalled_rebase_abort.py",
    "test_terminal_transition_releases_session.py",
}


def holds_a_test(body) -> bool:
    """A test function, or a class with one or that inherits them, at module level or under if/try/with."""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test"):
                return True
        elif isinstance(node, ast.ClassDef):
            if node.bases and node.name.startswith("Test") or holds_a_test(node.body):
                return True
        elif isinstance(node, (ast.If, ast.Try, ast.With)) and holds_a_test(node.body):
            return True
    return False


def scripts_under(root: Path) -> set:
    return {p.relative_to(root).as_posix() for p in root.rglob("test_*.py")
            if not holds_a_test(ast.parse(p.read_text(encoding="utf-8")).body)}


def test_no_new_test_file_is_invisible_to_pytest():
    new = scripts_under(TESTS) - KNOWN_SCRIPTS
    assert not new, f"pytest collects nothing from {sorted(new)}: add a def test_...() that runs the checks"


def test_the_known_list_only_shrinks():
    done = KNOWN_SCRIPTS - scripts_under(TESTS)
    assert not done, f"no longer scripts, delete from KNOWN_SCRIPTS: {sorted(done)}"


def test_a_script_is_told_from_a_test_file(tmp_path):
    (tmp_path / "test_script.py").write_text(
        "def check(): pass\ndef main(): check()\nif __name__ == '__main__':\n    main()\n")
    (tmp_path / "test_function.py").write_text("def test_a(): pass\n")
    (tmp_path / "test_class.py").write_text("class TestA:\n    def test_a(self): pass\n")
    assert scripts_under(tmp_path) == {"test_script.py"}
