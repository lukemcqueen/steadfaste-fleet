"""Run a single prompt on a tool-free, ephemeral Codex app-server thread."""

from __future__ import annotations

from itertools import chain
import json
import math
import os
import select
import subprocess
import tempfile
import time

from fleet_lib.claude_reviewer import ReviewerBillingRefused, ReviewerError

_MAX_FRAME = 8 * 1024 * 1024
_MAX_PENDING_BYTES = 8 * 1024 * 1024
_MAX_PENDING_MESSAGES = 256
_BASE_INSTRUCTIONS = "You are an independent reviewer. Review only the material supplied in the prompt."
_DEVELOPER_INSTRUCTIONS = "Follow the review rubric and return the requested verdict format."
_TEXT_ITEMS = ("agentMessage", "reasoning", "userMessage")
_TEXT_DELTAS = {"item/agentMessage/delta", "item/reasoning/summaryTextDelta",
                "item/reasoning/summaryPartAdded", "item/reasoning/textDelta"}


class CodexRPCDeadline(ReviewerError):
    """The isolated app-server exceeded its I/O deadline."""


class CodexRPCTransient(ReviewerError):
    """A terminal transport failure or a completed turn with an empty answer."""


class _Stdio:
    def __init__(self, process: subprocess.Popen, deadline: float):
        self.stdin = process.stdin.fileno()
        self.stdout = process.stdout.fileno()
        os.set_blocking(self.stdin, False)
        os.set_blocking(self.stdout, False)
        self.deadline = deadline
        self.buffer = bytearray()
        self.request_id = 0
        self.notifications = []
        self.pending_bytes = 0
        self.frame_bytes = 0

    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise CodexRPCDeadline("Codex reviewer exceeded its wall-clock timeout")
        return remaining

    def send(self, method, params=None, request_id=None):
        message = {"jsonrpc": "2.0", "method": method}
        if request_id is not None:
            message["id"] = request_id
        if params is not None:
            message["params"] = params
        data = memoryview((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        while data:
            if not select.select([], [self.stdin], [], self._remaining())[1]:
                raise CodexRPCDeadline("Codex reviewer exceeded its wall-clock timeout")
            try:
                data = data[os.write(self.stdin, data):]
            except BlockingIOError:
                continue

    def receive(self):
        while True:
            self._remaining()
            end = self.buffer.find(b"\n")
            if end > _MAX_FRAME or (end == -1 and len(self.buffer) > _MAX_FRAME):
                raise ReviewerError("Codex reviewer returned an oversized frame")
            if end >= 0:
                line = self.buffer[:end]
                del self.buffer[:end + 1]
                self.frame_bytes = end + 1
                break
            if not select.select([self.stdout], [], [], self._remaining())[0]:
                raise CodexRPCDeadline("Codex reviewer exceeded its wall-clock timeout")
            try:
                chunk = os.read(self.stdout, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                raise ReviewerError("Codex reviewer app-server closed before returning an answer")
            self.buffer.extend(chunk)
        try:
            message = json.loads(line)
        except (ValueError, UnicodeError) as exc:
            raise ReviewerError("Codex reviewer returned malformed JSON") from exc
        if not isinstance(message, dict):
            raise ReviewerError("Codex reviewer returned an invalid protocol message")
        if "method" in message and "id" in message:
            raise ReviewerError("Codex reviewer requested an unexpected client action")
        return message

    def request(self, method, params):
        self.request_id += 1
        self.send(method, params, self.request_id)
        while True:
            message = self.receive()
            if type(message.get("id")) is int and message["id"] == self.request_id:
                result = message.get("result")
                if "error" in message or not isinstance(result, dict):
                    raise ReviewerError(f"Codex reviewer app-server rejected {method}")
                return result
            if not isinstance(message.get("method"), str) or "id" in message:
                raise ReviewerError("Codex reviewer returned an unexpected response")
            if message["method"] in {"error", "model/rerouted"}:
                raise ReviewerError("Codex app-server reported a reviewer error or rerouted model")
            self.pending_bytes += self.frame_bytes
            if (self.pending_bytes > _MAX_PENDING_BYTES
                    or len(self.notifications) >= _MAX_PENDING_MESSAGES):
                raise ReviewerError("Codex reviewer returned too many pending notifications")
            self.notifications.append(message)

    def startup_notifications(self):
        # Some servers deliver a response and a following event in the same
        # write. Inspect those trailing frames as well as the queued events.
        for notification in self.notifications:
            yield notification
        self.notifications.clear()
        yield from self.buffered_notifications()

    def buffered_notifications(self):
        while self.buffer:
            yield self.receive()


def _isolated_thread(rpc, model):
    rpc.request("initialize", {
        "clientInfo": {"name": "fleet_reviewer", "version": "1.0"},
        "capabilities": {"experimentalApi": True, "explicitGatewayOauth": True},
    })
    rpc.send("initialized")
    account = rpc.request("account/read", {"refreshToken": False}).get("account")
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        raise ReviewerBillingRefused("Codex reviewer requires a stored ChatGPT login on this host")
    started = rpc.request("thread/start", {
        "isolatedDynamicTools": True, "ephemeral": True, "environments": [],
        "runtimeWorkspaceRoots": [], "dynamicTools": [], "approvalPolicy": "never",
        "baseInstructions": _BASE_INSTRUCTIONS, "developerInstructions": _DEVELOPER_INSTRUCTIONS,
        "model": model, "modelProvider": "openai", "allowProviderModelFallback": False,
    })
    thread = started.get("thread")
    if (started.get("isolatedDynamicTools") is not True or started.get("approvalPolicy") != "never"
            or started.get("instructionSources") != [] or started.get("runtimeWorkspaceRoots") != []
            or not isinstance(thread, dict) or thread.get("environments") != []
            or thread.get("ephemeral") is not True or thread.get("turns") != []):
        raise ReviewerError("Codex app-server did not attest an isolated, empty reviewer thread")
    if started.get("model") != model or started.get("modelProvider") != "openai":
        raise ReviewerError("Codex app-server selected a different reviewer model or provider")
    thread_id = thread.get("id")
    if not isinstance(thread_id, str) or not thread_id:
        raise ReviewerError("Codex app-server returned no reviewer thread ID")
    # The thread/start attestation establishes isolation. Queued and already
    # buffered frames give an extra consistency check. The pipe can still
    # deliver later events; any such tool event invalidates the turn in
    # _review_turn. Waiting for a quiet pipe cannot establish isolation.
    for notification in rpc.startup_notifications():
        method = notification.get("method")
        if (not isinstance(method, str) or method.startswith(("item/", "turn/", "mcpServer/"))
                or method in {"thread/tokenUsage/updated", "error", "model/rerouted"}):
            raise ReviewerError("Codex app-server reported unexpected activity before review startup")
    return thread_id


def _usage(params):
    usage = params.get("tokenUsage")
    totals = usage.get("total") if isinstance(usage, dict) else None
    names = {"inputTokens": "prompt_tokens", "cachedInputTokens": "cached_prompt_tokens",
             "outputTokens": "completion_tokens", "reasoningOutputTokens": "reasoning_tokens"}
    if not isinstance(totals, dict) or any(type(totals.get(key)) is not int or totals[key] < 0 for key in names):
        raise ReviewerError("Codex app-server reported invalid reviewer token usage")
    if totals["cachedInputTokens"] > totals["inputTokens"] or totals["reasoningOutputTokens"] > totals["outputTokens"]:
        raise ReviewerError("Codex app-server reported inconsistent reviewer token usage")
    result = {name: totals[key] for key, name in names.items()}
    result["completion_tokens_details"] = {"reasoning_tokens": result.pop("reasoning_tokens")}
    return result


def _item_type(item):
    if not isinstance(item, dict) or item.get("type") not in _TEXT_ITEMS:
        raise ReviewerError("Codex app-server returned a tool invocation or unsupported reviewer item")
    return item["type"]


def _review_turn(rpc, thread_id, prompt):
    response = rpc.request("turn/start", {
        "threadId": thread_id, "environments": [], "approvalPolicy": "never", "effort": "low",
        "input": [{"type": "text", "text": prompt, "text_elements": []}],
    }).get("turn")
    if not isinstance(response, dict) or not isinstance(turn_id := response.get("id"), str) or not turn_id:
        raise ReviewerError("Codex app-server returned no reviewer turn ID")
    items = response.get("items")
    if not isinstance(items, list):
        raise ReviewerError("Codex app-server returned an invalid reviewer start snapshot")
    for item in items:
        _item_type(item)
    final_answer = None
    usage = None
    pending = iter(rpc.notifications)
    while True:
        message = next(pending, None) or rpc.receive()
        method = message.get("method")
        params = message.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict):
            raise ReviewerError("Codex app-server returned an invalid notification")
        if method == "error" and params.get("threadId") == thread_id and params.get("turnId") == turn_id:
            error = params.get("error")
            info = error.get("codexErrorInfo") if isinstance(error, dict) else None
            if isinstance(info, dict) and any(isinstance(value, dict) and value.get("httpStatusCode") == 429
                                              for value in info.values()):
                # The app-server owns any retry it has already scheduled.
                if params.get("willRetry") is True:
                    continue
                if params.get("willRetry") is False:
                    raise CodexRPCTransient("Codex reviewer HTTP 429")
        if method in {"error", "model/rerouted"}:
            raise ReviewerError("Codex app-server reported a reviewer error or rerouted model")
        if method in {"item/started", "item/completed", "thread/tokenUsage/updated", "turn/completed"}:
            if params.get("threadId") != thread_id:
                raise ReviewerError("Codex app-server returned a notification for a different thread")
            if method != "turn/completed" and params.get("turnId") != turn_id:
                raise ReviewerError("Codex app-server returned a notification for a different turn")
        if method in {"item/started", "item/completed"}:
            item = params.get("item")
            kind = _item_type(item)
            if method == "item/completed" and kind == "agentMessage" and item.get("phase") == "final_answer":
                answer = item.get("text")
                if final_answer is not None or not isinstance(answer, str):
                    raise ReviewerError("Codex reviewer returned an empty or ambiguous final answer")
                final_answer = answer
        elif method == "thread/tokenUsage/updated":
            usage = _usage(params)
        elif method == "turn/completed":
            turn = params.get("turn")
            if (not isinstance(turn, dict) or turn.get("id") != turn_id or turn.get("status") != "completed"
                    or turn.get("error") is not None or not isinstance(turn.get("items"), list)):
                raise ReviewerError("Codex reviewer turn did not complete successfully")
            completed_answers = []
            for item in turn["items"]:
                if _item_type(item) == "agentMessage" and item.get("phase") == "final_answer":
                    completed_answers.append(item.get("text"))
            if completed_answers and completed_answers != [final_answer]:
                raise ReviewerError("Codex reviewer returned inconsistent final answers")
            if final_answer is None or usage is None:
                raise ReviewerError("Codex reviewer did not return a complete answer and measured usage")
            # Completion is the protocol boundary. Check the current receive
            # batch as well, without waiting for possible subsequent events.
            for event in chain(pending, rpc.buffered_notifications()):
                method = event.get("method")
                if (not isinstance(method, str) or method.startswith(("item/", "turn/", "mcpServer/"))
                        or method in {"error", "model/rerouted", "thread/tokenUsage/updated"}):
                    raise ReviewerError("Codex app-server reported unexpected activity after review completion")
            if not final_answer.strip():
                raise CodexRPCTransient("Codex reviewer returned an empty final answer")
            return final_answer, usage
        elif method.startswith(("item/", "mcpServer/")) and method not in _TEXT_DELTAS:
            raise ReviewerError("Codex app-server returned an unsupported reviewer activity notification")


def _exchange(rpc, prompt, model):
    thread_id = _isolated_thread(rpc, model)
    return _review_turn(rpc, thread_id, prompt)


def run_isolated_review(command: list[str], prompt: str, *, model: str, timeout: float, env: dict) -> tuple[str, dict]:
    """Require an isolated thread before sending a prompt. One deadline covers all I/O."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ReviewerError("Codex reviewer timeout must be positive and finite")
    deadline = time.monotonic() + timeout
    try:
        with tempfile.TemporaryDirectory(prefix="codex-reviewer-") as neutral:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, cwd=neutral, env=env, bufsize=0)
            try:
                rpc = _Stdio(process, deadline)
                return _exchange(rpc, prompt, model)
            finally:
                if process.poll() is None:
                    process.kill()
                process.stdin.close()
                process.stdout.close()
                process.wait(timeout=1)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReviewerError(f"Codex reviewer app-server could not run ({type(exc).__name__})") from exc
