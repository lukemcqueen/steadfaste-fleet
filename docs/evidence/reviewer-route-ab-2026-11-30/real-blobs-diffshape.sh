#!/usr/bin/env bash
# Real-material follow-up, CORRECTED shape (2026-11-30, cycle 15324).
# The first real-blobs run sent the FULL blob content — wrong shape: the close-gate
# per-blob reviewer judges a BOUNDED DIFF of the blob against the push base
# (loop-gov-mcp.py _blob_material/_bound_diff), and both models flagged the full
# files, so that run was invalid as a clean-control test.
#
# This run reproduces the EXACT production material: `git diff --no-ext-diff -U3
# <base>..HEAD -- <path>` (bounded, with the range framing the gate adds) for the
# three real blobs the v019 close (cycle 15311/15315) judged at base b3661cc7 (the
# merge-base then). Expected: fleet-update.sh CLEAN, test-tasks-schema.sh CLEAN,
# battery-evidence.txt FINDINGS — the recorded verdicts (blob_reviews rows in the
# loop-governance DB, ~/.steadfaste-fleet/data/loop-governance.db, keyed by blob
# SHA: fleet-update.sh 1c28439716b5d1a9f2e0f4ff347f8704e932864d CLEAN,
# test-tasks-schema.sh ebbdb637dbd38d841b23eba14cc8c5fac0414983 CLEAN,
# tasks-v019-battery-2026-11-30.txt 60bc4c8d2461b928d79a7ac8520dd18513262b73
# FINDINGS, all by deepseek/deepseek-v4-pro at cycle 15315). The routed pick
# (openai/gpt-6-luna) must not manufacture FINDINGS where the baseline said CLEAN.
#
# MEASUREMENT ONLY — authorizes nothing.
exec python3 - <<'PY'
import json, os, pathlib, subprocess, time, urllib.error, urllib.request

HERE = pathlib.Path("docs/evidence/reviewer-route-ab-2026-11-30")
TEMPLATE = (pathlib.Path.home() / "steadfaste-fleet"
            / "docs" / "templates" / "adversarial-reviewer-prompt.md")
MARKER = "=== REVIEWED MATERIAL ==="
TEMPLATE_TEXT = TEMPLATE.read_text()
assert MARKER in TEMPLATE_TEXT
BASE, HEAD = "b3661cc7", "1685ae2e"


def key():
    if os.environ.get("OPENROUTER_API_KEY"):
        return os.environ["OPENROUTER_API_KEY"]
    for line in (pathlib.Path.home() / ".hermes" / ".env").read_text().splitlines():
        name, _, value = line.partition("=")
        if name.strip() == "OPENROUTER_API_KEY":
            return value.strip().strip('"').strip("'")
    raise SystemExit("no OPENROUTER_API_KEY")


def call(model, user_prompt):
    body = {"model": model, "max_tokens": 16000, "temperature": 0,
            "reasoning": {"effort": "none"},
            "messages": [{"role": "user", "content": user_prompt}]}
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer %s" % key(),
                 "Content-Type": "application/json"})
    t0 = time.time()
    try:
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                payload = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return {"status": "refused", "http": e.code,
                    "detail": e.read().decode()[:200]}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return {"status": "refused", "detail": f"{type(e).__name__}: {e}"}
    except json.JSONDecodeError as e:
        return {"status": "refused", "detail": f"bad JSON: {e}"}
    usage = payload.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    out = payload.get("choices") or [{}]
    text = (out[0].get("message") or {}).get("content") or ""
    return {"status": "ok", "latency_s": round(time.time() - t0, 1),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "reasoning_tokens": details.get("reasoning_tokens"),
            "content": text}


def diff(path):
    return subprocess.run(["git", "diff", "--no-ext-diff", "-U3",
                           BASE + ".." + HEAD, "--", path],
                          capture_output=True, text=True).stdout


def bound(diff_text, budget=20000):
    if len(diff_text) <= budget:
        return diff_text
    head, tail = diff_text[:budget // 2], diff_text[-budget // 2:]
    return (head + "\n... (diff exceeds the review window; truncated) ...\n" + tail)


def blob_material(path):
    d = bound(diff(path))
    return ("=== BLOB REVIEW — ONE FILE OF A RANGE ===\n"
            f"repo: {pathlib.Path.home()}/steadfaste-fleet\n"
            f"range: {BASE}..{HEAD}\n"
            "scope: ONE file of this range; the other files are judged on their own blobs,\n"
            "so answer for THIS file only.\n\n" + d)


def extract_json(text):
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return None


def verdict_word(text):
    for w in ("FINDINGS", "CLEAN"):
        if w in text.upper():
            return w
    return "?" + ("REJECT" if "REJECT" in text.upper() else "")


BLOBS = [
    ("ops/scripts/fleet-update.sh",      "CLEAN"),
    ("tests/test-tasks-schema.sh",       "CLEAN"),
    ("docs/evidence/tasks-v019-battery-2026-11-30.txt", "FINDINGS"),
]
MODELS = [
    ("deepseek/deepseek-v4-pro", "baseline (current pinned)"),
    ("openai/gpt-6-luna",        "routed pick"),
]

lines = []
for model, tag in MODELS:
    for path, expected in BLOBS:
        prompt = TEMPLATE_TEXT + "\n\n" + MARKER + "\n\n" + blob_material(path)
        r = call(model, prompt)
        out = {"model": model, "tag": tag, "blob": path, "expected": expected,
               "status": r.get("status"), "latency_s": r.get("latency_s"),
               "prompt_tokens": r.get("prompt_tokens"),
               "completion_tokens": r.get("completion_tokens"),
               "reasoning_tokens": r.get("reasoning_tokens")}
        if r.get("status") == "ok":
            p = extract_json(r["content"])
            nf = len(p.get("findings", [])) if p and isinstance(p.get("findings"), list) else -1
            out.update({"verdict": verdict_word(r["content"]),
                        "n_findings": nf,
                        "tail": r["content"][-350:]})
        else:
            out.update({"verdict": "REFUSED", "detail": r.get("detail")})
        lines.append(out)
        print(json.dumps(out, sort_keys=True))

(HERE / "real-blobs-diffshape.jsonl").write_text(
    "\n".join(json.dumps(x, sort_keys=True) for x in lines) + "\n")
print()
print("Expected verdicts: fleet-update.sh CLEAN, test-tasks-schema.sh CLEAN,")
print("battery-evidence.txt FINDINGS (the recorded verdicts of cycle 15311).")
print("A false-reject = gpt-6-luna says FINDINGS where the baseline said CLEAN.")
print("Saved: " + str(HERE / "real-blobs-diffshape.jsonl"))
PY
