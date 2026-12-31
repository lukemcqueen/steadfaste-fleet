"""Fleet wiring for the isolated Codex app-server reviewer."""

import importlib.util
import os
import sys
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
    def test_uses_only_the_configured_cli_model_and_existing_codex_login(self):
        env = {"CODEX_REVIEWER_MODEL": "gpt-6.2-sol", "CODEX_REVIEWER_CLI": "/some/codex",
               "HOME": "/some/home", "PATH": "/some/bin", "CODEX_HOME": "/some/codex-home",
               "OPENAI_API_KEY": "example", "OPENROUTER_API_KEY": "example", "OPENAI_BASE_URL": "example"}
        with patch.object(reviewer, "run_isolated_review", return_value=(VERDICT, USAGE)) as call:
            self.assertEqual(reviewer.call_codex_reviewer("material", 30, env=env), (VERDICT, USAGE))
        call.assert_called_once_with(
            ["/some/codex", "app-server", "--forced-login-method", "chatgpt", "--listen", "stdio://"],
            "material", model="gpt-6.2-sol", timeout=30,
            env={key: env[key] for key in ("HOME", "PATH", "CODEX_HOME")},
        )
        self.assertEqual(reviewer.codex_reviewer_label(env), LABEL)
        self.assertTrue(reviewer.is_codex_backend({"ADVERSARIAL_REVIEW_BACKEND": "codex"}))
        self.assertFalse(reviewer.is_codex_backend({"ADVERSARIAL_REVIEW_BACKEND": "claude"}))

    def test_missing_model_refuses_before_launch(self):
        with (patch.object(reviewer, "run_isolated_review") as call,
              self.assertRaisesRegex(reviewer.ReviewerError, "GPT model ID")):
            reviewer.call_codex_reviewer("material", env={})
        call.assert_not_called()


class RoutingTests(unittest.TestCase):
    def load(self, name, path):
        spec = importlib.util.spec_from_file_location(name, REPO / path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_close_routes_light_and_heavy_to_codex_and_records_identity(self):
        close = self.load("codex_close_review_test", "mcp-servers/loop-gov-mcp.py")
        with (patch.object(close, "_reviewer_backend", return_value="codex"),
              patch.object(close, "_reviewer_timeout", return_value=90),
              patch.object(close, "codex_reviewer_label", return_value=LABEL),
              patch.object(close, "call_codex_reviewer", return_value=(VERDICT, USAGE)) as codex,
              patch.object(close, "_call_reviewer_llm") as llm,
              patch.object(close, "_record_review_call") as record):
            for tier in ("light", "heavy"):
                with patch.object(close, "_tier", return_value=tier):
                    self.assertEqual(close._call_reviewer("packet", cx={"files": 1}), VERDICT)
                    self.assertEqual(close._reviewer_label({"files": 1}), LABEL)
            self.assertEqual(codex.call_count, 2)
            record.assert_called_with("close", LABEL, USAGE)
            self.assertEqual(close._call_reviewer("packet", cx={"files": 1}, timeout=0.15), VERDICT)
            codex.assert_called_with("packet", timeout=0.15)
            llm.assert_not_called()

    def test_plan_records_codex_usage_and_refuses_failure(self):
        plan = self.load("codex_plan_review_test", "ops/scripts/orch-bus/adversarial-review.py")
        db = Path("unused.sqlite")
        with (patch.object(plan, "is_codex_backend", return_value=True),
              patch.object(plan, "codex_reviewer_label", return_value=LABEL),
              patch.object(plan, "call_codex_reviewer", return_value=(VERDICT, USAGE)) as codex,
              patch.object(plan, "_record_review_call") as record):
            self.assertEqual(plan._call_model("packet", str(db)), VERDICT)
            self.assertEqual(plan._reviewer_name(), LABEL)
            record.assert_called_once_with(db, "plan", LABEL, USAGE)
            codex.side_effect = reviewer.ReviewerError("test failure")
            with self.assertRaisesRegex(SystemExit, "Codex reviewer failed"):
                plan._call_model("packet", str(db))
            self.assertEqual(record.call_count, 1)


@unittest.skipUnless(os.environ.get("FLEET_CODEX_REVIEWER_SMOKE") == "1", "opt-in live Codex smoke test")
class LiveIsolationTests(unittest.TestCase):
    def test_review_runs_with_confirmed_instruction_and_tool_isolation(self):
        # The production handshake requires no instruction sources or environments
        # before sending this prompt, even if the signed-in user has global AGENTS.md.
        text, usage = reviewer.call_codex_reviewer("Reply with exactly the one word OK.", timeout=90)
        self.assertEqual(text.strip(), "OK")
        self.assertGreater(usage["prompt_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
