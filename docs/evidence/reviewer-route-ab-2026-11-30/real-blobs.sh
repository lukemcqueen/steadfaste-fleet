#!/usr/bin/env bash
# Real-material follow-up for the close-gate reviewer routing A/B (2026-11-30).
# The two-material screen showed all candidates at baseline recall (3/3) and the
# haiku-5.5 head REFUSING the clean control (disqualified). Per the A/B discipline
# ("a two-material eval is a SCREEN - re-run on 5-10 real past reviews if the
# shortlist is close"), this re-runs the routed pick (openai/gpt-6-luna) and the
# baseline (deepseek/deepseek-v4-pro) on the ACTUAL blobs reviewed CLEAN/FINDINGS
# in the v019 close (cycle 15311): fleet-update.sh, test-tasks-schema.sh, and the
# battery evidence file. Same template, same marker, same operating point
# (effort none / 16000 / temp 0).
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


def blob(sha):
    proc = subprocess.run(["git", "cat-file", "-p", sha],
                          capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout:
        raise SystemExit(
            f"blob {sha} does not resolve via `git cat-file -p` — the SHA in BLOBS "
            f"is stale or mistyped; verify with `git rev-parse {sha}` before measuring")
    return proc.stdout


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
    ("fleet-update.sh",       "1c28439716b5d1a9f2e0f4ff347f8704e932864d", "CLEAN"),
    ("test-tasks-schema.sh",  "ebbdb637dbd38d841b23eba14cc8c5fac0414983", "CLEAN"),
    ("battery-evidence.txt",  "60bc4c8d2461b928d79a7ac8520dd18513262b73", "FINDINGS"),
]
MODELS = [
    ("deepseek/deepseek-v4-pro", "baseline (current pinned)"),
    ("openai/gpt-6-luna",        "routed pick"),
]

lines = []
for model, tag in MODELS:
    for name, sha, expected in BLOBS:
        content = blob(sha)
        prompt = TEMPLATE_TEXT + "\n\n" + MARKER + "\n\n" + content
        r = call(model, prompt)
        out = {"model": model, "tag": tag, "blob": name, "expected": expected,
               "status": r.get("status"), "latency_s": r.get("latency_s"),
               "prompt_tokens": r.get("prompt_tokens"),
               "completion_tokens": r.get("completion_tokens"),
               "reasoning_tokens": r.get("reasoning_tokens")}
        if r.get("status") == "ok":
            p = extract_json(r["content"])
            nf = len(p.get("findings", [])) if p and isinstance(p.get("findings"), list) else -1
            out.update({"verdict": verdict_word(r["content"]),
                        "n_findings": nf,
                        "tail": r["content"][-400:]})
        else:
            out.update({"verdict": "REFUSED", "detail": r.get("detail")})
        lines.append(out)
        print(json.dumps(out, sort_keys=True))

(HERE / "real-blobs.jsonl").write_text(
    "\n".join(json.dumps(x, sort_keys=True) for x in lines) + "\n")
print()
print("Expected verdicts: fleet-update.sh CLEAN, test-tasks-schema.sh CLEAN,")
print("battery-evidence.txt FINDINGS. A false-reject = gpt-6-luna says FINDINGS")
print("where the baseline said CLEAN.")
print("Saved: " + str(HERE / "real-blobs.jsonl"))
PY
