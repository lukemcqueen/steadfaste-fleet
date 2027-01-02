import sys
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "ops" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from fleet_lib import codex_rpc
from fleet_lib.claude_reviewer import ReviewerBillingRefused, ReviewerError

MODEL = "gpt-6.2-sol"
PROMPT = "confidential review material"
VERDICT = '{"verdict":"CLEAN","findings":[]}'
THREAD = {"id": "thread-1", "ephemeral": True, "environments": [], "turns": []}
STARTED = {"thread": THREAD, "isolatedDynamicTools": True, "instructionSources": [],
           "runtimeWorkspaceRoots": [], "model": MODEL, "modelProvider": "openai", "approvalPolicy": "never"}
ITEM = {"type": "agentMessage", "phase": "final_answer", "text": VERDICT}
TURN_RECEIPT = {"id": "turn-1", "status": "completed", "items": [ITEM], "error": None}
NATIVE_USAGE = {"inputTokens": 100, "cachedInputTokens": 80, "outputTokens": 20, "reasoningOutputTokens": 10}


def notice(method, **params):
    return {"method": method, "params": {"threadId": "thread-1", "turnId": "turn-1", **params}}


class FakeConnection:
    def __init__(self, started=None, account_type="chatgpt", event=None):
        self.calls = []
        self.notifications = []
        self.responses = {
            "initialize": {}, "account/read": {"account": {"type": account_type}},
            "thread/start": STARTED if started is None else started,
            "turn/start": {"turn": {"id": "turn-1", "status": "inProgress", "items": []}},
        }
        self.events = [
            notice("item/completed", item=ITEM),
            notice("thread/tokenUsage/updated", tokenUsage={"total": NATIVE_USAGE}),
            notice("turn/completed", turn=TURN_RECEIPT),
        ]
        if event is not None:
            self.events.insert(0, event)

    def request(self, method, params):
        self.calls.append((method, params))
        return self.responses[method]

    def send(self, method):
        self.calls.append((method, None))

    def receive(self):
        return self.events.pop(0)

    def startup_notifications(self):
        yield from self.notifications

    def buffered_notifications(self):
        return iter(())


class TestExchange(unittest.TestCase):
    def test_terminal_http_429_is_distinct_from_model_rerouting_and_redacts_provider_text(self):
        error = {"message": PROMPT, "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}}}
        rpc = FakeConnection(event=notice("error", error=error, willRetry=False))
        with self.assertRaisesRegex(ReviewerError, "HTTP 429") as failure:
            codex_rpc._exchange(rpc, PROMPT, MODEL)
        self.assertNotIn(PROMPT, str(failure.exception))

    def test_empty_final_answer_is_retryable_only_after_a_matching_completed_turn(self):
        rpc = FakeConnection()
        blank = {**ITEM, "text": ""}
        rpc.events[0] = notice("item/completed", item=blank)
        rpc.events[-1] = notice("turn/completed", turn={**TURN_RECEIPT, "items": [blank]})
        with self.assertRaisesRegex(ReviewerError, "empty final answer"):
            codex_rpc._exchange(rpc, PROMPT, MODEL)

    def test_refuses_to_send_prompt_if_start_does_not_prove_isolation_and_identity(self):
        for started in (
            {**STARTED, "isolatedDynamicTools": False}, {**STARTED, "model": "gpt-other"},
            {**STARTED, "instructionSources": ["AGENTS.md"]}, {**STARTED, "approvalPolicy": "on-request"},
            {**STARTED, "thread": {**THREAD, "environments": None}},
            {**STARTED, "thread": {**THREAD, "ephemeral": False}},
            {key: value for key, value in STARTED.items() if key != "runtimeWorkspaceRoots"},
            {**STARTED, "runtimeWorkspaceRoots": ["/some/workspace"]},
        ):
            with self.subTest(started=started), self.assertRaises(ReviewerError):
                rpc = FakeConnection(started=started)
                try:
                    codex_rpc._exchange(rpc, PROMPT, MODEL)
                finally:
                    self.assertNotIn(PROMPT, repr(rpc.calls))
                    self.assertNotIn("turn/start", [method for method, _ in rpc.calls])

    def test_rejects_a_queued_startup_tool_event_before_sending_review(self):
        rpc = FakeConnection()
        rpc.notifications.append(notice("item/started", item={"type": "mcpToolCall"}))
        with self.assertRaisesRegex(ReviewerError, "unexpected activity before review startup"):
            codex_rpc._exchange(rpc, PROMPT, MODEL)
        self.assertNotIn("turn/start", [method for method, _ in rpc.calls])
        self.assertNotIn(PROMPT, repr(rpc.calls))

    def test_accepts_the_single_final_answer_and_actual_usage(self):
        rpc = FakeConnection()
        self.assertEqual(codex_rpc._exchange(rpc, PROMPT, MODEL), (VERDICT, {
            "prompt_tokens": 100, "cached_prompt_tokens": 80, "completion_tokens": 20,
            "completion_tokens_details": {"reasoning_tokens": 10},
        }))
        self.assertEqual([method for method, _ in rpc.calls],
                         ["initialize", "initialized", "account/read", "thread/start", "turn/start"])
        started = rpc.calls[-2][1]
        self.assertIs(started["isolatedDynamicTools"], True)
        self.assertEqual(started["dynamicTools"], [])
        self.assertIs(started["allowProviderModelFallback"], False)
        self.assertEqual(rpc.calls[-1][1]["input"][0]["text"], PROMPT)

    def test_rejects_call_if_auth_is_not_chatgpt(self):
        rpc = FakeConnection(account_type="apiKey")
        with self.assertRaises(ReviewerBillingRefused):
            codex_rpc._exchange(rpc, PROMPT, MODEL)
        self.assertNotIn(PROMPT, repr(rpc.calls))

    def test_rejects_tool_activity_and_model_reroutes(self):
        for event in (notice("item/started", item={"type": "mcpToolCall"}),
                      notice("mcpServer/startupStatus/updated"),
                      notice("model/rerouted")):
            with self.subTest(event=event), self.assertRaises(ReviewerError):
                codex_rpc._exchange(FakeConnection(event=event), PROMPT, MODEL)

    def test_rejects_tool_activity_in_turn_start_snapshot(self):
        rpc = FakeConnection()
        rpc.responses["turn/start"]["turn"]["items"] = [{"type": "mcpToolCall"}]
        with self.assertRaisesRegex(ReviewerError, "unsupported reviewer item"):
            codex_rpc._exchange(rpc, PROMPT, MODEL)

    def test_rejects_tool_or_usage_event_buffered_after_completion(self):
        for event in (notice("item/started", item={"type": "mcpToolCall"}),
                      notice("thread/tokenUsage/updated", tokenUsage={"total": {**NATIVE_USAGE, "outputTokens": 22}})):
            rpc = FakeConnection()
            with (self.subTest(method=event["method"]),
                  patch.object(rpc, "buffered_notifications", return_value=iter([event])),
                  self.assertRaisesRegex(ReviewerError, "unexpected activity after review completion")):
                codex_rpc._exchange(rpc, PROMPT, MODEL)

    def test_checks_final_answer_consistency_when_completion_includes_items(self):
        for items in ([{**ITEM, "text": "different"}], [ITEM, ITEM]):
            rpc = FakeConnection()
            rpc.events[-1] = notice("turn/completed", turn={**TURN_RECEIPT, "items": items})
            with self.subTest(items=items), self.assertRaisesRegex(ReviewerError, "inconsistent final answers"):
                codex_rpc._exchange(rpc, PROMPT, MODEL)
        rpc = FakeConnection()
        rpc.events[-1] = notice("turn/completed", turn={**TURN_RECEIPT, "items": []})
        self.assertEqual(codex_rpc._exchange(rpc, PROMPT, MODEL)[0], VERDICT)

class TestStdio(unittest.TestCase):
    def test_timeout_reaps_process_before_the_next_review_can_start(self):
        started = []
        launch = codex_rpc.subprocess.Popen

        def track(*args, **kwargs):
            proc = launch(*args, **kwargs)
            started.append(proc)
            return proc

        with patch.object(codex_rpc.subprocess, "Popen", side_effect=track):
            for _ in range(2):
                with self.assertRaisesRegex(ReviewerError, "wall-clock timeout"):
                    codex_rpc.run_isolated_review(
                        [sys.executable, "-c", "import time; time.sleep(10)"], PROMPT,
                        model=MODEL, timeout=0.15, env=dict(os.environ))
                self.assertTrue(all(proc.poll() is not None for proc in started))
        self.assertEqual(len(started), 2)

    def test_bounds_pending_notifications_before_the_first_response(self):
        event = (json.dumps(notice("item/started", item={"type": "agentMessage"})) + "\n").encode()
        response = b'{"id":1,"result":{}}\n'
        for byte_limit, count_limit in ((2 * len(event), 99), (1024**2, 2)):
            with (self.subTest(byte_limit=byte_limit, count_limit=count_limit),
                  tempfile.TemporaryFile() as incoming, tempfile.TemporaryFile() as outgoing,
                  patch.object(codex_rpc, "_MAX_PENDING_BYTES", byte_limit),
                  patch.object(codex_rpc, "_MAX_PENDING_MESSAGES", count_limit)):
                incoming.write(event * 3 + response)
                incoming.seek(0)
                rpc = codex_rpc._Stdio(SimpleNamespace(stdin=outgoing, stdout=incoming), time.monotonic() + 3)
                with self.assertRaisesRegex(ReviewerError, "too many pending notifications"):
                    rpc.request("initialize", {})
                self.assertEqual(len(rpc.notifications), 2)

    def test_checks_tool_event_buffered_after_an_otherwise_valid_start_response(self):
        frames = [{"id": 1, "result": {}}, {"id": 2, "result": {"account": {"type": "chatgpt"}}},
                  {"id": 3, "result": STARTED}, notice("item/started", item={"type": "mcpToolCall"})]
        with tempfile.TemporaryFile() as incoming, tempfile.TemporaryFile() as outgoing:
            incoming.write(("\n".join(map(json.dumps, frames)) + "\n").encode())
            incoming.seek(0)
            rpc = codex_rpc._Stdio(SimpleNamespace(stdin=outgoing, stdout=incoming), time.monotonic() + 3)
            with self.assertRaisesRegex(ReviewerError, "unexpected activity before review startup"):
                codex_rpc._exchange(rpc, PROMPT, MODEL)
            outgoing.seek(0)
            self.assertNotIn(PROMPT.encode(), outgoing.read())

    def test_finishes_an_already_started_benign_notification_across_reads(self):
        response = (json.dumps({"id": 1, "result": STARTED}) + "\n").encode()
        event = (json.dumps(notice("thread/started")) + "\n").encode()
        with tempfile.TemporaryFile() as incoming, tempfile.TemporaryFile() as outgoing:
            incoming.write(response + event)
            incoming.seek(0)
            rpc = codex_rpc._Stdio(SimpleNamespace(stdin=outgoing, stdout=incoming), time.monotonic() + 3)
            native_read = os.read
            read_sizes = iter((len(response) + 8, 65536))
            with patch.object(codex_rpc.os, "read", side_effect=lambda fd, size: native_read(fd, next(read_sizes, size))):
                self.assertEqual(rpc.request("thread/start", {}), STARTED)
                self.assertEqual(list(rpc.startup_notifications()), [notice("thread/started")])
                self.assertEqual(rpc.buffer, b"")


if __name__ == "__main__":
    unittest.main()
