#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
#  agent-collect-skills.sh — Agent-side skill manifest reporter
#
#  Scans BOTH ~/.hermes/skills/ (Hermes native) AND
#  ~/.steadfaste-fleet/skills/ (cortex deploy) for SKILL.md files
#  that are NOT from the upstream steadfaste-fleet repo and
#  reports them as custom skills to Moses via inbox.
#
#  The entire scan + JSON build is done in Python to correctly
#  handle special characters, multi-line content, and JSON encoding.
#
#  no_agent-safe: silent exit (0) when nothing new to report.
#  Exits 1 when any part of the report was not accepted by the bus.
#
#  Requires (from ~/steadfaste-fleet/.env):
#    FLEET_BUS_URL      — Moses Agent Bus URL
#    FLEET_BUS_TOKEN    — Bearer token for bus auth
#
#  Deployed to agents via fleet-update.sh.
# ─────────────────────────────────────────────────────────────
set -euo pipefail

REPO_DIR="${FLEET_REPO:-$HOME/steadfaste-fleet}"
HERMES_SKILLS_DIR="$HOME/.hermes/skills"
FLEET_SKILLS_DIR="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/skills"
REPO_SKILLS_DIR="$REPO_DIR/skills"
# Also check bundled Hermes Agent skills (not truly "custom")
HERMES_BUNDLED_SKILLS_DIR="$HOME/.hermes/hermes-agent/skills"
STATE_DIR="${FLEET_DEPLOY_HOME:-$HOME/.steadfaste-fleet}/state"
MANIFEST_FILE="$STATE_DIR/skills-manifest.json"

# ── Source config ───────────────────────────────────────────
# Read as text, never sourced: the shell prints pieces of a value it cannot
# parse ("SECRET: command not found"), and the caller logs stderr.
# Not supported, unlike in a shell: "${VAR}" and quotes in the middle of a value.
env_value() (  # NAME FILE → the last NAME= line, without quotes, \r or # comment
  export LC_ALL=C  # an invalid UTF-8 byte must not stop tr and sed
  { grep -E "^[[:space:]]*(export[[:space:]]+)?$1=" "$2" 2>/dev/null || true; } | tail -1 | tr -d '\r' |
    sed -E -e 's/^[^=]*=//' \
      -e '/^"([^"\\]|\\.)*"/{s/^"(([^"\\]|\\.)*)".*$/\1/;s/\\([$`"\\])/\1/g;b' -e '}' \
      -e "/^'[^']*'/{s/^'([^']*)'.*\$/\1/;b" -e '}' \
      -e 's/[[:space:]]+#.*$//' -e 's/[[:space:]]+$//'
)
for var in AGENT_NAME FLEET_BUS_URL FLEET_BUS_FALLBACK_URL FLEET_INBOX_URL \
           FLEET_BUS_TOKEN FLEET_BASIC_AUTH FLEET_BUS_AUTH; do
  value=$(env_value "$var" "${HOME}/steadfaste-fleet/.env")
  if [[ -n "$value" ]]; then export "$var=$value"; fi
done
export PYTHONUTF8=1  # skills are UTF-8 whatever the locale says

# ── Agent identity — fail loud, NEVER hostname ─────────────
# A machine name is not an agent name; reporting under the OS hostname
# silently breaks the receiver's agent whitelist (Luke directive 2026-08-14).
AGENT_NAME="${AGENT_NAME:-}"
if [[ -z "$AGENT_NAME" && -f "${HOME}/.steadfaste-fleet/agent.env" ]]; then
  AGENT_NAME=$(env_value AGENT_NAME "${HOME}/.steadfaste-fleet/agent.env")
fi
if [[ -z "$AGENT_NAME" || "$AGENT_NAME" == "unknown" ]]; then
  echo "❌ AGENT_NAME not configured — set AGENT_NAME= in ~/.steadfaste-fleet/agent.env / ~/steadfaste-fleet/.env or export AGENT_NAME" >&2
  exit 1
fi
export AGENT_NAME

# ── Build manifest via Python ──────────────────────────────
# (Python handles JSON encoding, multi-line content, and
#  special characters correctly. Bash cannot safely build JSON.)
mkdir -p "$STATE_DIR"

# Export vars for Python subprocess
export STATE_DIR HERMES_SKILLS_DIR FLEET_SKILLS_DIR REPO_SKILLS_DIR HERMES_BUNDLED_SKILLS_DIR

python3 << 'PYEOF'
import hashlib, json, os, re, time
from pathlib import Path


def read_exact(path):
    """The text as it is: newline="" keeps CR and CRLF."""
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        return fh.read()


def one_line(name):
    """A folder name for a header line: no control or undecodable characters."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", name.encode("utf-8", "replace").decode())


MARKER = "Full content (truncated)"


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_stub(text, full):
    """Is text what the 1000-char truncation left of full?

    Without the marker only a text of the length that cut leaves can be. Any
    other was shortened by its author and is reported as it is now: what they
    deleted must not come back. The cut can fall inside a character, and older
    caches hold LF for CRLF.
    """
    if len(text) >= len(full):
        return False
    if MARKER in text:
        return len(text) <= 1500
    if not (990 <= len(text) <= 1000 or 990 <= len(text.encode("utf-8")) <= 1003):
        return False
    start = text.replace("\r\n", "\n").rstrip("\ufffd \r\n")
    return full.replace("\r\n", "\n").startswith(start)


state_dir = Path(os.environ["STATE_DIR"])
hermes_skills = Path(os.environ["HERMES_SKILLS_DIR"])
cortex_skills = Path(os.environ["FLEET_SKILLS_DIR"])
repo_skills = Path(os.environ["REPO_SKILLS_DIR"])
bundled_skills = Path(os.environ.get("HERMES_BUNDLED_SKILLS_DIR", ""))
manifest_file = state_dir / "skills-manifest.json"
contents_dir = state_dir / "skill-contents"
contents_dir.mkdir(parents=True, exist_ok=True)

# Load skill ignore list (one skill name per line, # comments supported)
ignore_file = state_dir / "skill-ignore.txt"
ignored_skills = set()
if ignore_file.exists():
    for line in ignore_file.read_text().splitlines():
        line = line.split("#")[0].strip()
        if line:
            ignored_skills.add(line.lower())
agent_name = os.environ.get("AGENT_NAME", "").strip()
timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

# ── Stub-recovery cache (2026-08-02) ─────────────────────
# If the deployed SKILL.md was overwritten by a truncated stub (the Jul-17
# imports landed ~1KB stubs via the old 1000-char bus truncation, then
# fleet-update synced them over the full copies), the previous run's
# skill-contents cache is the ONLY surviving full source. Load it up front
# so a stub read from disk never overwrites full content in the report.
existing_full_cache = {}  # (category, name) -> full content from previous run
_old_manifest_file = state_dir / "skills-manifest.json"
if _old_manifest_file.exists():
    try:
        _old_manifest = json.loads(_old_manifest_file.read_text())
        for _i, _s in enumerate(_old_manifest.get("skills", [])):
            _cf = contents_dir / f"idx_{_i}.txt"
            if _cf.exists():
                _c = read_exact(_cf)
                if _s.get("sha256", sha(_c)) != sha(_c):
                    continue  # an interrupted run left another skill's text here
                if len(_c) > 1000:
                    existing_full_cache[_s.get("category", ""), _s.get("name", "")] = _c
    except (OSError, json.JSONDecodeError, ValueError):
        pass  # corrupt old cache — proceed with fresh scan

skills_list = []
texts = []
seen_paths = set()

def scan_dir(search_dir):
    """Scan a directory for SKILL.md files not in the upstream repo."""
    if not search_dir.is_dir():
        return
    for skill_file in sorted(search_dir.rglob("SKILL.md")):
        if not skill_file.is_file():
            continue
        rel_path = str(skill_file.relative_to(search_dir))
        if rel_path in seen_paths:
            continue
        seen_paths.add(rel_path)

        # Skip if this skill exists in the Hermes Agent bundle
        if bundled_skills.is_dir():
            bundled_path = bundled_skills / rel_path
            if bundled_path.exists():
                continue

        text = read_exact(skill_file)
        name = one_line(skill_file.parent.name)
        # A SKILL.md at the top of search_dir has no category. Brackets: the
        # report header is "name (category)", so the category can hold no "(".
        folder = skill_file.parent
        category = "" if folder == search_dir else one_line(str(folder.parent.relative_to(search_dir)))
        category = category.replace("(", "[").replace(")", "]")

        # Stub guard: if the deployed copy is a truncated stub but we have a
        # full copy in the previous run's cache, send the FULL content — never
        # let a stub overwrite the surviving full version.
        cached_full = existing_full_cache.get((category, name), "")
        if is_stub(text, cached_full):
            text = cached_full

        # Skip if this skill exists in the upstream repo, unless the repo holds
        # only a cut-off copy: then this text is what repairs it (fleet-doctor
        # "Skill stubs"), so it stays in the report and the cache.
        repo_path = repo_skills / rel_path
        if repo_path.exists() and not is_stub(read_exact(repo_path), text):
            continue

        # Skip if in the ignore list (personal/private skills)
        if name.lower() in ignored_skills:
            continue

        lines_count = text.count("\n") + 1

        # Extract description from YAML frontmatter
        summary = "(no description)"
        if text.startswith("---"):
            end = text.find("---", 3)
            if end > 0:
                front = text[3:end]
                for line in front.split("\n"):
                    line = line.strip()
                    if line.startswith("description:"):
                        desc = line[len("description:"):].strip().strip("'\"")
                        if desc and desc not in ("|", ">"):
                            summary = desc
                        break

        # File age in days
        try:
            stat = skill_file.stat()
            birth = getattr(stat, 'st_birthtime', stat.st_ctime)
        except Exception:
            birth = skill_file.stat().st_ctime
        age_days = max(0, int((time.time() - birth) / 86400))

        skills_list.append({
            "name": name,
            "category": category,
            "lines": lines_count,
            "age_days": age_days,
            "summary": summary,
            "sha256": sha(text),
        })
        texts.append(text)

scan_dir(hermes_skills)
scan_dir(cortex_skills)

manifest = {
    "sender": agent_name,
    "type": "skill-report",
    "generated": timestamp,
    "total_skills": len(seen_paths),
    "custom_skills": len(skills_list),
    "skills": skills_list,
}

# Written only now: a scan that fails half way must not cost the cache a full copy.
for idx, text in enumerate(texts):
    with open(contents_dir / f"idx_{idx}.txt", "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
manifest_file.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
total = len(skills_list)
if total > 0:
    print(f"FOUND {total} custom skills", flush=True)
PYEOF

# ── Read results from Python output ─────────────────────────
# Python prints "FOUND N custom skills" when there are custom skills
# If Python exited silently (no output), there are 0 custom skills
PY_OUTPUT=$(tail -1 /dev/null 2>/dev/null || true)
# Actually Python's print goes to stdout which bash captures. Let's use a temp file.
TOTAL_FILE="$STATE_DIR/.custom_skill_count"
python3 -c "import json; print(json.load(open('$MANIFEST_FILE')).get('custom_skills', 0))" > "$TOTAL_FILE"
TOTAL=$(cat "$TOTAL_FILE" 2>/dev/null || echo 0)

# ── Silent exit when nothing to report (watchdog pattern) ──
if [[ "$TOTAL" -eq 0 ]]; then
  exit 0
fi

# ── Send to Moses inbox via PGMQ Agent Bus ────────────────────
BUS_URL="${FLEET_BUS_URL:-${FLEET_BUS_FALLBACK_URL:-${FLEET_INBOX_URL:-}}}"
if [[ -n "$BUS_URL" ]]; then
  # Export vars for Python subprocess
  export STATE_DIR FLEET_BUS_TOKEN FLEET_BASIC_AUTH FLEET_BUS_AUTH

  python3 << 'PYEOF'
import base64, hashlib, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

state_dir = Path(os.environ["STATE_DIR"])
manifest_file = state_dir / "skills-manifest.json"
contents_dir = state_dir / "skill-contents"


def env(*names):
    """First of these that is set. strip: a CRLF .env leaves a \r on every value."""
    return next((v for v in (os.environ.get(n, "").strip() for n in names) if v), "")


bus_url = env("FLEET_BUS_URL", "FLEET_BUS_FALLBACK_URL", "FLEET_INBOX_URL").rstrip("/")

# Auth: localhost → Bearer, remote → Basic
try:
    host = urllib.parse.urlsplit(bus_url).hostname
except ValueError:
    host = ""  # not a URL: sending reports it
if host in ("127.0.0.1", "localhost", "::1"):
    token = env("FLEET_BUS_TOKEN")
    auth_header = f"Bearer {token}" if token else ""
else:
    auth_creds = env("FLEET_BASIC_AUTH", "FLEET_BUS_AUTH")
    if auth_creds and ":" in auth_creds:
        encoded = base64.b64encode(auth_creds.encode()).decode()
        auth_header = f"Basic {encoded}"
    else:
        auth_header = ""

inbox_url = bus_url + "/api/pgmq/send"

if not manifest_file.exists():
    exit(0)

manifest = json.loads(manifest_file.read_text())
custom_total = manifest.get("custom_skills", 0)
if custom_total == 0:
    exit(0)

# Read skill contents from individual files (FULL content — no truncation)
contents = []
if contents_dir.is_dir():
    for i in range(len(manifest.get("skills", []))):
        cf = contents_dir / f"idx_{i}.txt"
        if not cf.exists():
            contents.append("")
            continue
        with open(cf, encoding="utf-8", newline="") as fh:
            contents.append(fh.read())
        if hashlib.sha256(contents[-1].encode("utf-8")).hexdigest() != manifest["skills"][i]["sha256"]:
            print("ERR: the collected skills changed while reading them (another collector running?); nothing sent",
                  file=sys.stderr)
            exit(1)

agent_name = os.environ.get("AGENT_NAME", "").strip()
total_skills = manifest.get("total_skills", 0)
generated = manifest.get("generated", "")

# ── Build messages with FULL skill content ──────────────────
# The bus refuses a message over 65,536 bytes (core/fleet_bus/validate.py),
# measured on the serialized envelope. The text is JSON inside JSON there, so
# quotes, newlines and non-ASCII take several times their own size: cost() is
# what a text adds to the envelope. It adds up character by character, so the
# cost of a joined text is the sum of its pieces' costs.
# orch-skill-report-process.py joins the parts by "Generated:" and "Part: X/Y"
# and skips a skill's own text by "Content lines: N".
MAX_ENVELOPE = 65_536 - 512
MAX_SUMMARY_CHARS = 2_000


def cost(text):
    return len(json.dumps(json.dumps(text)[1:-1])) - 2


def envelope(blocks, part):
    header = [
        f"━━━ Skill Report — {manifest.get('sender', agent_name)} ━━━",
        f"Generated: {generated}",
        f"Total skills installed: {total_skills}",
        f"Custom skills (not upstream): {custom_total}",
        f"Part: {part}",
        "",
    ]
    return json.dumps({
        "from": agent_name,
        "subject": "SKILL_REPORT",  # the bus accepts only UPPER_CASE names
        "body": json.dumps({"topic": "reports", "text": "\n".join(header + blocks)}),
        # priority omitted: strict bus validator (2026-09-02) requires
        # int 0-100 or absent; string priorities are rejected 400.
    })


ROOM = MAX_ENVELOPE - len(envelope([], "9999/9999"))


def build_block(s, content, piece=""):
    catg = s.get("category", "")
    tag = f" ({catg})" if catg else ""
    return "\n".join([
        f"== Skill: {s.get('name', '?')}{tag} ==",
        f"Lines: {s.get('lines', 0)} | Age: {s.get('age_days', 0)}d",
        f"Description: {s.get('summary', '')[:MAX_SUMMARY_CHARS]}",
        *([f"Piece: {piece}"] if piece else []),
        f"Content lines: {content.count(chr(10)) + 1}",
        "",
        "--- Full content ---",
        content,
        "--- End skill ---",
        "",
    ])


def split_content(content, room):
    """Cut content into pieces of at most room; joined they are the content."""
    pieces, current, size = [], [], 0
    for line in content.splitlines(keepends=True):
        for unit in ([line] if cost(line) <= room else line):  # too long: by character
            unit_cost = cost(unit)
            if current and size + unit_cost > room:
                pieces.append("".join(current))
                current, size = [], 0
            current.append(unit)
            size += unit_cost
    return pieces + ["".join(current)]


chunks = []
current_size = 0
for i, s in enumerate(manifest.get("skills", [])):
    content = contents[i] if i < len(contents) else "(content unavailable)"
    blocks = [build_block(s, content)]
    if cost(blocks[0] + "\n") > ROOM:
        # 20: more digits in "Content lines:" than the empty block has
        frame = cost(build_block(s, "", "9999/9999") + "\n") + 20
        pieces = split_content(content, ROOM - frame)
        blocks = [build_block(s, c, f"{n}/{len(pieces)}") for n, c in enumerate(pieces, 1)]
    for block in blocks:
        block_size = cost(block + "\n")
        if not chunks or current_size + block_size > ROOM:
            chunks.append([])
            current_size = 0
        chunks[-1].append(block)
        current_size += block_size

# ── Send each chunk as its own inbox message ────────────────
class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The bus never redirects; following one would hand the token to its target."""
    def redirect_request(self, *args):
        return None


def redact(text):
    """The reply can quote the request's credentials back."""
    for secret in (auth_header.partition(" ")[2], env("FLEET_BASIC_AUTH", "FLEET_BUS_AUTH"),
                   env("FLEET_BASIC_AUTH", "FLEET_BUS_AUTH").partition(":")[2]):
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


opener = urllib.request.build_opener(NoRedirect)
headers = {"Content-Type": "application/json"}
if auth_header:
    headers["Authorization"] = auth_header

failed = 0
for ci, chunk in enumerate(chunks, 1):
    payload = {
        "queue": "inbox_orchestrator",
        "message": envelope(chunk, f"{ci}/{len(chunks)}"),
    }

    try:
        req = urllib.request.Request(
            inbox_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with opener.open(req, timeout=30) as resp:
            reply = resp.read()
        # Only a msg_id says the bus has it: a proxy's login page is a 200 too.
        if b'"msg_id"' not in reply or not json.loads(reply).get("msg_id"):
            raise ConnectionError("the reply is not from the bus (no msg_id)")
        print(f"Sent part {ci}/{len(chunks)} to the orchestrator inbox", flush=True)
    except urllib.error.HTTPError as e:
        failed += 1
        try:
            reason = redact(e.read().decode(errors="replace"))[:500]
        except Exception:
            reason = "(the reason could not be read)"
        print(f"ERR: part {ci}/{len(chunks)} refused: HTTP {e.code} {reason}", file=sys.stderr, flush=True)
    except OSError as e:  # URLError, timeout, reset: the later parts would fail too
        print(f"ERR: no connection at part {ci}/{len(chunks)}: {redact(str(e))}", file=sys.stderr, flush=True)
        exit(1)
    except Exception as e:  # no message or traceback: it can quote the token or the URL's password
        print(f"ERR: could not send part {ci}/{len(chunks)}: {type(e).__name__}", file=sys.stderr, flush=True)
        exit(1)

if failed:
    print(f"ERR: {failed} of {len(chunks)} report parts were not accepted", file=sys.stderr, flush=True)
    exit(1)
PYEOF
else
  echo "WARN: no FLEET_BUS_URL configured: $TOTAL custom skills found, no report sent" >&2
fi
