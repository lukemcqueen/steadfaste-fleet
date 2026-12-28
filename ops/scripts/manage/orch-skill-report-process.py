#!/usr/bin/env python3
"""orch-skill-report-process.py — Orchestrator-side: compile agent skill reports
from the PGMQ bus into a digest for Moses to review.

Reads messages from the inbox_orchestrator PGMQ queue, filters for skill-report
messages (topic: reports, subject: SKILL_REPORT), adds the parts already staged
by agent-message-handler.py, and produces a digest per agent.

Replaced the retired v1 HTTP /api/inbox with direct PGMQ queue reads.

Usage:
    python3 orch-skill-report-process.py              # show pending reports
    python3 orch-skill-report-process.py --all        # show ALL reports (not just new)
    python3 orch-skill-report-process.py --mark-read  # record as processed, archive bus copies
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

# ── Config from environment ─────────────────────────────────
FLEET_BUS_URL = os.environ.get("FLEET_BUS_URL", "http://127.0.0.1:8903")
FLEET_BUS_TOKEN = os.environ.get("FLEET_BUS_TOKEN", "")

# Try reading from .env if env vars not set
if not FLEET_BUS_TOKEN:
    for conf in [Path.home() / "steadfaste-fleet" / ".env",
                 Path.home() / "steadfaste-fleet" / ".env",
                 Path.home() / ".hermes" / ".env"]:
        if conf.exists():
            try:
                for line in conf.read_text().splitlines():
                    line = line.strip()
                    if line.startswith("FLEET_BUS_TOKEN="):
                        val = line.split("=", 1)[1].strip().strip("'\"")
                        if val:
                            FLEET_BUS_TOKEN = val
                    elif line.startswith("FLEET_BUS_URL=") and not FLEET_BUS_URL:
                        val = line.split("=", 1)[1].strip().strip("'\"")
                        if val:
                            FLEET_BUS_URL = val
            except (IOError, OSError, UnicodeDecodeError, ValueError) as e:
                print(f"[config] Warning: skipping {conf}: {e}", file=sys.stderr)  # unreadable/malformed — try next location
        if FLEET_BUS_TOKEN:
            break

BUS_URL = FLEET_BUS_URL.rstrip("/")
STATE_DIR = Path(os.environ.get("FLEET_DEPLOY_HOME", Path.home() / ".steadfaste-fleet")) / "state"
# Names of processed staged files. A list, not a high-water mark: names start with
# the agent, so "greater than the last one" hid every agent sorting before it.
PROCESSED_LIST = STATE_DIR / "skill-reports-processed.json"
# A report still missing parts after this long is treated as abandoned.
INCOMPLETE_GRACE_SECONDS = 48 * 3600
QUEUE = "inbox_orchestrator"


def bus_request(endpoint: str, data: dict | None = None, method: str | None = None) -> dict:
    """Make an authenticated request to the PGMQ bus API."""
    url = f"{BUS_URL}{endpoint}"
    headers = {
        "Authorization": f"Bearer {FLEET_BUS_TOKEN}",
        "Content-Type": "application/json",
    }
    body = json.dumps(data).encode() if data else None
    http_method = method or ("POST" if data else "GET")

    try:
        req = Request(url, data=body, headers=headers, method=http_method)
        with urlopen(req, timeout=15) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else {}
    except HTTPError as e:
        err_body = e.read().decode() if e.fp else ""
        print(f"WARN: HTTP {e.code} on {endpoint}: {err_body[:200]}", file=sys.stderr)
        return {}
    except (URLError, OSError, json.JSONDecodeError) as e:
        print(f"WARN: Request failed on {endpoint}: {e}", file=sys.stderr)
        return {}


def read_queue_messages(queue: str, vt: int = 30, limit: int = 10) -> list[dict]:
    """Read messages from a PGMQ queue. Returns list of message dicts."""
    payload = {"queue": queue, "vt": vt, "limit": limit}
    resp = bus_request("/api/pgmq/read", payload)
    if not resp:
        return []
    # PGMQ read returns a single message dict (not a list)
    if isinstance(resp, dict) and resp.get("msg_id"):
        return [resp]
    return []


def unwrap_text(body) -> str:
    """Report text of a body: plain text, a {"topic","text"} dict, or that dict as JSON."""
    if isinstance(body, str):
        try:
            decoded = json.loads(body)
        except ValueError:
            return body
        if not isinstance(decoded, dict):
            return body
        body = decoded
    if isinstance(body, dict):
        text = body.get("text")
        return text if isinstance(text, str) else json.dumps(body, ensure_ascii=False)
    return ""


def read_staged_reports() -> list[dict]:
    """Read the report parts staged by agent-message-handler.py.

    Since 2026-08-14 the handler stages every part to state/skill-reports/ and
    archives the bus message, so these files are the authoritative input. Names
    are "<agent>-<ts>[-partXofY]-<msg_id>.md"; files staged before 2026-12-28
    have no msg_id and may hold the body as undecoded JSON.
    """
    state_dir = STATE_DIR / "skill-reports"
    reports = []
    if not state_dir.is_dir():
        return reports
    for f in sorted(state_dir.glob("*.md")):
        try:
            with open(f, encoding="utf-8", newline="") as fh:
                text = fh.read()
            received = f.stat().st_mtime
        except (OSError, UnicodeDecodeError) as e:
            print(f"WARN: skipping staged report {f.name}: {e}", file=sys.stderr)
            continue
        agent = f.name.split("-", 1)[0]
        title = re.match(r"# Skill Report — (.+)\n", text)  # the handler's title line
        if title:
            agent = title.group(1).strip()  # whole name: "lab-a" is not "lab"
            text = text[title.end():]
        reports.append({
            "from": agent,
            "subject": "SKILL_REPORT",
            "body": unwrap_text(text.strip("\n")),
            "timestamp": f.stem,
            "msg_id": f"staged:{f.name}",
            "received": received,
        })
    return reports


def archive_message(queue: str, msg_id: str) -> bool:
    """Move a processed message from the queue to the archive table.
    Uses POST /api/pgmq/archive (preserves message in bus.archives).
    NEVER use DELETE /api/pgmq/delete — that hard-purges with no archive."""
    if not msg_id:
        return False
    resp = bus_request("/api/pgmq/archive", {"queue": queue, "msg_id": msg_id, "archived_by": "orch-skill-report-process"}, method="POST")
    return "detail" not in resp


def extract_skill_report(msg: dict) -> dict | None:
    """Extract skill report data from a bus message.
    Returns dict with from, subject, body, timestamp or None if not a skill report.
    """
    inner = msg.get("body", {})
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except json.JSONDecodeError:
            return None
    if not isinstance(inner, dict):
        return None

    subject = inner.get("subject", "") or ""
    topic = inner.get("topic", "") or ""

    # Only process skill report messages
    if (subject != "SKILL_REPORT" and "skill report" not in subject.lower()
            and topic.lower() != "reports"):
        return None

    # Sender whitelist (2026-08-10): only registered fleet agents report.
    # Unregistered hosts (e.g. LAM2.local, an orphaned machine still running
    # the retired collect-skills cron) flooded inbox_orchestrator with 76
    # duplicate reports — nothing consumed them. Reject non-fleet senders.
    # Legacy hostname aliases: pre-2026-08-14 collectors reported under the OS
    # hostname (kustos's host is cisnet02). Senders now use AGENT_NAME; the
    # alias map only tolerates in-flight reports from not-yet-updated agents.
    KNOWN_AGENTS = {"moses", "esther", "joseph", "gisu", "kustos", "titus"}
    HOSTNAME_ALIASES = {"cisnet02": "kustos"}
    raw_sender = str(inner.get("from", "?")).split(".")[0].lower()
    sender = HOSTNAME_ALIASES.get(raw_sender, raw_sender)
    if sender not in KNOWN_AGENTS:
        return None

    return {
        "from": sender,
        "subject": subject,
        "body": unwrap_text(inner.get("body", "")),
        "timestamp": msg.get("enqueued_at", ""),
        "msg_id": msg.get("msg_id", ""),
        "received": time.time(),
    }


def parse_skills_from_body(body: str) -> list[dict]:
    """Parse skill entries from the report body text.

    A skill's own text may contain "== Skill:" or the end marker, so it is
    skipped by the block's "Content lines: N". Reports without that line (old
    senders) are skipped up to the end marker.
    """
    skills = []
    lines = body.split("\n")
    count = None
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        # Format: == Skill: name (category) ==
        match = re.match(r"==\s+Skill:\s+(.+?)(?:\s+\(([^()]*)\))?\s+==\s*$", line)
        if match:
            skills.append({
                "name": match.group(1).strip(),
                "category": match.group(2).strip() if match.group(2) else "",
            })
            count = None
        elif re.fullmatch(r"Content lines: \d+", line):
            count = int(line.rsplit(" ", 1)[1])
        elif line == "--- Full content ---":
            if count is not None:
                i += count
            else:
                while i < len(lines) and lines[i] != "--- End skill ---":
                    i += 1
            count = None
    return skills


def _header(body: str, pattern: str):
    """Match a header line — never one inside a skill's text."""
    return re.search(pattern, body.split("== Skill:", 1)[0], re.M)


def _part_of(p: dict) -> tuple[int, int] | None:
    """(X, Y) from the "Part: X/Y" header, else from an old "(part X/Y)" subject,
    which the handler keeps in the staged file's name. Out of range → None."""
    part = (_header(p["body"], r"^Part: (\d{1,4})/(\d{1,4})$")
            or re.search(r"\(part (\d{1,4})/(\d{1,4})\)", p["subject"])
            or re.search(r"-part(\d{1,4})of(\d{1,4})\b", p["timestamp"]))
    if part and 1 <= int(part.group(1)) <= int(part.group(2)):
        return int(part.group(1)), int(part.group(2))
    return None


def group_reports(parts: list[dict]) -> list[dict]:
    """Join the parts of each report: same agent and same "Generated:" time."""
    groups: dict[tuple, dict] = {}
    for p in parts:
        body = p["body"]
        generated = _header(body, r"^Generated:\s*(\S+)")
        when = generated.group(1) if generated else ""
        # Without that line nothing says which parts belong together: it stands alone.
        g = groups.setdefault((p["from"], when or p["msg_id"]), {
            "from": p["from"], "generated": when, "timestamp": when or p["timestamp"],
            "custom": extract_custom_count(body), "total": extract_total_count(body),
            "skills": [], "ids": [], "have": set(), "parts": 0, "received": 0.0})
        g["ids"].append(p["msg_id"])
        g["received"] = max(g["received"], p["received"])
        part = _part_of(p)
        if part:
            g["have"].add(part[0])
            g["parts"] = max(g["parts"], part[1])
        for skill in parse_skills_from_body(body):
            if skill not in g["skills"]:  # a split skill has one block per piece
                g["skills"].append(skill)
    for g in groups.values():
        g["missing"] = [n for n in range(1, g["parts"] + 1) if n not in g["have"]]
    return list(groups.values())


def select_reports(groups: list[dict]) -> tuple[list[dict], list[dict]]:
    """Return (shown, superseded).

    A report is superseded by one of the same agent that was both generated and
    received later, unless only the later one is incomplete. Both times, because
    "Generated:" is the sender's clock: one report dated a year ahead must not
    hide every report after it. A report without that line is always shown.
    """
    def replaces(new, old):
        return (new["from"] == old["from"] and old["generated"]
                and new["generated"] > old["generated"]
                and new["received"] >= old["received"]
                and (old["missing"] or not new["missing"]))

    shown, superseded = [], []
    for g in sorted(groups, key=lambda g: g["received"], reverse=True):
        (superseded if any(replaces(n, g) for n in groups) else shown).append(g)
    return sorted(shown, key=lambda g: g["from"]), superseded


def extract_custom_count(body: str) -> int:
    """Extract the custom_skills count from the report body."""
    match = re.search(r"Custom skills[^:]*:\s*(\d+)", body)
    return int(match.group(1)) if match else 0


def extract_total_count(body: str) -> int:
    """Extract the total_skills count."""
    match = re.search(r"Total skills[^:]*:\s*(\d+)", body)
    return int(match.group(1)) if match else 0


def format_digest(reports: list[dict]) -> str:
    """Format grouped skill reports into a Telegram-friendly digest."""
    if not reports:
        return ""

    lines = []
    lines.append("## 🧠 Skill Reports Received\n")
    lines.append(f"*{len({r['from'] for r in reports})} agent(s) reported custom skills*\n")

    for report in reports:
        skills = report["skills"]
        lines.append(f"### {report['from']}")
        lines.append(f"`{report['timestamp']}` | {report['total']} total, **{report['custom']} custom**\n")
        if report["missing"]:
            missing = ", ".join(str(n) for n in report["missing"])
            lines.append(f"⚠️ incomplete: missing part(s) {missing} of {report['parts']}\n")

        if skills:
            lines.append("| Skill | Category |")
            lines.append("|-------|----------|")
            for s in skills:
                cat = s["category"] if s["category"] else "—"
                lines.append(f"| `{s['name']}` | {cat} |")
        else:
            lines.append("*(structured skill list not available — see inbox for full report)*")

        lines.append("")

    lines.append("---")
    lines.append("*To evaluate: `skill_view(name=\"<skill>\")` then decide on upstreaming via `public-contribution` skill*\n")

    return "\n".join(lines)


def main():
    show_all = "--all" in sys.argv
    mark_read_flag = "--mark-read" in sys.argv
    max_iterations = int(os.environ.get("MAX_READ_ITERATIONS", "20"))

    # Read messages from inbox_orchestrator queue (PGMQ) — plus staged reports
    # (handler stages Skill Reports to state/skill-reports since 2026-08-14;
    # staged files are authoritative, queue is drained by the handler).
    all_reports = []
    seen_msg_ids = set()

    for iteration in range(max_iterations):
        messages = read_queue_messages(QUEUE, vt=60, limit=10)
        if not messages:
            break  # No more messages

        for msg in messages:
            msg_id = msg.get("msg_id", "")
            if not msg_id or msg_id in seen_msg_ids:
                continue
            seen_msg_ids.add(msg_id)

            report = extract_skill_report(msg)
            if report:
                all_reports.append(report)

    # Staged reports (handler-staged Skill Report parts)
    for report in read_staged_reports():
        mid = report.get("msg_id", "")
        if mid and mid not in seen_msg_ids:
            seen_msg_ids.add(mid)
            all_reports.append(report)

    if not all_reports:
        return  # Silent — no skill reports found

    # Group first, filter after: a part that is already recorded still counts
    # towards the report that its late siblings complete.
    processed = load_processed()
    shown, superseded = select_reports(group_reports(all_reports))
    if not show_all:
        shown = [g for g in shown if any(i not in processed for i in g["ids"])]
    if shown:
        print(format_digest(shown), flush=True)  # out before it is recorded as shown

    if mark_read_flag:
        # An incomplete report stays unrecorded while its parts may still arrive.
        cutoff = time.time() - INCOMPLETE_GRACE_SECONDS
        done = {i for g in shown if not g["missing"] or g["received"] < cutoff for i in g["ids"]}
        done.update(i for g in superseded for i in g["ids"])
        bus_ids = sorted(i for i in done if not i.startswith("staged:"))
        archived = sum(1 for i in bus_ids if archive_message(QUEUE, i))
        # Keep only names that still exist, so the list cannot grow for ever.
        staged = {r["msg_id"] for r in all_reports if r["msg_id"].startswith("staged:")}
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = PROCESSED_LIST.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted((processed | done) & staged), indent=1))
        tmp.replace(PROCESSED_LIST)
        if shown:
            print(f"\n*Recorded {len(done)} report part(s); archived {archived}/{len(bus_ids)} on the bus*")


def load_processed() -> set[str]:
    """Names already processed. Unreadable → none: a report shown twice beats one lost."""
    try:
        names = json.loads(PROCESSED_LIST.read_text())
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as e:
        print(f"WARN: {PROCESSED_LIST.name} unreadable, showing all reports: {e}", file=sys.stderr)
        return set()
    return {n for n in names if isinstance(n, str)} if isinstance(names, list) else set()


if __name__ == "__main__":
    main()
