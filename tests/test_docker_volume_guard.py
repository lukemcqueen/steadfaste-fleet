"""The Claude Code Bash hook refuses typed Docker volume deletions (operator 2026-12-24)."""
import importlib.util
import io
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOK_PATH = REPO / "ops" / "install" / "harnesses" / "claude-code" / "no-verify-hook.py"
DETECTOR_PATH = REPO / "ops" / "scripts" / "lib" / "git-hook-bypass.py"

_spec = importlib.util.spec_from_file_location("volume_hook", HOOK_PATH)
HOOK = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(HOOK)


def _decision(command, detector_path=DETECTOR_PATH):
    out = io.StringIO()
    HOOK.handle({"tool_name": "Bash", "tool_input": {"command": command}}, out,
                detector_path=detector_path)
    text = out.getvalue()
    if not text:
        return None
    result = json.loads(text)["hookSpecificOutput"]
    assert result["hookEventName"] == "PreToolUse"
    assert result["permissionDecision"] == "deny"
    return result["permissionDecisionReason"]


@pytest.mark.parametrize("command", [
    "docker volume rm mweb_postgres01",
    "docker volume remove a b",
    "docker volume prune -af",
    "docker --context desktop-linux volume rm x",
    "/usr/local/bin/docker volume rm x",
    "sudo docker volume rm x",
    "docker system prune -af --volumes",
    "docker compose down -v",
    "docker compose -f docker-compose.mweb.yml -p mweb down --volumes",
    "docker-compose down -v",
    "docker compose rm -sfv db",
    "cd somewhere && docker volume rm x",
    "docker volume ls -q | xargs docker volume rm",
    "bash -c 'docker volume rm x'",
    "bash -o posix -c 'docker volume rm x' _ data",
    "sh -ec 'docker volume prune' _ data",
    "su user -c 'docker volume rm x'",
    "ssh host 'docker volume prune -f'",
    "echo $(docker volume prune -f)",
    "bash <<EOF\ndocker volume rm x\nEOF",
    "echo 'docker volume rm x' | bash",
    "printf 'docker volume prune -f' | tee log | sh",
    "docker --tlscacert ca.pem volume rm x",
    "podman --connection prod volume rm x",
    "docker compose down -v=true",
    "docker compose -p run down -v",
    "docker --context compose compose down -v",
    "docker volume --context prod rm x",
    "docker system --context prod prune --volumes",
    "docker compose --context prod down -v",
    "ssh host docker volume rm x",
    "ssh -p 2222 host docker compose down -v",
    "eval docker volume rm x",
    "watch -n 5 docker volume prune",
    "timeout 30 docker volume prune",
    "docker --host compose compose --profile run rm -v db",
    "sudo -u worker docker --context compose compose down --volumes",
    "docker volume ls -q | xargs -n 1 docker volume rm",
    "docker volume ls -q | xargs -i docker volume rm {}",
    "docker volume ls -q | xargs --replace docker volume rm {}",
    "docker volume ls -q | xargs -I ITEM docker volume rm ITEM",
    "printf '%s ' docker volume rm x | bash",
    r"printf '%s\n' 'docker volume rm x' | sh",
    "printf '%s' 'docker volume ' 'rm x' | sh",
    "printf 'docker volume rm %s' x | bash",
    "printf '%s volume %s x' docker rm | sh",
    "printf 'docker %s %s x' volume rm | sh",
    "printf '%s %s %s %s' docker volume rm x | sh",
    "command echo docker volume rm x | sh",
    "env REGION=test printf '%s ' docker volume rm x | bash",
    "command printf '%s volume %s x' docker rm | sh",
    "env REGION=test docker compose down -v",
    "env -S 'docker volume rm x'",
    "env -u REGION -S 'docker volume rm x'",
    "env -C /tmp --split-string='docker compose down -v'",
    "echo docker volume rm x | bash",
    "echo -n docker volume rm x | sh",
    "echo -ne docker volume prune | bash",
    r"printf '%s %s %s\n' docker volume prune | sh",
    r"printf '%b %b %b\n' docker volume prune | sh",
    r"printf '%b' 'docker\tvolume\tprune' | sh",
    r"echo -e 'docker\tvolume\tprune' | sh",
    r"printf 'docker volume rm %s\n' x | bash",
    "echo docker volume prune | tee log | sh",
    "env --split-string='docker volume --context prod rm x'",
    "env -S 'docker volume' rm x",
    "env -S'docker compose down -v'",
    "docker compose --profile exec --project-name run rm -v db",
    "docker-compose -f run --project-directory exec down --volumes",
    "bash -c 'docker\tvolume\trm\tx'",
    "sh -c 'docker\tcompose\tdown\t-v'",
])
def test_volume_deletion_is_refused(command):
    reason = _decision(command)
    assert reason and "DOCKER VOLUME DELETION REFUSED" in reason


@pytest.mark.parametrize("command", [
    "docker volume ls",
    "docker volume inspect x",
    "docker system df -v",
    "docker system prune -f",
    "docker image prune -a -f",
    "docker builder prune -f",
    "docker compose down",
    "docker compose up -d -V",
    "docker compose logs -f",
    "docker compose down --volumes=false",
    # -v and rm here belong to the container's command or a mount, not to compose.
    "docker compose run -v ./src:/app web rm -r build",
    "docker compose exec app rm -rv build",
    "docker compose -p down run -v ./src:/app web rm build",
    "docker-compose --profile rm exec app rm -rv build",
    "docker-compose run --rm -v data:/data web ls",
    "echo 'docker volume rm x' | grep volume",
    """bash -c 'echo "$1"' _ 'docker volume rm x'""",
    """sh -ec 'printf "%s\\n" "$1"' _ 'docker volume prune'""",
    "bash -o posix -c 'echo hello' _ 'docker compose down -v'",
    "bash ./report.sh 'docker volume rm x'",
    "echo docker volume rm x",
    "echo -n docker volume rm x",
    r"printf '%s %s %s\n' docker volume prune",
    r"printf '%s %s %s\n' docker volume ls | sh",
    r"printf '%b %b %b\n' docker volume ls | sh",
    r"printf '%s' 'docker\tvolume\tprune' | sh",
    r"echo -E 'docker\tvolume\tprune' | sh",
    "env -S 'echo docker volume rm x'",
    "env -u REGION -S 'echo docker volume rm x'",
    "echo docker volume rm x | grep volume",
    "printf '%s' 'env -S docker volume rm x'",
    "printf '%s ' docker volume prune",
    r"printf '# %s\n' 'docker volume rm x' | sh",
    "echo '# ' 'docker volume rm x' | bash",
    "command echo docker volume rm x",
    "printf '%s volume %s x' docker inspect | sh",
    "grep docker volume rm x",
    "ssh host echo docker volume rm x",
    "eval echo docker volume rm x",
    "docker system --context prod prune -f",
    "docker --context compose compose run -v ./src:/app app rm build",
    "docker run -v data:/data alpine ls",
    "git commit -m 'refuse docker volume rm'",
    "rg 'docker volume prune' docs",
    "cat > notes.md <<EOF\ndocker volume rm x\nEOF",
])
def test_other_commands_pass(command):
    assert _decision(command) is None


def test_missing_lexer_still_refuses(tmp_path):
    assert _decision("docker volume rm x", tmp_path / "absent.py")
    assert _decision("docker compose down -v", tmp_path / "absent.py")
    assert _decision("docker volume ls", tmp_path / "absent.py") is None


@pytest.mark.parametrize("command", [
    "docker volume --context prod rm x",
    "docker system --context prod prune --volumes",
    "docker compose --context prod down -v",
])
def test_degraded_lexer_catches_persistent_options(command, tmp_path, monkeypatch):
    assert _decision(command, tmp_path / "absent.py")

    def broken_lexer(_command):
        raise ValueError("lexer failure")

    monkeypatch.setattr(HOOK, "load_detector", lambda path: type("Detector", (), {"lex": broken_lexer}))
    assert _decision(command)
