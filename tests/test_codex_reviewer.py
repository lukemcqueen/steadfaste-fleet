"""Fleet wiring for the isolated Codex app-server reviewer."""

import importlib.util
import json
import os
import sys
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "ops" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
from fleet_lib import codex_reviewer as reviewer


VERDICT = '{"verdict":"CLEAN","findings":[]}'
USAGE = {"prompt_tokens": 100, "completion_tokens": 28}
LABEL = "codex:requested:gpt-6.2-sol"


class TransportTests(unittest.TestCase):
    def test_only_transport_deadlines_are_reported_as_review_timeouts(self):
        with (patch.object(reviewer, "run_isolated_review", side_effect=reviewer.CodexRPCDeadline("expired")),
              self.assertRaises(reviewer.CodexReviewTimeout)):
            reviewer.call_codex_reviewer("material", env={})
        with (patch.object(reviewer, "run_isolated_review", side_effect=reviewer.ReviewerError("isolation refused")),
              self.assertRaises(reviewer.CodexReviewError) as failure):
            reviewer.call_codex_reviewer("material", env={})
        self.assertNotIsInstance(failure.exception, reviewer.CodexReviewTimeout)

    def test_uses_only_the_configured_cli_model_and_existing_codex_login(self):
        env = {"CODEX_REVIEWER_MODEL": "gpt-6.2-sol", "CODEX_REVIEWER_CLI": "/some/codex",
               "HOME": "/some/home", "PATH": "/some/bin", "CODEX_HOME": "/some/codex-home",
               "OPENAI_API_KEY": "example", "OPENROUTER_API_KEY": "example", "OPENAI_BASE_URL": "example"}
        with (patch.object(reviewer, "run_isolated_review", return_value=(VERDICT, USAGE)) as call,
              patch.object(reviewer.time, "monotonic", return_value=10)):
            self.assertEqual(reviewer.call_codex_reviewer("material", 30, env=env), (VERDICT, USAGE))
        call.assert_called_once_with(
            ["/some/codex", "app-server", "--forced-login-method", "chatgpt", "--listen", "stdio://"],
            "material", model="gpt-6.2-sol", timeout=30,
            env={key: env[key] for key in ("HOME", "PATH", "CODEX_HOME")},
        )
        self.assertEqual(reviewer.codex_reviewer_label(env), LABEL)
        self.assertTrue(reviewer.is_codex_backend({"ADVERSARIAL_REVIEW_BACKEND": "codex"}))
        self.assertFalse(reviewer.is_codex_backend({"ADVERSARIAL_REVIEW_BACKEND": "claude"}))

    def test_existing_fleet_env_resolution_preserves_a_legacy_model_pin(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True),
              patch.object(Path, "home", return_value=Path(tmp))):
            legacy = Path(tmp) / ".hermes" / ".env"
            legacy.parent.mkdir()
            legacy.write_text("ADVERSARIAL_REVIEW_BACKEND=codex\nCODEX_REVIEWER_MODEL=gpt-6.2-sol\n")
            self.assertTrue(reviewer.is_codex_backend())
            self.assertEqual(reviewer.codex_reviewer_label(depth="deep"), LABEL)

    def test_invalid_override_refuses_before_launch(self):
        with (patch.object(reviewer, "run_isolated_review") as call,
              self.assertRaisesRegex(reviewer.ReviewerError, "GPT model ID")):
            reviewer.call_codex_reviewer("material", env={"CODEX_REVIEWER_MODEL": "astra"})
        call.assert_not_called()

    def test_automatic_routine_and_deep_selection(self):
        for depth, model in (("routine", "gpt-6.2-sol"), ("deep", "gpt-6.3-astra")):
            with (self.subTest(depth=depth),
                  patch.object(reviewer, "run_isolated_review", return_value=(VERDICT, USAGE)) as call):
                text, _ = reviewer.call_codex_reviewer("material", env={}, depth=depth)
                self.assertEqual(text.reviewer_model, f"codex:requested:{model}")
                self.assertEqual(call.call_args.kwargs["model"], model)

    def test_only_explicit_automatic_sol_abstention_escalates(self):
        abstain = '{"verdict":"ABSTAIN","findings":[]}'
        blocking = '{"verdict":"FINDINGS","findings":[{"severity":"high","note":"ABSTAIN"}]}'
        for first, env, expected in (
            (abstain, {}, ["gpt-6.2-sol", "gpt-6.3-astra"]),
            (blocking, {}, ["gpt-6.2-sol"]),
            ("malformed ABSTAIN", {}, ["gpt-6.2-sol"]),
            ('{"verdict":"ABSTAIN","findings":{}}', {}, ["gpt-6.2-sol"]),
            ('{"verdict":"CLEAN","verdict":"ABSTAIN","findings":[]}', {}, ["gpt-6.2-sol"]),
            (abstain, {"CODEX_REVIEWER_MODEL": "gpt-6.2-sol"}, ["gpt-6.2-sol"]),
        ):
            attempts = []
            with (self.subTest(first=first, env=env),
                  patch.object(reviewer, "run_isolated_review", side_effect=[(first, USAGE), (VERDICT, USAGE)]) as call,
                  patch.object(reviewer.time, "monotonic", side_effect=[10, 10, 16])):
                if first == abstain and env:
                    with self.assertRaisesRegex(reviewer.ReviewerError, "abstained"):
                        reviewer.call_codex_reviewer("material", 20, env=env, on_call=lambda *row: attempts.append(row))
                else:
                    text, _ = reviewer.call_codex_reviewer(
                        "material", 20, env=env, on_call=lambda *row: attempts.append(row))
                    self.assertEqual(text, VERDICT if len(expected) == 2 else first)
                self.assertEqual([c.kwargs["model"] for c in call.call_args_list], expected)
                self.assertEqual([row[0] for row in attempts], [f"codex:requested:{m}" for m in expected])
                self.assertTrue(all("material" not in row[2] for row in attempts))
                if len(expected) == 2:
                    self.assertEqual(call.call_args.kwargs["timeout"], 14)
                    self.assertIn("abstain", attempts[-1][2])

    def test_escalation_does_not_launch_after_the_deadline(self):
        abstain = '{"verdict":"ABSTAIN","findings":[]}'
        with (patch.object(reviewer, "run_isolated_review", return_value=(abstain, USAGE)) as call,
              patch.object(reviewer.time, "monotonic", side_effect=[10, 10, 12]),
              self.assertRaisesRegex(reviewer.ReviewerError, "gpt-6.3-astra.*no time left")):
            reviewer.call_codex_reviewer("material", 2, env={})
        call.assert_called_once()

    def test_astra_abstention_or_transport_failure_stops(self):
        abstain = '{"verdict":"ABSTAIN","findings":[]}'
        for response, count, model in (
            ([(abstain, USAGE), (abstain, USAGE)], 2, "gpt-6.3-astra"),
            ([reviewer.ReviewerError("model unavailable")], 1, "gpt-6.2-sol"),
        ):
            with (patch.object(reviewer, "run_isolated_review", side_effect=response) as call,
                  self.assertRaisesRegex(reviewer.ReviewerError, model)):
                reviewer.call_codex_reviewer("material", env={})
            self.assertEqual(call.call_count, count)


class RoutingTests(unittest.TestCase):
    def load(self, name, path):
        spec = importlib.util.spec_from_file_location(name, REPO / path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_close_reuses_risk_and_tier_without_another_backend(self):
        close = self.load("codex_close_review_test", "mcp-servers/loop-gov-mcp.py")
        light = {"paths": ["src/simple.py", "tests/test_simple.py"], "files": 2, "lines": 25}
        with (patch.object(close, "_reviewer_backend", return_value="codex"),
              patch.object(reviewer, "_setting", side_effect=lambda _name, _env, default="": default),
              patch.object(reviewer, "run_isolated_review", return_value=(VERDICT, USAGE)) as call,
              patch.object(close, "_call_reviewer_llm") as llm,
              patch.object(close, "_record_review_call") as record):
            for cx, model, reason in (
                (light, "gpt-6.2-sol", "routine-review"),
                (dict(light, lines=10000), "gpt-6.3-astra", "deep-review"),
                (dict(light, paths=["src/untested.py"]), "gpt-6.3-astra", "deep-review"),
            ):
                reply = close._call_reviewer("packet", cx=cx)
                label = f"codex:requested:{model}"
                self.assertEqual(reply, VERDICT)
                self.assertEqual(reply.reviewer_model, label)
                self.assertEqual(call.call_args.kwargs["model"], model)
                record.assert_called_with("close", label, USAGE, reviewer_id=reason)
            self.assertEqual(close._call_reviewer("packet", cx=light, timeout=0.15), VERDICT)
            self.assertGreater(call.call_args.kwargs["timeout"], 0)
            self.assertLessEqual(call.call_args.kwargs["timeout"], 0.15)
            llm.assert_not_called()

    def test_range_preserves_advisories_and_never_triages_a_codex_blocker(self):
        close = self.load("codex_range_review_test", "mcp-servers/loop-gov-mcp.py")
        for severity, expected in (("low", "CLEAN"), ("high", "FINDINGS")):
            findings = [{"severity": severity, "finding_id": "range-finding"}]
            reply = reviewer.CodexReviewText(json.dumps({"verdict": "CLEAN", "findings": findings}), LABEL)
            verdict, encoded = close._extract_verdict(reply)
            self.assertEqual((verdict, json.loads(encoded)), (expected, findings))
        with (patch.object(close, "_env_value", return_value="configured-triage"),
              patch.object(close, "_load_judgment_client") as alternate):
            self.assertIsNone(close._triage_findings(findings, "material", reviewer_text=reply))
            alternate.assert_not_called()

    def test_malformed_plan_abstention_never_becomes_a_plan_verdict(self):
        plan = self.load("codex_plan_abstention_test", "ops/scripts/orch-bus/adversarial-review.py")
        for text in ('```json\n{"verdict":"ABSTAIN","findings":[]}\n```',
                     '{"verdict":"FINDINGS","findings":[]}',
                     '{"verdict":"CLEAN","findings":[{"severity":"unknown"}]}', "no verdict"):
            with self.assertRaisesRegex(SystemExit, "no usable verdict"):
                plan._extract_reviewer_json(reviewer.CodexReviewText(text, LABEL))

    def test_range_rejects_malformed_finding_entries(self):
        close = self.load("codex_range_invalid_findings_test", "mcp-servers/loop-gov-mcp.py")
        for finding in (None, "high", {}, {"severity": "unknown"}, {"severity": ["high"]}):
            with self.subTest(finding=finding):
                reply = reviewer.CodexReviewText(
                    json.dumps({"verdict": "CLEAN", "findings": [finding]}), LABEL)
                self.assertEqual(close._extract_verdict(reply), ("UNJUDGED", "[]"))

    def test_duplicate_plan_findings_never_write_a_verdict(self):
        plan = self.load("codex_plan_duplicate_test", "ops/scripts/orch-bus/adversarial-review.py")
        reply = reviewer.CodexReviewText(
            '{"verdict":"CLEAN","findings":[{"severity":"high"}],"findings":[]}', LABEL)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "review.sqlite"
            with self.assertRaisesRegex(SystemExit, "no usable verdict"):
                plan._record(db, 1, "judge", LABEL, reply)
            self.assertFalse(db.exists())

    def test_plan_preserves_a_blocking_finding_under_a_clean_label(self):
        plan = self.load("codex_plan_blocking_test", "ops/scripts/orch-bus/adversarial-review.py")
        reply = reviewer.CodexReviewText('{"verdict":"CLEAN","findings":[{"severity":"high"}]}', LABEL)
        findings, verdict = plan._extract_reviewer_json(reply)
        self.assertEqual(verdict, "FINDINGS")
        self.assertEqual(plan._blocking_of(findings, verdict), [{"severity": "high"}])

    def test_plan_cli_depth_and_attempt_ledger_record_final_identity(self):
        plan = self.load("codex_plan_review_test", "ops/scripts/orch-bus/adversarial-review.py")
        astra = "codex:requested:gpt-6.3-astra"
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(plan, "is_codex_backend", return_value=True),
              patch.object(reviewer, "_setting", side_effect=lambda _name, _env, default="": default),
              patch.object(reviewer, "run_isolated_review", side_effect=[
                  (VERDICT, USAGE), ('{"verdict":"ABSTAIN","findings":[]}', USAGE), (VERDICT, USAGE),
                  reviewer.ReviewerError("model unavailable")]) as codex):
            db = Path(tmp) / "review.sqlite"
            args = ["review", "--db", str(db), "--review", "--reviewer-id", "judge",
                    "--material", "secret review material"]
            for cycle, flags in ((1, []), (2, ["--review-depth", "routine"])):
                with patch.object(sys, "argv", args + ["--cycle-id", str(cycle)] + flags):
                    self.assertEqual(plan.main(), 0)
            with self.assertRaisesRegex(SystemExit, "gpt-6.3-astra.*model unavailable"):
                plan._call_model("packet", str(db))
            self.assertEqual([c.kwargs["model"] for c in codex.call_args_list],
                             ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.3-astra"])
            with sqlite3.connect(db) as conn:
                self.assertEqual(conn.execute(
                    "SELECT reviewer_model, reviewer_id FROM review_calls ORDER BY rowid").fetchall(), [
                        (astra, "deep-review"), (LABEL, "routine-review:abstained"),
                        (astra, "escalated:sol-abstained"), (astra, "deep-review:failed")])
                self.assertEqual(conn.execute(
                    "SELECT reviewer_model FROM adversarial_reviews ORDER BY cycle_id").fetchall(),
                    [(astra,), (astra,)])


@unittest.skipUnless(os.environ.get("FLEET_CODEX_REVIEWER_SMOKE") == "1", "opt-in live Codex smoke test")
class LiveIsolationTests(unittest.TestCase):
    def test_review_runs_on_both_models_with_confirmed_isolation(self):
        # The production handshake requires no instruction sources or environments
        # before sending this prompt, even if the signed-in user has global AGENTS.md.
        for model in ("gpt-6.2-sol", "gpt-6.3-astra"):
            with self.subTest(model=model):
                env = dict(os.environ, CODEX_REVIEWER_MODEL=model)
                text, usage = reviewer.call_codex_reviewer(
                    "Reply with exactly the one word OK.", timeout=90, env=env)
                self.assertEqual(text.strip(), "OK")
                self.assertEqual(text.reviewer_model, f"codex:requested:{model}")
                self.assertGreater(usage["prompt_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
