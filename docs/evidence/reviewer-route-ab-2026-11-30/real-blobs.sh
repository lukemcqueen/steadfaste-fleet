#!/usr/bin/env bash
# Real-material follow-up for the close-gate reviewer routing A/B (2026-11-30).
# The two-material screen did NOT discriminate the clean control (no model
# returned a CLEAN verdict there; haiku-5.5 was set aside for returning no verdict
# word at all). Per the A/B discipline
# ("a two-material eval is a SCREEN - re-run on 5-10 real past reviews if the
# shortlist is close"), this re-runs the routed pick (openai/gpt-6-luna) and the
# baseline (deepseek/deepseek-v4-pro) on the ACTUAL blobs reviewed CLEAN/FINDINGS
# in the v019 close (cycle 15311): fleet-update.sh, test-tasks-schema.sh, and the
# battery evidence file. Same template, same marker, same operating point
# (effort none / 16000 / temp 0).
#
# RUN PROTOCOL (this script performs live network I/O with a live credential):
#   * Credential: OPENROUTER_API_KEY from the environment, else the
#     OPENROUTER_API_KEY= line of ~/.hermes/.env. The key is read into memory only
#     and is NEVER printed or written to any artifact.
#   * Requires: git (blob material), network egress to openrouter.ai, python3.
#   * Invoke as `bash real-blobs.sh` from the repo root on the host that owns the
#     key (operator-supervised; a measurement, not a service).
#   * `bash real-blobs.sh --check` performs a ZERO-net call preflight: it verifies
#     the key resolves, the template carries the marker, and every blob SHA
#     resolves — then exits. Use it before a paid run.
#   * Failure modes: a missing key or an unresolvable blob raise SystemExit
#     immediately; a transient network error is retried (backoff, up to
#     MAX_ATTEMPTS) and only then recorded as refused; a 4xx or malformed JSON is
#     permanent and recorded as refused without retry. A refused row is written
#     with its reason and the run continues to the next (model, blob) pair.
#   * Artifact: docs/evidence/reviewer-route-ab-2026-11-30/real-blobs.jsonl.
#
# MEASUREMENT ONLY — authorizes nothing.
exec python3 - "$@" <<'PY'
import json, os, pathlib, re, subprocess, sys, time, urllib.error, urllib.request

HERE = pathlib.Path("docs/evidence/reviewer-route-ab-2026-11-30")
TEMPLATE = (pathlib.Path.home() / "steadfaste-fleet"
            / "docs" / "templates" / "adversarial-reviewer-prompt.md")
MARKER = "=== REVIEWED MATERIAL ==="
TEMPLATE_TEXT = TEMPLATE.read_text()
assert MARKER in TEMPLATE_TEXT

MAX_ATTEMPTS = 3          # transient (network/429/5xx) errors: retry, then refuse
RETRY_BACKOFF_S = 5       # linear backoff between attempts


def key():
    if os.environ.get("OPENROUTER_API_KEY"):
        return os.environ["OPENROUTER_API_KEY"]
    for line in (pathlib.Path.home() / ".hermes" / ".env").read_text().splitlines():
        name, _, value = line.partition("=")
        if name.strip() == "OPENROUTER_API_KEY":
            return value.strip().strip('"').strip("'")
    raise SystemExit("no OPENROUTER_API_KEY (env or ~/.hermes/.env)")


def _transient_http_code(code):
    # 429 (rate limit) and 5xx (upstream) are retryable; other 4xx are permanent.
    return code == 429 or 500 <= code <= 599


def call(model, user_prompt, attempts=MAX_ATTEMPTS):
    """POST the review. Distinguishes RETRYABLE failures (network error, 429, 5xx)
    from PERMANENT ones (other 4xx, malformed JSON): retryable failures are retried
    up to `attempts`, then recorded as refused with the attempt count; permanent
    failures are recorded as refused immediately."""
    body = {"model": model, "max_tokens": 16000, "temperature": 0,
            "reasoning": {"effort": "none"},
            "messages": [{"role": "user", "content": user_prompt}]}
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer %s" % key(),
                 "Content-Type": "application/json"})
    t0 = time.time()
    last = None
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                raw = r.read().decode()
        except urllib.error.HTTPError as e:
            detail = e.read().decode()[:200]
            if not _transient_http_code(e.code):
                return {"status": "refused", "retryable": False, "http": e.code,
                        "attempts": attempt, "detail": detail}
            last = {"status": "refused", "retryable": True, "http": e.code,
                    "detail": detail}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = {"status": "refused", "retryable": True,
                    "detail": f"{type(e).__name__}: {e}"}
        else:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as e:
                # permanent: re-sending identical bytes cannot yield different JSON
                return {"status": "refused", "retryable": False, "attempts": attempt,
                        "detail": f"malformed JSON: {e}"}
            usage = payload.get("usage") or {}
            details = usage.get("completion_tokens_details") or {}
            out = payload.get("choices") or [{}]
            text = (out[0].get("message") or {}).get("content") or ""
            return {"status": "ok", "attempts": attempt,
                    "latency_s": round(time.time() - t0, 1),
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"),
                    "reasoning_tokens": details.get("reasoning_tokens"),
                    "content": text}
        if attempt < attempts:
            time.sleep(RETRY_BACKOFF_S * attempt)
    out = dict(last or {})
    out["attempts"] = attempts
    out["detail"] = f"{out.get('detail', '')} (retries exhausted)".strip()
    return out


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


def verdict_word(text, parsed):
    """Prefer the STRUCTURED verdict field the template asks for; fall back to an
    explicit `verdict:` assignment; last resort, the LAST keyword occurrence (the
    template emits its JSON block last). A bare substring scan is fragile — prose
    like 'the earlier findings were resolved' must not be read as FINDINGS."""
    if isinstance(parsed, dict):
        v = str(parsed.get("verdict", "")).strip().upper()
        if v in ("CLEAN", "FINDINGS"):
            return v
    m = re.findall(r'verdict["\s:=]+\s*"?(CLEAN|FINDINGS)"?', text, re.I)
    if m:
        return m[-1].upper()
    upper = text.upper()
    last_f, last_c = upper.rfind("FINDINGS"), upper.rfind("CLEAN")
    if last_f == -1 and last_c == -1:
        return "?REJECT" if "REJECT" in upper else "?"
    return "FINDINGS" if last_f > last_c else "CLEAN"


BLOBS = [
    ("fleet-update.sh",       "1c28439716b5d1a9f2e0f4ff347f8704e932864d", "CLEAN"),
    ("test-tasks-schema.sh",  "ebbdb637dbd38d841b23eba14cc8c5fac0414983", "CLEAN"),
    ("battery-evidence.txt",  "60bc4c8d2461b928d79a7ac8520dd18513262b73", "FINDINGS"),
]
MODELS = [
    ("deepseek/deepseek-v4-pro", "baseline (current pinned)"),
    ("openai/gpt-6-luna",        "routed pick"),
]

if "--check" in sys.argv[1:]:
    key()                                   # raises if no credential resolves
    for name, sha, _ in BLOBS:
        blob(sha)                           # raises if any SHA does not resolve
    print(f"--check OK: key resolves, marker present, {len(BLOBS)} blobs resolve "
          f"(no network call made; {len(MODELS) * len(BLOBS)} paid calls would run)")
    raise SystemExit(0)

lines = []
for model, tag in MODELS:
    for name, sha, expected in BLOBS:
        content = blob(sha)
        prompt = TEMPLATE_TEXT + "\n\n" + MARKER + "\n\n" + content
        r = call(model, prompt)
        out = {"model": model, "tag": tag, "blob": name, "expected": expected,
               "status": r.get("status"), "attempts": r.get("attempts"),
               "latency_s": r.get("latency_s"),
               "prompt_tokens": r.get("prompt_tokens"),
               "completion_tokens": r.get("completion_tokens"),
               "reasoning_tokens": r.get("reasoning_tokens")}
        if r.get("status") == "ok":
            p = extract_json(r["content"])
            nf = len(p.get("findings", [])) if p and isinstance(p.get("findings"), list) else -1
            out.update({"verdict": verdict_word(r["content"], p),
                        "n_findings": nf,
                        "tail": r["content"][-400:]})
        else:
            out.update({"verdict": "REFUSED", "retryable": r.get("retryable"),
                        "detail": r.get("detail")})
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
