"""secret-leak-detector.sh must survive binary and compressed staged files.

Known-bad case: under a UTF-8 locale the detector died with "sed: illegal byte sequence" on compressed
files and blocked the commit. They are decompressed and scanned, so compression, a binary wrapper or a fake compression header is
not a way past the scan.
"""
import bz2
import gzip
import lzma
import os
import random
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ops" / "scripts" / "secret-leak-detector.sh"
# Built at runtime so this file itself holds no address for the scanner to flag.
EMAIL = "someone" + "@" + "real-corp.io"


def _noise(n=200_000):
    r = random.Random(1)
    return bytes(r.randrange(32, 256) for _ in range(n))


def _scan(tmp_path, name, data, public=True):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / name).write_bytes(data)
    subprocess.run(["git", "-C", str(tmp_path), "add", name], check=True)
    env = dict(os.environ, LC_ALL="en_US.UTF-8", LANG="en_US.UTF-8",
               PII_PUBLIC_REPO=str(tmp_path) if public else "/nonexistent")
    return subprocess.run(["bash", str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, timeout=120)


@pytest.mark.parametrize("name,data", [
    ("bible.gz", gzip.compress(_noise())),
    ("bible.bz2", bz2.compress(_noise())),
    ("bible.xz", lzma.compress(_noise())),
], ids=["gzip", "bzip2", "xz"])
def test_compressed_files_do_not_crash(tmp_path, name, data):
    r = _scan(tmp_path, name, data)
    assert r.returncode == 0, r.stdout + r.stderr
    assert b"illegal byte sequence" not in r.stderr


def test_other_binary_files_do_not_crash(tmp_path):
    r = _scan(tmp_path, "bible.dat", b"\0\xff\xfe" + _noise(), public=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert b"illegal byte sequence" not in r.stderr


@pytest.mark.parametrize("data", [
    b"\0\xff\xfe binary\n" + EMAIL.encode() + b"\n\x80\x81",
    b"\x1f\x8b\x08 not really gzip\n" + EMAIL.encode() + b"\n",
    gzip.compress(b"x") + EMAIL.encode() + b"\n",
], ids=["plain-binary", "fake-gzip-header", "gzip-with-trailing-text"])
def test_text_in_binary_or_fake_compressed_files_is_still_blocked(tmp_path, data):
    r = _scan(tmp_path, "blob.bin", data)
    assert r.returncode == 1, r.stdout + r.stderr
    assert b"BLOCKED" in r.stdout and b"real-corp.io" in r.stdout


@pytest.mark.parametrize("data", [
    gzip.compress(EMAIL.encode() + b"\n"),
    gzip.compress(EMAIL.encode() + b"\n", compresslevel=0),
    bz2.compress(EMAIL.encode() + b"\n"),
    lzma.compress(EMAIL.encode() + b"\n"),
], ids=["gzip", "gzip-stored", "bzip2", "xz"])
def test_text_inside_a_compressed_file_is_blocked(tmp_path, data):
    r = _scan(tmp_path, "packed.bin", data)
    assert r.returncode == 1, r.stdout + r.stderr
    assert b"BLOCKED" in r.stdout and b"real-corp.io" in r.stdout
