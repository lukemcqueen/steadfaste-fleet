"""Where the enforcer finds the covering-receipt rule (``_receipt_checker``).

From source the repo's OWN ``review-receipt-check.py`` must win: the lookup once
stopped one directory short of the repo root, so a checkout silently used the
version in ``~/steadfaste-fleet``, or none at all on a host without that folder.
The deployed plugin lives outside any repo and relies on the home fallback. When
nothing is found, a push must stay unauthorised (fail closed).
"""
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
PLUGIN_REL = pathlib.Path("plugins/governance-enforcer/__init__.py")
CHECKER_REL = pathlib.Path("ops/scripts/lib/review-receipt-check.py")

# A stand-in checker that covers everything, so "authorised" can only come from
# the file under test having been loaded.
STUB = (
    "def repo_slug(root):\n    return 'stub'\n\n"
    "def scan_covering(*args, **kwargs):\n    return True, 'stub'\n"
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    fake = tmp_path / "home"
    fake.mkdir()
    monkeypatch.setenv("HOME", str(fake))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    assert pathlib.Path.home() == fake
    return fake


@pytest.fixture
def load(monkeypatch):
    def _load(path):
        spec = importlib.util.spec_from_file_location("enf_receipt_lookup_mod", path)
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, mod)
        spec.loader.exec_module(mod)
        return mod
    return _load


def _write_checker(base, text=STUB):
    path = base / CHECKER_REL
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return path


def _deploy(home):
    """Copy the plugin to the deployed layout, outside any repo."""
    target = home / ".hermes" / PLUGIN_REL
    shutil.copytree((REPO / PLUGIN_REL).parent, target.parent,
                    ignore=shutil.ignore_patterns("__pycache__"))
    return target


def _loaded_from(mod):
    checker = mod._receipt_checker()
    return None if checker is None else pathlib.Path(checker.__file__).resolve()


def _push_args(tmp_path):
    """A one-commit repo and the push command that targets it."""
    work = tmp_path / "work"
    work.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q", str(work)], check=True, env=env)
    subprocess.run(["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=env)
    return {"command": f"git -C {work} push origin main"}


def test_source_uses_its_own_checker_ahead_of_another_checkout(home, load):
    decoy = _write_checker(home / "steadfaste-fleet")
    found = _loaded_from(load(REPO / PLUGIN_REL))
    assert found != decoy.resolve(), "loaded another checkout's checker"
    assert found == (REPO / CHECKER_REL).resolve()


def test_source_finds_its_checker_on_a_host_without_a_home_checkout(home, load):
    assert _loaded_from(load(REPO / PLUGIN_REL)) == (REPO / CHECKER_REL).resolve()


@pytest.mark.parametrize("base", ["steadfaste-fleet", ".steadfaste-fleet"])
def test_deployed_plugin_uses_the_home_fallback(home, load, tmp_path, base):
    expected = _write_checker(home / base)
    mod = load(_deploy(home))
    assert _loaded_from(mod) == expected.resolve()
    assert mod._push_authorised_by_receipt(_push_args(tmp_path)) is True


def test_nothing_found_does_not_authorise_a_push(home, load, tmp_path):
    mod = load(_deploy(home))
    assert mod._receipt_checker() is None
    assert mod._push_authorised_by_receipt(_push_args(tmp_path)) is False


def test_broken_checker_does_not_authorise_a_push(home, load, tmp_path):
    _write_checker(home / "steadfaste-fleet", "raise RuntimeError('broken')\n")
    mod = load(_deploy(home))
    assert mod._receipt_checker() is None
    assert mod._push_authorised_by_receipt(_push_args(tmp_path)) is False


def test_broken_own_checker_never_falls_through_to_another_checkout(home, load, tmp_path):
    repo = tmp_path / "repo"
    plugin = repo / PLUGIN_REL
    shutil.copytree((REPO / PLUGIN_REL).parent, plugin.parent,
                    ignore=shutil.ignore_patterns("__pycache__"))
    _write_checker(repo, "raise RuntimeError('broken')\n")
    _write_checker(home / "steadfaste-fleet")  # works, and would authorise the push
    mod = load(plugin)
    assert mod._receipt_checker() is None
    assert mod._push_authorised_by_receipt(_push_args(tmp_path)) is False
