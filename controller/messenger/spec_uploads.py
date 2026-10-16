"""Validate owner-supplied team specs and publish them before the first lead clone."""

from __future__ import annotations

import base64
import binascii
import io
import json
import re
import stat
import subprocess
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from fleet import recovery

MAX_UNPACKED = 20 * 1024 * 1024
MAX_REQUEST = 30 * 1024 * 1024
MAX_ENTRIES = 1000
DOCUMENT_SUFFIXES = {".md", ".markdown", ".txt"}


class InvalidSpecs(ValueError):
    pass


def _path(name: str, *, loose: bool) -> str:
    if (not name or "\\" in name or "\x00" in name or name.startswith("/")
            or re.match(r"^[A-Za-z]:", name)):
        raise InvalidSpecs(f"Unsafe spec path: {name[:80]}")
    parts = name.split("/")
    if (len(parts) > 12 or any(part in ("", ".", "..") or part.lower() == ".git"
                            or len(part.encode("utf-8")) > 200 for part in parts)
            or (loose and len(parts) != 1)):
        raise InvalidSpecs(f"Unsafe spec path: {name[:80]}")
    return PurePosixPath(*parts).as_posix()


def _decode(item: dict) -> bytes:
    if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("content_b64"), str):
        raise InvalidSpecs("Each upload needs a name and base64 content")
    try:
        return base64.b64decode(item["content_b64"], validate=True)
    except (binascii.Error, ValueError):
        raise InvalidSpecs(f"Invalid base64 for {item['name'][:80]}") from None


def parse(uploads) -> tuple[dict[str, str], str]:
    """Return UTF-8 document text by relative path and a note about skipped files."""
    if uploads is None or uploads == []:
        return {}, ""
    if not isinstance(uploads, list) or len(uploads) > MAX_ENTRIES:
        raise InvalidSpecs("Upload one ZIP or up to 1000 loose documents")
    if any(not isinstance(item, dict) or not isinstance(item.get("name"), str)
           or not isinstance(item.get("content_b64"), str) for item in uploads):
        raise InvalidSpecs("Each upload needs a name and base64 content")
    names = [item["name"] for item in uploads]
    zips = [name.lower().endswith(".zip") for name in names]
    if any(zips) and (len(uploads) != 1 or not zips[0]):
        raise InvalidSpecs("Choose one ZIP or loose Markdown/text files")
    documents: dict[str, str] = {}
    skipped = []
    total = 0

    def add(name: str, data: bytes, *, loose: bool):
        nonlocal total
        path = _path(name, loose=loose)
        if path in documents:
            raise InvalidSpecs(f"Duplicate spec path: {path}")
        total += len(data)
        if total > MAX_UNPACKED:
            raise InvalidSpecs("Specs exceed 20 MiB unpacked")
        parts = PurePosixPath(path).parts
        if ("__MACOSX" in parts or any(part == ".DS_Store" or part.startswith("._") for part in parts)
                or PurePosixPath(path).suffix.lower() not in DOCUMENT_SUFFIXES):
            skipped.append(path)
            return
        try:
            documents[path] = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            skipped.append(path)

    if zips[0]:
        data = _decode(uploads[0])
        if len(data) > MAX_UNPACKED:
            raise InvalidSpecs("ZIP exceeds 20 MiB")
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_ENTRIES:
                    raise InvalidSpecs("ZIP has more than 1000 entries")
                if sum(info.file_size for info in infos if not info.is_dir()) > MAX_UNPACKED:
                    raise InvalidSpecs("Specs exceed 20 MiB unpacked")
                seen = set()
                for info in infos:
                    name = info.filename.rstrip("/") if info.is_dir() else info.filename
                    path = _path(name, loose=False)
                    if path in seen:
                        raise InvalidSpecs(f"Duplicate spec path: {path}")
                    seen.add(path)
                    mode = info.external_attr >> 16
                    if stat.S_ISLNK(mode) or (mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                        raise InvalidSpecs(f"ZIP contains a link or special file: {path}")
                    if info.is_dir():
                        continue
                    if info.flag_bits & 1:
                        raise InvalidSpecs(f"Encrypted ZIP entry: {path}")
                    add(path, archive.read(info), loose=False)
        except (zipfile.BadZipFile, RuntimeError, EOFError, OSError, NotImplementedError):
            raise InvalidSpecs("Invalid ZIP archive") from None
    else:
        for item in uploads:
            data = _decode(item)
            add(item["name"], data, loose=True)
    if not documents:
        raise InvalidSpecs("No readable Markdown/text specs found")
    note = (f"Skipped {len(skipped)} non-text or unsupported file(s): "
            + ", ".join(skipped[:10]) + ("…" if len(skipped) > 10 else "")) if skipped else ""
    return documents, note


def publish(job, docs: dict[str, str], *, git, token: str, workspace_root: Path,
            integration_branch: str) -> str:
    """One idempotent controller commit on the main repo's integration branch."""
    if not docs:
        return ""
    root = f"docs/specs/{job['id']}"
    workspace_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"{job['id']}-specs-", dir=workspace_root) as tmp:
        checkout, _ = recovery.prepare(Path(tmp) / "repo", git.clone_url(job["repo"]),
                                       integration_branch, token=token)
        changed = False
        staged = []
        for name, content in docs.items():
            name = _path(name, loose=False)
            content = content.replace("\r\n", "\n").replace("\r", "\n")
            target = checkout / root / name
            ancestor = checkout
            for part in PurePosixPath(root, name).parts:
                ancestor /= part
                if ancestor.is_symlink():
                    raise RuntimeError(f"spec path contains a repository symlink: {name}")
            if target.exists():
                if not target.is_file() or target.read_text(encoding="utf-8") != content:
                    raise RuntimeError(f"spec path differs from an earlier upload: {name}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            staged.append(f"{root}/{name}")
            changed = True
        if changed:
            subprocess.run(["git", "-C", str(checkout), "add", "-f", "--", *staged], check=True,
                           capture_output=True, text=True)
            subprocess.run(["git", "-C", str(checkout), "-c", "maintenance.auto=false",
                            "-c", "user.name=Fleet Messenger",
                            "-c", "user.email=fleet-messenger@localhost", "commit", "-m",
                            f"docs: add team job {job['id']} specs"], check=True,
                           capture_output=True, text=True)
            recovery.push(checkout, integration_branch, token=token)
        tracked = set(subprocess.run(["git", "-C", str(checkout), "ls-tree", "-r", "-z",
                                      "--name-only", "HEAD", "--", root],
                                     check=True, capture_output=True).stdout.split(b"\0"))
        if not {f"{root}/{name}".encode("utf-8") for name in docs}.issubset(tracked):
            raise RuntimeError("spec commit omitted an accepted document")
        sha = subprocess.run(["git", "-C", str(checkout), "log", "-1", "--format=%H", "--", root],
                             check=True, capture_output=True, text=True).stdout.strip()
        if not sha:
            raise RuntimeError("spec commit missing from integration branch")
        return sha


def stored(docs: dict[str, str]) -> str:
    return json.dumps(docs, ensure_ascii=False)
