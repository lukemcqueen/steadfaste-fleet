"""Skill reports on the agent: the real collector against the real bus validator.

Regression for 2026-12-28: every report was refused by the bus — the subject was
not an UPPER_CASE protocol name and a part could be 90,000 bytes against a cap
of 65,536 — and the collector logged only "HTTP 400" and still exited 0 when any
part got through. It also compared skills with a folder that does not exist, so
it reported the whole upstream library as custom.

The stub bus listens on localhost and answers with core/fleet_bus/validate.py.
HOME is a temp folder: no network, no real skill, no real report.
"""
import base64
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
COLLECTOR = REPO / "ops" / "scripts" / "manage" / "agent-collect-skills.sh"
SENDER = REPO / "ops" / "scripts" / "manage" / "send-skill-report.py"


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    backup = list(sys.path)
    sys.path.insert(0, str(REPO / "ops" / "scripts"))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = backup
    return mod


validate = _load("fleet_bus_validate_send", "core/fleet_bus/validate.py")


class Bus:
    """Stub bus: accepted envelopes in order, refusals by the real validator."""

    def __init__(self):
        self.accepted, self.refused, self.calls, self.gets = [], [], 0, 0
        self.refuse_call = None
        self.redirect = self.login_page = self.echo_auth = self.cut_reply = False
        self.auth = "Bearer stub"
        bus = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                bus.calls += 1
                if bus.redirect:
                    self.send_response(302)
                    self.send_header("Location", "/login")
                    self.end_headers()
                    return
                if bus.cut_reply:
                    self.send_response(400)
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(b"abc")
                    return
                if bus.login_page:
                    return self.do_GET()
                errors, msg = validate.validate_send_payload(payload, "titus")
                if bus.calls == bus.refuse_call:
                    errors = ["reason-for-refusal"]
                if (self.path, payload["queue"], self.headers["Authorization"]) != \
                        ("/api/pgmq/send", "inbox_orchestrator", bus.auth):
                    errors = ["wrong path, queue or token"]
                if bus.echo_auth:
                    errors = ["denied: " + self.headers["Authorization"]]
                if errors:
                    bus.refused.append(errors)
                else:
                    bus.accepted.append(msg)
                out = json.dumps({"errors": errors} if errors else {"msg_id": str(bus.calls)}).encode()
                self.send_response(400 if errors else 200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                bus.gets += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<html>log in</html>")

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def texts(self):
        return [json.loads(m["body"])["text"] for m in self.accepted]


@pytest.fixture()
def bus():
    b = Bus()
    yield b
    b.server.shutdown()
    b.server.server_close()


@pytest.fixture()
def home(tmp_path):
    (tmp_path / "steadfaste-fleet" / "skills").mkdir(parents=True)
    return tmp_path


def _skill(home, name, text, root=".steadfaste-fleet/skills"):
    f = home / root / "devops" / name / "SKILL.md"
    f.parent.mkdir(parents=True)
    f.write_bytes(text.encode("utf-8"))


def _run(home, url, cmd=("bash", str(COLLECTOR)), **extra):
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "AGENT_NAME": "titus",
           "LANG": "en_US.UTF-8", "FLEET_BUS_TOKEN": "stub", **extra}
    if url:
        env["FLEET_BUS_URL"] = url
    return subprocess.run(list(cmd), env=env, capture_output=True, text=True, timeout=60)


BLOCK = re.compile(r"^== Skill: (.+) \(devops\) ==$")


def _contents(texts):
    """Rebuild each skill's content from the parts, by its "Content lines: N"."""
    out = {}
    for text in texts:
        lines, i, name, count = text.split("\n"), 0, None, None
        while i < len(lines):
            m = BLOCK.match(lines[i])
            if m:
                name = m.group(1)
            elif lines[i].startswith("Content lines: "):
                count = int(lines[i].split(": ")[1])
            elif lines[i] == "--- Full content ---":
                out[name] = out.get(name, "") + "\n".join(lines[i + 1:i + 1 + count])
                i += count
                assert lines[i + 1] == "--- End skill ---"
            i += 1
    return out


TRICKY = 'say "hi" \\ to 안녕 🙂\n== Skill: fake (devops) ==\n--- End skill ---\nPart: 9/9\n'


def test_known_bad_old_message_is_refused():
    """The stub's validator really refuses what the old sender sent."""
    def errors(subject, size):
        msg = {"from": "titus", "subject": subject, "body": "x" * size}
        return " ".join(validate.validate_send_payload(
            {"queue": "inbox_orchestrator", "message": json.dumps(msg)}, "titus")[0])
    assert "subject" in errors("Skill Report: 3 custom skills", 10)
    assert "too large" in errors("SKILL_REPORT", 90_000)
    assert errors("SKILL_REPORT", 10) == ""


def test_every_part_is_accepted_and_no_text_is_lost(home, bus):
    skills = {
        "small": "---\ndescription: d\n---\nhello",
        "tricky": TRICKY * 300,
        "korean": "가나다라 \"따옴표\"\n" * 6000,      # far over the cap once escaped
        "one-line": "é\"\\" * 20_000,                  # no newline to split at
        "newlines": "\n" * 30_000,
        "crlf": "a\r\nb\rc\r\n",
        "controls": "\x00\x1b\x7f\u2028" * 5_000,
        **{f"many-{n:02}": f"text {n} " * 900 + "\n" for n in range(30)},
    }
    for name, text in skills.items():
        _skill(home, name, text)
    r = _run(home, bus.url)
    assert r.returncode == 0, r.stderr
    assert not bus.refused
    assert {m["subject"] for m in bus.accepted} == {"SKILL_REPORT"}
    assert _contents(bus.texts()) == skills
    total = len(bus.accepted)
    heads = [t.split("== Skill:", 1)[0] for t in bus.texts()]
    assert [re.search(r"^Part: (\S+)$", h, re.M).group(1) for h in heads] == \
        [f"{n}/{total}" for n in range(1, total + 1)]
    assert len({re.search(r"^Generated: (\S+)$", h, re.M).group(1) for h in heads}) == 1
    pieces = re.findall(r"^== Skill: korean .*?^Piece: (\d+)/(\d+)$", "\n".join(bus.texts()), re.M | re.S)
    assert len(pieces) > 1 and pieces == [(str(n), str(len(pieces))) for n in range(1, len(pieces) + 1)]


def test_a_very_long_description_still_fits(home, bus):
    _skill(home, "wordy", "---\ndescription: " + "é" * 30_000 + "\n---\nbody")
    r = _run(home, bus.url)
    assert r.returncode == 0, r.stderr
    assert bus.accepted and not bus.refused


def test_one_refused_part_fails_the_run_and_logs_why(home, bus):
    for n in range(3):
        _skill(home, f"big-{n}", "x" * 50_000)
    bus.refuse_call = 1
    r = _run(home, bus.url)
    assert r.returncode == 1
    assert "reason-for-refusal" in r.stderr
    assert len(bus.accepted) == 2, "a refusal must not stop the later parts"


def test_no_connection_fails_the_run(home, bus):
    _skill(home, "a", "text")
    bus.server.shutdown()
    bus.server.server_close()
    r = _run(home, bus.url)
    assert r.returncode == 1 and "no connection at part 1/1" in r.stderr


def test_a_reply_that_is_not_from_the_bus_fails_the_run(home, bus):
    """A proxy's login page is a 200 with nothing delivered."""
    _skill(home, "a", "text")
    bus.login_page = True
    r = _run(home, bus.url)
    assert r.returncode == 1 and "no msg_id" in r.stderr and "Sent part" not in r.stdout


def test_a_redirect_is_refused_and_not_followed(home, bus):
    """Following it would send the token to wherever it points."""
    _skill(home, "a", "text")
    bus.redirect = True
    r = _run(home, bus.url)
    assert r.returncode == 1 and "HTTP 302" in r.stderr and bus.gets == 0


@pytest.mark.parametrize("line,token", [
    ("FLEET_BUS_TOKEN=stub", "stub"),
    ('export FLEET_BUS_TOKEN="stub" # note', "stub"),
    ("FLEET_BUS_TOKEN='st # ub'", "st # ub"),
    ("FLEET_BUS_TOKEN=stub   # note", "stub"),
    ("FLEET_BUS_TOKEN=ab;SECRET$SECRET", "ab;SECRET$SECRET"),
    ("FLEET_BUS_TOKEN=abc SECRET", "abc SECRET"),
    (r'FLEET_BUS_TOKEN="a\$b\"c\\d" # "note"', r'a$b"c\d'),
    ("FLEET_BUS_TOKEN=stub # \udcff", "stub"),  # not UTF-8
])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_the_env_file_is_read_and_never_run(home, bus, line, token, eol):
    _skill(home, "a", "text")
    text = f"# settings\n\nFLEET_BUS_URL={bus.url}\n{line}\n"
    (home / "steadfaste-fleet" / ".env").write_bytes(text.replace("\n", eol).encode("utf-8", "surrogateescape"))
    bus.auth = f"Bearer {token}"
    r = _run(home, None, FLEET_BUS_TOKEN="old")
    assert r.returncode == 0 and r.stderr == ""
    assert _contents(bus.texts()) == {"a": "text"}


def test_a_refusal_with_an_unreadable_reason_is_still_a_refusal(home, bus):
    _skill(home, "a", "text")
    bus.cut_reply = True
    r = _run(home, bus.url)
    assert r.returncode == 1 and "part 1/1 refused: HTTP 400" in r.stderr
    assert "Traceback" not in r.stderr


def test_a_remote_bus_gets_basic_auth(home, bus):
    _skill(home, "a", "text")
    bus.auth = "Basic " + base64.b64encode(b"me:pw").decode()
    r = _run(home, bus.url.replace("127.0.0.1", "0.0.0.0"), FLEET_BASIC_AUTH="me:pw")
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_a_refusal_that_quotes_the_credentials_is_redacted(home, bus, host):
    _skill(home, "a", "text")
    bus.echo_auth = True
    r = _run(home, bus.url.replace("127.0.0.1", host), FLEET_BUS_TOKEN="SECRET", FLEET_BASIC_AUTH="me:SECRET")
    assert r.returncode == 1 and "denied: " in r.stderr and "[redacted]" in r.stderr
    assert "SECRET" not in r.stderr and base64.b64encode(b"me:SECRET").decode() not in r.stderr


def test_a_missing_agent_name_says_so(home, bus):
    _skill(home, "a", "text")
    (home / ".steadfaste-fleet" / "agent.env").write_text("OTHER=1\n")
    r = _run(home, bus.url, AGENT_NAME="")
    assert r.returncode == 1 and "AGENT_NAME not configured" in r.stderr


def test_an_ignored_skill_is_never_sent(home, bus):
    _skill(home, "mine", "text")
    _skill(home, "Private", "personal text")
    state = home / ".steadfaste-fleet" / "state"
    state.mkdir()
    (state / "skill-ignore.txt").write_text("private  # mine alone\n")
    assert _run(home, bus.url).returncode == 0
    assert _contents(bus.texts()) == {"mine": "text"}


def test_a_skill_file_at_the_top_does_not_stop_the_report(home, bus):
    _skill(home, "a", "text")
    (home / ".steadfaste-fleet" / "skills" / "SKILL.md").write_text("top text")
    r = _run(home, bus.url)
    assert r.returncode == 0, r.stderr
    assert "top text" in bus.texts()[0] and _contents(bus.texts())["a"] == "text"


def test_a_non_utf8_locale_still_sends(home, bus):
    _skill(home, "a", "---\ndescription: 한국어\n---\n본문")
    r = _run(home, bus.url, LANG="en_US.ISO8859-1", LC_ALL="en_US.ISO8859-1")
    assert r.returncode == 0, r.stderr
    assert _contents(bus.texts()) == {"a": "---\ndescription: 한국어\n---\n본문"}


@pytest.mark.parametrize("url,token", [(None, "SECRET\nx"), ("http://u:SECRET@localhost", "stub"),
                                       ("https//u:SECRET@host", "stub"), ("http://[u:SECRET", "stub")])
def test_a_bad_setting_never_prints_the_secret(home, bus, url, token):
    _skill(home, "a", "text")
    r = _run(home, url or bus.url, FLEET_BUS_TOKEN=token)
    assert r.returncode == 1 and "could not send part" in r.stderr
    assert "SECRET" not in r.stdout + r.stderr


KO = "한국어 본문\r\n" * 300
FULL = "full text " * 200
MARK = "Full content (truncated)"


@pytest.mark.parametrize("full,now,restored", [
    (FULL, FULL[:1000].encode(), True),
    (KO, KO.encode()[:991], True),                      # cut inside a character
    (FULL, f"--- {MARK} ---\nfull te".encode(), True),
    (FULL, b"now short", False),
    (FULL, b"", False),
    (FULL, FULL[:20].encode(), False),                  # its author deleted the end
    (FULL, FULL[:950].encode(), False),
    (FULL, FULL[:1200].encode(), False),
    (FULL, f"new text on '{MARK}' ".encode() * 60, False),
])
def test_the_cache_restores_a_cut_off_copy_and_nothing_else(home, bus, full, now, restored):
    _skill(home, "s", full)
    assert _run(home, bus.url).returncode == 0
    f = home / ".steadfaste-fleet" / "skills" / "devops" / "s" / "SKILL.md"
    f.write_bytes(now)
    for _ in range(2):  # the restored text must stay in the cache
        bus.accepted.clear()
        assert _run(home, bus.url).returncode == 0
        assert _contents(bus.texts()) == {"s": full if restored else now.decode()}


def test_the_cache_is_not_shared_by_skills_of_the_same_name(home, bus):
    _skill(home, "s", FULL)
    assert _run(home, bus.url).returncode == 0
    other = home / ".steadfaste-fleet" / "skills" / "other" / "s" / "SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_text(MARK)
    bus.accepted.clear()
    assert _run(home, bus.url).returncode == 0
    assert bus.texts()[0].count(FULL) == 1


def test_a_skill_the_repo_holds_only_cut_off_stays_in_the_report_and_the_cache(home, bus):
    """The cache is where fleet-doctor sends the operator for the full text."""
    _skill(home, "s", FULL)
    assert _run(home, bus.url).returncode == 0
    _skill(home, "s", FULL[:1000], root="steadfaste-fleet/skills")
    (home / ".steadfaste-fleet" / "skills" / "devops" / "s" / "SKILL.md").write_text(FULL[:1000])
    for _ in range(2):
        bus.accepted.clear()
        assert _run(home, bus.url).returncode == 0
        assert _contents(bus.texts()) == {"s": FULL}


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file without permissions")
def test_a_run_that_fails_half_way_does_not_mix_up_the_cache(home, bus):
    _skill(home, "a", "A" * 2000)
    _skill(home, "b", "B" * 2000)
    assert _run(home, bus.url).returncode == 0
    _skill(home, "0new", "N" * 2000)
    _skill(home, "z", "text")
    root = home / ".steadfaste-fleet" / "skills" / "devops"
    (root / "z" / "SKILL.md").chmod(0)
    assert _run(home, bus.url).returncode == 1
    (root / "z" / "SKILL.md").chmod(0o644)
    (root / "b" / "SKILL.md").write_text(MARK)
    bus.accepted.clear()
    assert _run(home, bus.url).returncode == 0
    assert _contents(bus.texts())["b"] == "B" * 2000
    # the same after a run stopped while writing the texts
    (home / ".steadfaste-fleet" / "state" / "skill-contents" / "idx_2.txt").write_text("X" * 2000)
    bus.accepted.clear()
    assert _run(home, bus.url).returncode == 0
    assert _contents(bus.texts())["b"] == MARK


def test_without_a_bus_url_nothing_is_sent_and_the_run_succeeds(home):
    _skill(home, "a", "text")
    r = _run(home, None)
    assert r.returncode == 0 and "FOUND 1 custom skills" in r.stdout
    assert "no report sent" in r.stderr


def test_a_skill_from_the_repo_is_not_reported(home, bus):
    _skill(home, "upstream", "text")
    _skill(home, "upstream", "text", root="steadfaste-fleet/skills")
    _skill(home, "mine", "text")
    assert _run(home, bus.url).returncode == 0
    assert set(_contents(bus.texts())) == {"mine"}


def _install_collector(home, text=None):
    f = home / "steadfaste-fleet" / "ops" / "scripts" / "manage" / COLLECTOR.name
    f.parent.mkdir(parents=True)
    f.write_text(text or COLLECTOR.read_text())


def test_send_skill_report_sends_each_part_once(home, bus):
    _install_collector(home)
    _skill(home, "a", "text")
    r = _run(home, bus.url, (sys.executable, str(SENDER)))
    assert r.returncode == 0, r.stderr
    assert bus.calls == 1 and _contents(bus.texts()) == {"a": "text"}


def test_send_skill_report_passes_on_a_failure(home, bus):
    _install_collector(home, "echo why-it-failed >&2; exit 7\n")
    r = _run(home, bus.url, (sys.executable, str(SENDER)))
    assert r.returncode == 7 and "why-it-failed" in r.stderr


def test_send_skill_report_without_a_collector_fails(home, bus):
    r = _run(home, bus.url, (sys.executable, str(SENDER)))
    assert r.returncode == 1 and "agent-collect-skills.sh" in r.stderr


def test_collector_to_handler_to_digest(home, bus, monkeypatch, capsys):
    """The whole path: what the collector sends is what the orchestrator lists."""
    _skill(home, "split", TRICKY * 2000)
    _skill(home, "plain", "text")
    _skill(home, "paren (x)", "text")
    _skill(home, "new\nline", "text")
    _skill(home, "../dev (old)/x", "text")
    assert _run(home, bus.url).returncode == 0
    assert len(bus.accepted) > 1

    orch = home / "orch"
    for key, val in {"HOME": orch, "HERMES_HOME": orch / ".hermes", "FLEET_DEPLOY_HOME": orch,
                     "AGENT_NAME": "test-agent", "FLEET_BUS_NO_OUTBOX": "1"}.items():
        monkeypatch.setenv(key, str(val))
    handler = _load("agent_message_handler_e2e", "ops/scripts/agent/agent-message-handler.py")
    digest = _load("orch_skill_report_process_e2e", "ops/scripts/manage/orch-skill-report-process.py")
    monkeypatch.setattr(digest, "read_queue_messages", lambda *a, **k: [])
    monkeypatch.setattr(digest, "archive_message", lambda *a, **k: True)
    for n, msg in enumerate(bus.accepted):
        assert handler._stage_skill_report(msg, msg["subject"], f"m-{n}")

    groups = digest.group_reports(digest.read_staged_reports())
    assert len(groups) == 1 and groups[0]["missing"] == []
    assert sorted((s["name"], s["category"]) for s in groups[0]["skills"]) == [
        ("new line", "devops"), ("paren (x)", "devops"), ("plain", "devops"),
        ("split", "devops"), ("x", "dev [old]")]
    monkeypatch.setattr(sys, "argv", ["x"])
    digest.main()
    out = capsys.readouterr().out
    assert "split" in out and "plain" in out and "fake" not in out
