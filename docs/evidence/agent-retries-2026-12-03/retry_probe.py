#!/usr/bin/env python3
"""Refusal -> next-call retry probe over ~/.hermes/state.db (last 60 days).

Counts each governance refusal signature and whether the agent's NEXT tool call
was identical (same tool + same command/path) or the same tool reshaped.
Prints counts only — never message bodies. Re-run: python3 retry_probe.py
"""
import sqlite3, json, re, time, os, collections
db = sqlite3.connect(os.path.expanduser('~/.hermes/state.db'))
since = time.time() - 60*86400
# refusal signature -> first line, normalized
SIGS = [
 ("lock-required", r"GOVERNANCE LOCK REQUIRED"),
 ("no-repo", r"No governed repo could be resolved"),
 ("skills-gate", r"session skills not fully loaded"),
 ("adv-fail", r"Self-adversarial review FAILED"),
 ("nothing-measured", r"nothing measured"),
 ("not-scored", r"Cannot release lock"),
 ("bare-commit", r"BARE COMMIT REFUSED"),
 ("close-prev", r"Close out (your )?previous task"),
 ("consent", r"did NOT consent"),
 ("scannable", r"must be scannable"),
 ("blocked-generic", r"\bBLOCKED\b"),
 ("refused-generic", r"\bREFUSED\b|\brefused\b"),
 ("error-generic", r"^\s*\{?\"?(error|Error)"),
]
def sig(t):
    for name, pat in SIGS:
        if re.search(pat, t or ""):
            return name
    return None
def norm_call(tc):
    try:
        calls = json.loads(tc or "[]")
    except Exception:
        return None
    if not calls: return None
    c = calls[0]; f = c.get("function", c)
    name = f.get("name"); args = f.get("arguments")
    try: args = json.loads(args) if isinstance(args, str) else args
    except Exception: pass
    key = ""
    if isinstance(args, dict):
        key = args.get("command") or args.get("path") or args.get("name") or ""
    key = re.sub(r"\s+", " ", str(key))[:80]
    return (name, key)
rows = db.execute("select session_id, role, content, tool_calls, tool_name from messages where timestamp>? order by session_id, id", (since,)).fetchall()
stats = collections.Counter(); retry_same = collections.Counter(); retry_tool = collections.Counter()
chains = collections.Counter()
prev_call = {}; pending = {}
streak = collections.defaultdict(int)
for sid, role, content, tcs, tname in rows:
    if role == "assistant" and tcs:
        call = norm_call(tcs)
        if sid in pending and call:
            s, last = pending.pop(sid)
            if last and call == last: retry_same[s] += 1
            elif last and call[0] == last[0]: retry_tool[s] += 1
        prev_call[sid] = call
    elif role == "tool":
        s = sig(content)
        if s:
            stats[s] += 1
            pending[sid] = (s, prev_call.get(sid))
            streak[sid] += 1
            chains[(sid)] = max(chains[sid], streak[sid])
        else:
            streak[sid] = 0
print(f"{'signature':18} {'count':>6} {'identical-retry':>16} {'same-tool-retry':>16}")
for s, n in stats.most_common():
    print(f"{s:18} {n:6} {retry_same[s]:16} {retry_tool[s]:16}")
long = sum(1 for v in chains.values() if v >= 3)
print("sessions with >=3 refusals in a row:", long, "of", len(set(r[0] for r in rows)))

