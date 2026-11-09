"""Bounded, controller-owned evidence produced by an isolated E2E verifier."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from pathlib import Path

from fleet import try_it

ROOT = ".fleet-evidence"
MAX_FILES = 20
MAX_ENTRIES = 100
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 4_000_000
MAX_PATH_BYTES = 240
MAX_DEPTH = 4
MAX_OUTPUT_CHARS = 4_000
MAX_RENDER_CHARS = 16_000
WORKER_NOTE = "evidence.md"
WORKER_NOTE_CHARS = 4_000
# The worker's own notes: always kept, rendered as text, never attachments.
WORKER_NOTES = (WORKER_NOTE, try_it.NOTE)
WORKER_ATTACHMENTS = 5
WORKER_ARTIFACT_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".log", ".txt", ".md"}
_NAME = re.compile(r"[A-Za-z0-9_. -]{1,100}\Z")


def new_run(workspace: Path) -> Path:
    """Allocate a fresh destination in the trusted checkout, never via a link."""
    root = Path(workspace) / ROOT
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ValueError("evidence destination is not a directory")
    root.mkdir(exist_ok=True)
    destination = root / uuid.uuid4().hex
    destination.mkdir(mode=0o700)
    return destination


def collect(snapshot: Path, destination: Path) -> tuple[list[dict], int]:
    """Copy bounded regular files without following links or opening special files."""
    source = Path(snapshot) / ROOT
    if not source.is_dir() or source.is_symlink():
        return [], 0
    files: list[dict] = []
    omitted = entries = total = 0
    pending = [(source, Path("."))]
    while pending and entries < MAX_ENTRIES:
        directory, relative = pending.pop()
        try:
            children = os.scandir(directory)
        except OSError:
            omitted += 1
            continue
        with children:
            for child in children:
                entries += 1
                if entries > MAX_ENTRIES:
                    omitted += 1
                    break
                path = relative / child.name
                if relative == Path(".") and child.name == "manifest.json":
                    omitted += 1
                    continue
                if len(path.as_posix().encode()) > MAX_PATH_BYTES or not _NAME.fullmatch(child.name):
                    omitted += 1
                    continue
                try:
                    if child.is_dir(follow_symlinks=False):
                        if len(path.parts) < MAX_DEPTH:
                            pending.append((Path(child.path), path))
                        else:
                            omitted += 1
                        continue
                    info = child.stat(follow_symlinks=False)
                    if (not stat.S_ISREG(info.st_mode) or len(files) >= MAX_FILES
                            or info.st_size > MAX_FILE_BYTES or total + info.st_size > MAX_TOTAL_BYTES):
                        omitted += 1
                        continue
                    fd = os.open(child.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    try:
                        checked = os.fstat(fd)
                        if not stat.S_ISREG(checked.st_mode) or checked.st_size > MAX_FILE_BYTES:
                            omitted += 1
                            continue
                        with os.fdopen(fd, "rb", closefd=False) as stream:
                            data = stream.read(MAX_FILE_BYTES + 1)
                        if len(data) > MAX_FILE_BYTES or total + len(data) > MAX_TOTAL_BYTES:
                            omitted += 1
                            continue
                    finally:
                        os.close(fd)
                    target = destination / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    target.chmod(0o600)
                    total += len(data)
                    files.append({"path": path.as_posix(), "bytes": len(data),
                                  "sha256": hashlib.sha256(data).hexdigest()})
                except OSError:
                    omitted += 1
    return files, omitted


def finish(destination: Path, *, passed: bool, output: str, files: list[dict], omitted: int) -> None:
    lines = output.splitlines()[-40:]
    tail = "\n".join(lines)[-MAX_OUTPUT_CHARS:]
    body = {"passed": passed, "output": tail, "files": files, "omitted": omitted}
    (destination / "manifest.json").write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n")


def _inert(value: str) -> str:
    printable = "".join(char for char in value if char in "\n\t" or char.isprintable())
    return printable.replace("#", "#\u200b").replace("@", "@\u200b").replace("<", "&lt;")


def render(workspace: Path) -> str:
    """Render controller manifests as inert, bounded PR body text."""
    root = Path(workspace) / ROOT
    if not root.is_dir() or root.is_symlink():
        return ""
    sections = []
    manifests = sorted(root.glob("*/manifest.json"),
                       key=lambda path: path.lstat().st_mtime, reverse=True)
    for manifest in manifests:
        if (not re.fullmatch(r"[0-9a-f]{32}", manifest.parent.name)
                or manifest.parent.is_symlink() or manifest.is_symlink() or not manifest.is_file()
                or manifest.stat().st_size > 32_000):
            continue
        try:
            data = json.loads(manifest.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("files"), list):
            continue
        omitted = data.get("omitted")
        omitted = omitted if isinstance(omitted, int) and omitted >= 0 else 0
        lines = [f"E2E {'passed' if data.get('passed') else 'failed'}; "
                 f"{len(data['files'])} retained files, {omitted} omitted."]
        for item in data["files"][:MAX_FILES]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("path") or "")
            parts = Path(name).parts
            digest = str(item.get("sha256") or "")
            size = item.get("bytes")
            if (not parts or len(name.encode()) > MAX_PATH_BYTES
                    or any(part in (".", "..") or not _NAME.fullmatch(part) for part in parts)
                    or not isinstance(size, int) or size < 0 or size > MAX_FILE_BYTES
                    or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                continue
            shown = f"{ROOT}/{manifest.parent.name}/{name}"
            lines.append(f"- `{_inert(shown)}` ({size} bytes; SHA-256 `{digest}`)")
        output = _inert(str(data.get("output") or "")[-MAX_OUTPUT_CHARS:])
        if output:
            lines += ["", "Command output (last lines):", "", *("    " + line for line in output.splitlines())]
        sections.append("\n".join(lines))
        break  # The newest verifier run is the one that gates this candidate.
    if not sections:
        return ""
    return ("**Evidence**\n\n" + "\n\n".join(sections))[:MAX_RENDER_CHARS]


def archive_latest(workspace: Path, archive_root: Path, *, run_name: str | None = None) -> Path:
    """Retain the current run when exact-head verification uses a throwaway checkout."""
    root = Path(workspace) / ROOT
    manifests = sorted(root.glob("*/manifest.json"),
                       key=lambda path: path.lstat().st_mtime, reverse=True)
    for manifest in manifests:
        run = manifest.parent
        if ((run_name is not None and run.name != run_name)
                or not re.fullmatch(r"[0-9a-f]{32}", run.name) or run.is_symlink()
                or manifest.is_symlink() or not manifest.is_file()
                or manifest.stat().st_size > 32_000):
            continue
        data = json.loads(manifest.read_text())
        if not isinstance(data, dict) or not isinstance(data.get("files"), list):
            continue
        archive_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination = archive_root / run.name
        destination.mkdir(mode=0o700, exist_ok=False)
        total = 0
        for item in data["files"][:MAX_FILES]:
            name = item.get("path") if isinstance(item, dict) else None
            if not isinstance(name, str):
                continue
            path = Path(name)
            if (not path.parts or any(part in (".", "..") or not _NAME.fullmatch(part)
                                      for part in path.parts)):
                continue
            source = run / path
            if source.is_symlink() or not source.is_file() or source.stat().st_size > MAX_FILE_BYTES:
                continue
            total += source.stat().st_size
            if total > MAX_TOTAL_BYTES:
                break
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target, follow_symlinks=False)
        shutil.copyfile(manifest, destination / "manifest.json", follow_symlinks=False)
        return destination
    raise ValueError("verified E2E evidence manifest is missing")


def capture_worker(workspace: Path, archive: Path) -> bool:
    """Copy a stopped worker's bounded proof outside Git; return whether it supplied any."""
    archive = Path(archive)
    source = Path(workspace) / ROOT
    if not source.is_dir() or source.is_symlink():
        if archive.is_dir() and not archive.is_symlink():
            shutil.rmtree(archive)
        return False
    if archive.exists():
        if archive.is_symlink() or not archive.is_dir():
            raise ValueError("worker evidence archive is unsafe")
        shutil.rmtree(archive)
    archive.mkdir(mode=0o700, parents=True)
    files, omitted = collect(workspace, archive)
    files.sort(key=lambda item: (item["path"] not in WORKER_NOTES,
                                 Path(item["path"]).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"},
                                 item["path"]))
    retained = []
    artifacts = 0
    for item in files:
        if (item["path"] not in WORKER_NOTES
                and Path(item["path"]).suffix.lower() not in WORKER_ARTIFACT_EXTENSIONS):
            (archive / item["path"]).unlink()
            omitted += 1
            continue
        if item["path"] in WORKER_NOTES or artifacts < WORKER_ATTACHMENTS:
            retained.append(item)
            artifacts += item["path"] not in WORKER_NOTES
        else:
            (archive / item["path"]).unlink()
            omitted += 1
    files = retained
    (archive / "manifest.json").write_text(json.dumps({"files": files, "omitted": omitted}))
    return bool(render_worker(archive))


def worker_files(archive: Path) -> list[dict]:
    """Only files the controller copied and hashed may become PR attachments."""
    archive = Path(archive)
    manifest = archive / "manifest.json"
    if archive.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        return []
    try:
        data = json.loads(manifest.read_text())
    except (OSError, ValueError):
        return []
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list):
        return []
    kept = []
    for item in files[:MAX_FILES]:
        name = item.get("path") if isinstance(item, dict) else None
        if (not isinstance(name, str) or name in WORKER_NOTES
                or Path(name).suffix.lower() not in WORKER_ARTIFACT_EXTENSIONS):
            continue
        path = Path(name)
        if (not path.parts or len(name.encode()) > MAX_PATH_BYTES or
                any(part in (".", "..") or not _NAME.fullmatch(part) for part in path.parts)):
            continue
        target = archive / path
        if target.is_symlink() or not target.is_file() or target.stat().st_size > MAX_FILE_BYTES:
            continue
        raw = target.read_bytes()
        if hashlib.sha256(raw).hexdigest() != item.get("sha256"):
            continue
        kept.append({"path": name, "bytes": raw})
        if len(kept) >= WORKER_ATTACHMENTS:
            break
    return kept


def render_worker(archive: Path, links: dict[str, str] | None = None) -> str:
    """Render copied worker claims as inert, bounded PR text with optional asset links."""
    archive = Path(archive)
    if not archive.is_dir() or archive.is_symlink():
        return ""
    note = archive / WORKER_NOTE
    body = ""
    if note.is_file() and not note.is_symlink() and note.stat().st_size <= MAX_FILE_BYTES:
        body = note.read_text(errors="replace")[:WORKER_NOTE_CHARS]
    files = worker_files(archive)
    tried = try_it.read(archive)
    if not body.strip() and not files and not tried:
        return ""
    lines = ["**Worker evidence**", ""]
    if tried:
        lines += ["Tried it (the worker's own run of the changed program):", "",
                  *("    " + line for line in _inert(tried).splitlines()), ""]
    if body.strip():
        lines += ["Worker's account of commands and observations:", "",
                  *("    " + line for line in _inert(body.strip()).splitlines()), ""]
    if files:
        lines.append("Retained artifacts:")
        for item in files:
            name = item["path"]
            label = _inert(name)
            url = (links or {}).get(name)
            lines.append(f"- [{label}]({url})" if url else f"- {label} (attachment pending)")
    return "\n".join(lines)[:MAX_RENDER_CHARS]
