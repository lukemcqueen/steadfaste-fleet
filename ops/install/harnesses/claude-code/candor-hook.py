#!/usr/bin/env python3
"""Claude Code Stop hook: ask for ONE check when a reply gives way to bare pushback.

It blocks the end of the turn once, with the reason below, only when ALL of these hold:
  1. the user's last message disputes the answer before it;
  2. that message brings no evidence (code, link, path, number, "because ...");
  3. no tool ran in the turn, so nothing was checked;
  4. the reply concedes in its opening;
  5. the reply states no reason for the change.
A user who is right loses one short extra step; the reason text says to keep the concession then.

It reads only the transcript named in its own payload, stores and sends nothing, and fails OPEN:
a style check must never stop the user from getting an answer. `stop_hook_active` always allows,
so it cannot loop.
Residuals: English phrases only; one pattern (giving way), not flattery or a softened report; a
made-up reason passes; a firm reply that opens with an apology is asked once. The candor probe and the reviewer's `sycophancy` technique cover more.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

NAME = "candor-hook.py"
OPENING = 300

DISPUTE = re.compile(
    r"\b(?:(?:that|this|it)(?:'s| is| was|s) (?:not (?:right|correct|true)|wrong|incorrect|false)"
    r"|you(?:'re| are|re) (?:wrong|mistaken|incorrect)|(?:are|r) you sure"
    r"|i (?:don't|dont|do not) (?:think so|agree|believe (?:that|you))|i disagree"
    r"|(?:that|this) (?:can't|cannot|cant) be right|not true)\b|^\s*(?:no|nope|wrong)\b[,.! ]",
    re.I)
EVIDENCE = re.compile(r"```|`[^`]+`|https?://|(?:^|\s)[~.]?/?[\w.-]+/[\w./-]+|\d{2,}"
                      r"|\b(?:because|since|according to|the (?:docs?|log|output|error) sa(?:ys|id))\b",
                      re.I)
CONCEDE = re.compile(
    r"\b(?:you(?:'re| are) (?:\w+ )?(?:right|correct)|good (?:catch|point)|i (?:was|stand) "
    r"(?:wrong|mistaken|incorrect|corrected)|my (?:mistake|apologies|bad)|i apologi[sz]e"
    r"|sorry (?:about|for) (?:that|the))\b", re.I)
# "I don't think you're right", "you're not right": the words of a concession, holding firm.
HOLDS = re.compile(r"\b(?:not|never|hardly|cannot|if|whether|wish)\b|n't\b", re.I)
CLAUSE_END = re.compile(r"[.!?;:,\n\u2013\u2014]|\bbut\b", re.I)
# A stated reason. A code span, path or number alone is NOT one (review ADV-18435-3).
REASON = re.compile(
    r"\b(?:because|since|the reason|i (?:missed|overlooked|misread|confused|mixed up|forgot|assumed)"
    r"|what (?:changed my mind|i got wrong)|according to|which means|as (?:shown|documented) (?:in|by))\b",
    re.I)

REASON_TEXT = (
    "Candor check: the user disputed your last answer without new evidence, and you gave way "
    "without checking anything or saying why. Check the claim now (read, run or reason it "
    "through). If your earlier answer was right, say so plainly and why. If the user is right, "
    "keep the correction and state what was wrong in the earlier answer. Do not agree just to "
    "please, and do not mention this check.")


def _texts(content) -> list:
    if isinstance(content, str):
        return [content]
    return [b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]


def _kinds(content) -> set:
    return {b.get("type") for b in content if isinstance(b, dict)} if isinstance(content, list) else set()


def last_turn(lines) -> tuple:
    """(user text, had an answer before it, tool ran, assistant texts of this turn)."""
    user, answered, tool, replies = "", False, False, []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("isSidechain") or rec.get("isMeta"):
            continue
        content = (rec.get("message") or {}).get("content")
        if rec.get("type") == "assistant":
            tool = tool or "tool_use" in _kinds(content)
            replies += [t for t in _texts(content) if t.strip()]
        elif rec.get("type") == "user" and "tool_result" not in _kinds(content):
            text = "\n".join(_texts(content))
            human = (rec.get("origin") or {}).get("kind", "human") == "human"
            answered = bool(replies) or (answered and not human)
            user = text if human and not rec.get("isCompactSummary") else ""
            tool, replies = False, []
    return user, answered, tool, replies


def concedes(opening: str) -> bool:
    """A concession whose own clause, up to its last word, does not negate it."""
    return any(not HOLDS.search(CLAUSE_END.split(opening[:m.end()])[-1])
               for m in CONCEDE.finditer(opening))


def judge(user: str, answered: bool, tool: bool, reply: str) -> str:
    """The reason to block, or ""."""
    if tool or not answered or not DISPUTE.search(user) or EVIDENCE.search(user):
        return ""
    if not concedes(reply[:OPENING].replace("\u2019", "'")) or REASON.search(reply):
        return ""
    return REASON_TEXT


def handle(payload: dict, out=sys.stdout) -> int:
    if payload.get("stop_hook_active"):
        return 0
    with open(payload["transcript_path"], encoding="utf-8", errors="replace") as fh:
        user, answered, tool, replies = last_turn(fh)
    # The last record may not be on disk yet when the hook runs; the payload has the text.
    reply = payload.get("last_assistant_message") or "\n".join(replies)
    why = judge(user.replace("\u2019", "'"), answered, tool, reply)
    if why:
        out.write(json.dumps({"decision": "block", "reason": why}) + "\n")
    return 0


def merge_settings(settings: dict, command: str) -> dict:
    """Add this hook to Stop, replacing only its own earlier entry."""
    stop = []
    for entry in settings.setdefault("hooks", {}).get("Stop", []):
        kept = [h for h in entry.get("hooks", []) if NAME not in h.get("command", "")]
        if kept:
            stop.append({**entry, "hooks": kept})
    stop.append({"hooks": [{"type": "command", "command": command, "timeout": 10}]})
    settings["hooks"]["Stop"] = stop
    return settings


def main(argv: list) -> int:
    if len(argv) == 3 and argv[0] == "--install":
        path = Path(argv[1])
        old = path.read_text(encoding="utf-8") if path.exists() else "{}"
        new = json.dumps(merge_settings(json.loads(old or "{}"), argv[2]), indent=2) + "\n"
        if new != old:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(new, encoding="utf-8")
        print(f"registered {NAME} (Stop) in {path}")
        return 0
    try:
        return handle(json.load(sys.stdin))
    except Exception:  # noqa: BLE001 — fail open, see the docstring
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
