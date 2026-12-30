"""The runner bundle hash and pack (vapula_runner/bundle.py, vap-mqap)."""

import tarfile
import time
from pathlib import Path

from vapula_runner import bundle

RUNNER = Path(__file__).resolve().parent.parent


def tree(root: Path) -> Path:
    (root / "vapula_runner/__pycache__").mkdir(parents=True)
    (root / "vapula_runner/__init__.py").write_text("__version__ = '0.1'\n")
    (root / "vapula_runner/__pycache__/x.cpython-312.pyc").write_bytes(b"compiled")
    (root / "systemd").mkdir()
    (root / "systemd/vapula-runner.service").write_text("[Unit]\n")
    (root / "images/run-python").mkdir(parents=True)
    (root / "images/run-python/Dockerfile").write_text("FROM python\n")
    (root / "install.sh").write_text("#!/bin/sh\n")
    (root / "install.sh").chmod(0o755)
    (root / "tests").mkdir()
    (root / "tests/test_x.py").write_text("x")
    (root / "README.md").write_text("docs")
    return root


def test_the_hash_covers_the_code_and_not_tests_caches_or_docs(tmp_path):
    root = tree(tmp_path)
    first = bundle.code_hash(root)
    assert len(first) == 64
    assert [p.as_posix() for p in bundle.files(root)] == [
        "images/run-python/Dockerfile", "install.sh", "systemd/vapula-runner.service", "vapula_runner/__init__.py"]
    for unrelated in ("tests/test_x.py", "README.md", "images/README.md", "vapula_runner/__pycache__/x.cpython-312.pyc"):
        (root / unrelated).write_text("changed")
        assert bundle.code_hash(root) == first, unrelated
    (root / "vapula_runner/__init__.py").write_text("__version__ = '0.2'\n")
    assert bundle.code_hash(root) != first


def test_the_images_hash_changes_only_with_the_images(tmp_path):
    root = tree(tmp_path)
    images = bundle.images_hash(root)
    (root / "vapula_runner/__init__.py").write_text("changed")
    assert bundle.images_hash(root) == images
    (root / "images/run-python/Dockerfile").write_text("FROM python:3.13\n")
    assert bundle.images_hash(root) != images


def test_an_older_runner_counts_the_same_files_in_the_bundle(tmp_path):
    """It checks the hashes with its own copy of bundle.py, which may leave out less (vap-6h9g)."""
    root = tree(tmp_path / "src")
    (root / "images/README.md").write_text("what is in the images")
    bundle.pack(root, tmp_path / "bundle.tar.gz")
    out = tmp_path / "out"
    with tarfile.open(tmp_path / "bundle.tar.gz") as tar:
        tar.extractall(out, filter="data")
    everything = sorted((p.relative_to(out) for p in out.rglob("*") if p.is_file()), key=lambda p: p.as_posix())
    assert bundle._digest(out, everything) == bundle.code_hash(root)
    assert bundle._digest(out, [p for p in everything if p.parts[0] == "images"]) == bundle.images_hash(root)


def test_a_directory_with_no_runner_has_no_hash(tmp_path):
    assert bundle.code_hash(tmp_path) == "" and bundle.images_hash(tmp_path) == ""
    assert bundle.built_images_hash(tmp_path) == ""


def test_a_pack_unpacks_to_the_same_hash_and_is_the_same_bytes_each_time(tmp_path, monkeypatch):
    root = tree(tmp_path / "src")
    one, two = tmp_path / "one.tar.gz", tmp_path / "two.tar.gz"
    assert bundle.pack(root, one) == bundle.code_hash(root)
    # A second later the bytes are still the same: the gzip header carries no time.
    later = time.time() + 1
    monkeypatch.setattr(time, "time", lambda: later)
    bundle.pack(root, two)
    assert one.read_bytes() == two.read_bytes()
    out = tmp_path / "out"
    with tarfile.open(one) as tar:
        tar.extractall(out, filter="data")
    assert bundle.code_hash(out) == bundle.code_hash(root)
    assert (out / "install.sh").stat().st_mode & 0o111


def test_the_checked_in_runner_has_a_hash():
    assert len(bundle.code_hash(RUNNER)) == 64
