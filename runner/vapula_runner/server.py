"""The runner's data port: snapshot in, output stream out, declared outputs afterwards.

Plain HTTP on the address the configuration names (docs/compute-offload.md,
"Shape" and "Runner"). The wire protocol is written down in runner/README.md;
keep the two in step. Standard library only.

    POST /v1/runs/<run id>            upload the snapshot and run the command
    GET  /v1/runs/<run id>            state, exit status, tail of the output
    GET  /v1/runs/<run id>/outputs    the declared outputs, as a tar
    POST /v1/runs/<run id>/cancel     stop the run

Every request carries a ticket for its run id (ticket.py), and the ticket
that starts a run was signed for that run request and no other. What a
request may ask for is fixed here and by the configuration: a request never
supplies a docker flag, a mount, a network name or a volume name.
"""

from __future__ import annotations

import base64
import binascii
import errno
import fcntl
import gzip
import ipaddress
import json
import logging
import os
import re
import select
import shutil
import socket
import socketserver
import stat
import struct
import subprocess
import tarfile
import threading
import time
import zlib
from dataclasses import dataclass, field, fields, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

from . import busy
from . import caches as caching
from . import execute as ex
from . import ticket as tickets
from . import warm as warmth

log = logging.getLogger("vapula_runner")

_DOCKER_ROOT_TIMEOUT = 20       # the one question at start-up where Docker keeps its data
_DISK_SHORT = "this host is short of disk space for kept build directories"

if not hasattr(tarfile, "data_filter"):     # pragma: no cover - depends on the interpreter
    raise ImportError("the runner needs tarfile extraction filters: Python 3.12 or later, "
                      "or 3.11.4, 3.10.12, 3.9.17 and later patch releases")

TICKET_SCHEME = "Vapula-Ticket"
RUN_HEADER = "Vapula-Run"
STREAM_TYPE = "application/vnd.vapula.run-stream"

# Frames of the output stream: one type byte, a four-byte big-endian length, the payload.
FRAME_OUTPUT, FRAME_EXIT, FRAME_ERROR, FRAME_KEEPALIVE = b"O", b"X", b"E", b"K"
_FRAME = struct.Struct("!cI")

BUSY_REASON = "host busy"   # "reason" in the 503 that refuses a run while the host is busy elsewhere
RUNNER_FAILED = 70          # the client's exit code for an E frame (docs/compute-offload.md)

GIB = 1 << 30
_ROUTE = re.compile(r"/v1/runs/([a-z0-9][a-z0-9-]{0,62})(/outputs|/cancel)?")
_CACHE_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,40}")
_SIZE = re.compile(r"([1-9][0-9]*)([bkmg]?)")
_UNITS = {"": 1, "b": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}

_MAX_EXTENDED_HEADER = 1 << 20      # a pax or GNU long-name header; tarfile reads it into memory
_MAX_EXTENDED_TOTAL = 4 << 20       # all such headers of one snapshot together
_MAX_DEPTH = 200                    # directories on the way to a member of a snapshot
_MAX_PATH_BYTES = 3072              # a member's whole path
_MAX_NAME_SHOWN = 120               # of a path, in a message or a log line
_QUICK_DRAIN_SECONDS = 0.25         # for a refusal that proves nothing about the sender
_PER_MEMBER_OVERHEAD = 4096         # tar headers and padding allowed for in the unpacked stream
_DRAIN_LIMIT = 16 << 20             # of a refused upload, read so the client sees the answer
_DRAIN_SECONDS = 5
_MAX_COMMAND_WORDS = 4096
_MAX_OUTPUT_PATTERNS = 64
_MAX_SKIPPED_LISTED = 50
_TAIL_BYTES = 64 << 10
_LABEL = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")     # the controller's rule for a host label
_MAX_LABELS = 32
_RUNNER_TOKEN = re.compile(r"vaprun_[!-~]{8,248}")      # as python3 -m vapula.apitoken --runner mints it
_EXTENDED_TYPES = (tarfile.XHDTYPE, tarfile.SOLARIS_XHDTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK)


# --- configuration -----------------------------------------------------------

class ConfigError(ValueError):
    """The configuration file is unusable. The message never holds the secret."""


@dataclass(frozen=True)
class Config:
    """The runner's configuration file, a JSON object with these keys (runner/README.md).

    The first five have no default. The limits marked "spec" come from
    docs/compute-offload.md; the others were chosen for this module.
    """
    host: str                               # the one address to listen on; never a wildcard
    port: int
    work_root: str
    ticket_secret: str = field(repr=False)
    images: Sequence[str] = ()              # the allowlist; a request for any other image is refused
    service_images: Sequence[str] = ()      # optional allowlist of side-service images (vap-apiq)
    default_image: str = ""                 # used when a request names none; must be on the allowlist
    docker_network: str = "bridge"          # what a run with network access is attached to
    max_runs: int = 2                       # runs at once, from upload to clean-up
    max_connections: int = 32
    max_connections_per_address: int = 8    # so one machine cannot hold every connection
    default_cpus: float = 4                 # spec
    max_cpus: float = 0                     # the most one run may ask for; 0: every core of this host
    pool_cpus: int = 0                      # cores given to the pool in all; 0: max_cpus, or every core
    default_memory: str = "8g"              # the fleet's worker limit
    max_memory: str = "8g"
    default_timeout: float = 3600           # spec
    max_timeout: float = 14400
    pids_limit: int = 1024
    max_snapshot_bytes: int = GIB           # compressed; spec (the client's own limit)
    max_unpacked_bytes: int = 8 * GIB
    max_members: int = 200000
    max_outputs_bytes: int = GIB
    max_caches: int = 8
    header_timeout: float = 10              # seconds for the request line and headers, in all
    body_idle_timeout: float = 30           # seconds without a byte of the snapshot
    upload_timeout: float = 900             # seconds for the whole snapshot
    send_timeout: float = 60                # seconds a write to the client may block
    outputs_timeout: float = 900            # seconds for a whole download of the outputs
    keepalive: float = 20                   # seconds of silence before a keep-alive frame
    ticket_max_lifetime: float = tickets.MAX_LIFETIME
    retain_seconds: float = 900             # how long a finished run's state and outputs are kept
    # The crash sweeper (sweep.py): how often it looks for what no live run owns, and how long a
    # leftover first seen after start-up must have been seen before it is removed.
    sweep_interval: float = 300
    sweep_min_age: float = 60
    # Warm build slots (warm.py). The three numbers are the spec's starting guesses: the size of
    # a tree's build output has not been measured yet (vap-oq6f.5 measured everything else).
    warm_max_slots: int = 3                 # per repository on this runner; 0: no warm slots, every run is cold
    warm_max_slot_bytes: int = 5 * GIB      # a slot larger than this after a run is deleted
    warm_budget_bytes: int = 40 * GIB       # all slots together; the least recently used go first
    warm_max_total_slots: int = 64          # of all repositories together on this runner; likewise
    # The pruner (prune.py): how often it looks, how long a slot may go unused (spec: 14 days),
    # and the free space under the work root below which the start of a run asks for a pass now.
    prune_interval: float = 3600            # spec: hourly
    prune_unused_seconds: float = 14 * 86400
    prune_image_unused_seconds: float = 30 * 86400  # spec: 30 days; 0 disables image pruning
    prune_min_free_bytes: int = 10 * GIB    # mine, not measured; 0: a run never asks for a pass
    # The controller (control.py). Both empty: the runner stands alone and talks to nobody.
    controller_url: str = ""                # Vapula's address, such as http://192.0.2.10:8800
    runner_token: str = field(default="", repr=False)
    labels: Sequence[str] = ()              # what this host offers: the labels a run may require
    controller_timeout: float = 5           # seconds one call to the controller may take, in all
    # Other work on this host (busy.py): lock files that work takes with flock. While another
    # process holds one, no new run is taken here and the controller is told the host is busy.
    busy_locks: Sequence[str] = ()          # absolute paths; a file that is missing is not busy
    self_update: bool = False               # take a newer runner from the controller when idle (update.py)

    def __post_init__(self):
        def need(condition: bool, message: str) -> None:
            if not condition:
                raise ConfigError(message)

        def number(name: str, low: float, whole: bool = False) -> None:
            value = getattr(self, name)
            kinds = (int,) if whole else (int, float)
            need(not isinstance(value, bool) and isinstance(value, kinds) and value >= low,
                 f"{name} must be a{' whole' if whole else ''} number, at least {low}")

        need(isinstance(self.host, str), "host must be an IP address")
        try:
            address = ipaddress.ip_address(self.host)
        except ValueError:
            raise ConfigError("host must be an IP address of this machine, not a name") from None
        need(not address.is_unspecified, "host must be one address of this machine, not a wildcard")
        number("port", 0, whole=True)
        need(self.port <= 65535, "port must be at most 65535")
        need(isinstance(self.work_root, str) and os.path.isabs(self.work_root), "work_root must be an absolute path")
        try:
            tickets.check_secret(self.ticket_secret)
        except ValueError as error:
            raise ConfigError(str(error)) from None
        need(isinstance(self.images, (list, tuple)) and all(
            isinstance(image, str) and ex._IMAGE.fullmatch(image) for image in self.images),
            "images must be a list of image references")
        need(isinstance(self.service_images, (list, tuple)) and all(
            isinstance(image, str) and ex._IMAGE.fullmatch(image) for image in self.service_images),
            "service_images must be a list of image references")
        need(isinstance(self.default_image, str) and (not self.default_image or self.default_image in self.images),
             "default_image must be one of images")
        need(isinstance(self.docker_network, str) and bool(ex._NETWORK.fullmatch(self.docker_network))
             and self.docker_network != "host", "docker_network must name a Docker network other than host")
        for name in ("max_runs", "max_connections", "max_connections_per_address", "pids_limit", "max_snapshot_bytes", "max_unpacked_bytes",
                     "max_members", "max_outputs_bytes"):
            number(name, 1, whole=True)
        number("max_caches", 0, whole=True)
        number("warm_max_slots", 0, whole=True)
        number("warm_max_slot_bytes", 1, whole=True)
        number("warm_budget_bytes", 1, whole=True)
        number("warm_max_total_slots", 1, whole=True)
        # An attached run holds its connection; the rest are for status, outputs and cancelling.
        need(self.max_connections > self.max_runs, "max_connections must be above max_runs")
        need(self.max_connections_per_address <= self.max_connections,
             "max_connections_per_address must be at most max_connections")
        number("max_cpus", 0)
        number("pool_cpus", 0, whole=True)
        for name in ("default_cpus", "default_timeout", "max_timeout", "header_timeout", "body_idle_timeout",
                     "upload_timeout", "send_timeout", "outputs_timeout", "keepalive", "ticket_max_lifetime"):
            number(name, 0.001)
        number("retain_seconds", 0)
        number("sweep_interval", 1)
        number("sweep_min_age", 0)
        number("prune_interval", 1)
        number("prune_unused_seconds", 60)
        number("prune_image_unused_seconds", 0)
        number("prune_min_free_bytes", 0, whole=True)
        for name in ("default_memory", "max_memory"):
            need(isinstance(getattr(self, name), str) and bool(_SIZE.fullmatch(getattr(self, name))),
                 f"{name} must be a size such as 8g")
        need(_size(self.default_memory) <= _size(self.max_memory), "default_memory is above max_memory")
        need(isinstance(self.controller_url, str) and isinstance(self.runner_token, str)
             and isinstance(self.self_update, bool), "controller_url and runner_token must be strings, self_update a bool")
        need(bool(self.controller_url) == bool(self.runner_token),
             "controller_url and runner_token go together: set both, or neither to run without a controller")
        if self.controller_url:
            controller_address(self.controller_url)
            # Said without the value: the message must never hold the token.
            need(bool(_RUNNER_TOKEN.fullmatch(self.runner_token)),
                 "runner_token must be this host's runner token (vaprun_...), from "
                 "python3 -m vapula.apitoken --runner NAME on the controller")
        need(isinstance(self.labels, (list, tuple)) and len(self.labels) <= _MAX_LABELS and all(
            isinstance(label, str) and _LABEL.fullmatch(label) for label in self.labels),
            f"labels must be a list of at most {_MAX_LABELS} labels (a lower-case letter or digit, "
            "then up to 39 of a-z 0-9 _ . -)")
        number("controller_timeout", 0.001)
        need(busy.check_paths(self.busy_locks),
             f"busy_locks must be a list of at most {busy.MAX_LOCKS} absolute paths of lock files")

    @property
    def cpu_limit(self) -> float:
        """The most cores one run may ask for."""
        return self.max_cpus or float(os.cpu_count() or 1)

    @property
    def pool_cores(self) -> int:
        """The cores this host gives to the pool, over all its runs at once: what the controller
        counts down from. Not the limit of one run, which is `cpu_limit`."""
        return self.pool_cpus or max(1, int(self.cpu_limit))

    @property
    def memory_limit(self) -> int:
        """The most memory one run may ask for, in bytes."""
        return _size(self.max_memory)


def controller_address(url: str) -> tuple:
    """(secure, host, port, path prefix) of the controller's address, or ConfigError.

    http is what a local network uses; https is taken too. The runner sends its
    token there, so the address names one host outright: credentials in it, a
    query or a fragment are refused.
    """
    def bad(why: str) -> ConfigError:
        return ConfigError(f"controller_url must be http://HOST:PORT or https://HOST ({why})")

    if not 0 < len(url) <= 300 or not url.isascii() or not url.isprintable() \
            or any(char.isspace() or char == "\\" for char in url):
        raise bad("a short printable address")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise bad("not a valid address") from None
    if parts.scheme not in ("http", "https"):
        raise bad("the scheme must be http or https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise bad("no credentials in the address; the token goes in runner_token")
    if not parts.hostname:
        raise bad("no host")
    if parts.query or parts.fragment or "?" in url or "#" in url:
        raise bad("no query or fragment")
    secure = parts.scheme == "https"
    return secure, parts.hostname, port or (443 if secure else 80), parts.path.rstrip("/")


def _size(text: str) -> int:
    number, unit = _SIZE.fullmatch(text).groups()
    return int(number) * _UNITS[unit]


def load_config(path) -> Config:
    """Read the configuration file. It holds the ticket secret and the runner token, so only its
    owner may read it."""
    try:
        with open(path, "rb") as handle:
            mode = os.fstat(handle.fileno()).st_mode
            if not stat.S_ISREG(mode):
                raise ConfigError(f"{path} is not a regular file")
            if mode & 0o077:
                raise ConfigError(f"{path} holds the runner's secrets and must be readable by its owner only "
                                  "(chmod 600)")
            raw = json.loads(handle.read().decode("utf-8"))
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error.strerror}") from None
    except ValueError as error:
        if isinstance(error, ConfigError):
            raise
        # A JSON error quotes a position, not the text, so no secret reaches the message.
        raise ConfigError(f"{path} is not a JSON object") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} is not a JSON object")
    known = {item.name for item in fields(Config)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"{path}: unknown keys: {', '.join(unknown)}")
    missing = [name for name in ("host", "port", "work_root", "ticket_secret", "images") if name not in raw]
    if missing:
        raise ConfigError(f"{path}: missing keys: {', '.join(missing)}")
    return Config(**raw)


# --- unpacking a snapshot ----------------------------------------------------

class SnapshotError(ValueError):
    """The snapshot is refused; whatever was unpacked so far must be deleted."""


class SnapshotTooLarge(SnapshotError):
    pass


class UploadError(Exception):
    """The snapshot did not arrive: the client went away, stalled, or the run was cancelled."""


class _Member(tarfile.TarInfo):
    """Refuses extended headers that would cost memory, before tarfile reads them.

    tarfile reads a pax or GNU long-name header into memory whole, and keeps
    every global pax header for the rest of the archive. Neither is a member,
    so the member limit does not bound them: a global header is refused
    outright (a snapshot has no use for one), and the others are held to a
    size each and a total.
    """

    def _proc_member(self, archive):
        if self.type == tarfile.XGLTYPE:
            raise SnapshotError("the snapshot holds a global extended header, which is not accepted")
        if self.type in _EXTENDED_TYPES:
            total = getattr(archive, "vapula_extended_bytes", 0) + self.size
            if self.size > _MAX_EXTENDED_HEADER or total > _MAX_EXTENDED_TOTAL:
                raise SnapshotError("the extended headers in the snapshot are too large")
            archive.vapula_extended_bytes = total
        return super()._proc_member(archive)


class _Gunzip:
    """Reads one gzip stream, refusing to produce more than *limit* bytes."""

    def __init__(self, source, limit: int):
        self._source = source
        self._limit = limit
        self._inflater = zlib.decompressobj(31)     # gzip wrapper only
        self._produced = 0
        self._pending = b""

    def read(self, size: int = 65536) -> bytes:
        found = bytearray()
        while len(found) < size and not self._inflater.eof:
            data = self._pending or self._source.read(65536)
            if not data:
                raise SnapshotError("the snapshot ends before its compressed stream does")
            piece = self._inflater.decompress(data, size - len(found))
            self._pending = self._inflater.unconsumed_tail
            self._produced += len(piece)
            if self._produced > self._limit:
                raise SnapshotTooLarge("the snapshot unpacks to more than this runner accepts")
            found += piece
        return bytes(found)

    def finish(self) -> None:
        """Read to the end of the stream, which checks its length and checksum."""
        while not self._inflater.eof:
            self.read(65536)
        if self._inflater.unused_data or self._source.read(1):
            raise SnapshotError("there is data after the end of the compressed snapshot")


def _lstat(path: str) -> Optional[os.stat_result]:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _shown(name: str) -> str:
    """A path from a snapshot, for a message: quoted, and cut short (a pax path can be a megabyte)."""
    return repr(name if len(name) <= _MAX_NAME_SHOWN else name[:_MAX_NAME_SHOWN] + "...")


def _real_directory(root: str, parts: Sequence[str], known: set, create: bool, allowed: int = 0) -> int:
    """Make sure every directory on the way to a member is a real one, never a link.

    Returns how many it had to create, at most *allowed*; the caller counts
    them as members.
    Nothing else writes to the workspace during the unpack, and a member is
    never unpacked over an existing one, so a directory once seen stays real.
    """
    created = 0
    for depth in range(1, len(parts) + 1):
        relative = "/".join(parts[:depth])
        if relative in known:
            continue
        path = os.path.join(root, relative)
        found = _lstat(path)
        if found is None and create:
            if created >= allowed:
                raise SnapshotTooLarge("the snapshot holds more members than this runner accepts")
            os.mkdir(path)
            created += 1
        elif found is None or not stat.S_ISDIR(found.st_mode):
            raise SnapshotError(f"{_shown(relative)} in the snapshot is not a directory, or is a link")
        known.add(relative)
    return created


def _member_parts(name: str, what: str, climbs: bool = False) -> tuple:
    """The names in a member's path or link target. Only a symbolic link's target may
    hold "..", and the caller then judges where it leads."""
    if not name or name.startswith("/") or "\0" in name:
        raise SnapshotError(f"{what} {_shown(name)} in the snapshot is absolute or empty")
    # Before the path is taken apart: a longer or deeper one costs time and memory at every step.
    if len(name) > _MAX_PATH_BYTES or len(name.encode("utf-8", "surrogateescape")) > _MAX_PATH_BYTES \
            or name.count("/") >= _MAX_DEPTH:
        raise SnapshotError(f"{what} {_shown(name)} in the snapshot is longer than {_MAX_PATH_BYTES} bytes "
                            f"or deeper than {_MAX_DEPTH} directories")
    parts = PurePosixPath(name).parts
    if ".." in parts and not climbs:
        raise SnapshotError(f"{what} {_shown(name)} in the snapshot leaves the tree")
    return parts


def unpack_snapshot(source, workspace: Path, *, max_unpacked_bytes: int, max_members: int,
                    files: Optional[list] = None) -> int:
    """Unpack a gzip-compressed tar read from *source* into the empty *workspace*.

    Returns the number of members. With *files*, a list, each regular file is noted in it as
    (path, modification time, size), for a warm slot's record of the snapshot (warm.stamp). Raises SnapshotError, leaving a partial
    tree for the caller to delete, for anything but regular files, directories
    and links that stay inside the tree; see runner/README.md, "Snapshot".
    Modification times are restored, those of directories last.

    Two layers refuse a hostile archive. The checks here are the strict ones:
    names and link targets are judged before anything is written, a member is
    never written through a link or over an existing member, and every link
    is resolved again once the tree is complete. Under them the standard
    library's `data` extraction filter judges each member a second time and
    clears the mode bits (setuid, setgid, sticky, group and other write).
    """
    root = str(workspace)
    reader = _Gunzip(source, max_unpacked_bytes + max_members * _PER_MEMBER_OVERHEAD + (1 << 20))
    real = {""}
    directories: List[tuple] = []
    links: List[str] = []
    count = unpacked = 0
    try:
        with tarfile.open(fileobj=reader, mode="r|", tarinfo=_Member, errorlevel=2) as archive:
            for member in archive:
                count += 1
                if count > max_members:
                    raise SnapshotTooLarge(f"the snapshot holds more than {max_members} members")
                parts = _member_parts(member.name, "path")
                if member.isdir():
                    kind = "dir"
                elif member.issym():
                    kind = "symlink"
                elif member.islnk():
                    kind = "hardlink"
                elif member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and member.sparse is None:
                    kind = "file"
                else:
                    raise SnapshotError(f"{_shown(member.name)} in the snapshot is a device, fifo or other "
                                        "special member")
                if not parts:               # the tree's own "." entry
                    if kind != "dir":
                        raise SnapshotError("the snapshot's root is not a directory")
                    continue
                relative = "/".join(parts)
                target = os.path.join(root, relative)
                # A directory a path implies is a member like any other: without this, a few
                # members with long fresh paths create directories without limit.
                try:
                    count += _real_directory(root, parts[:-1], real, create=True, allowed=max_members - count)
                except SnapshotTooLarge:
                    raise SnapshotTooLarge(f"the snapshot holds more than {max_members} members") from None
                existing = _lstat(target)
                if kind == "dir":
                    if existing is None:
                        os.mkdir(target)
                    elif not stat.S_ISDIR(existing.st_mode):
                        raise SnapshotError(f"{_shown(relative)} appears twice in the snapshot")
                    real.add(relative)
                    directories.append((target, member.mtime))
                    continue
                if existing is not None:
                    raise SnapshotError(f"{_shown(relative)} appears twice in the snapshot")
                if kind == "symlink":
                    aim = _member_parts(member.linkname, "link target", climbs=True)
                    if ".." in PurePosixPath(os.path.normpath("/".join(parts[:-1] + aim))).parts:
                        raise SnapshotError(f"link {_shown(relative)} in the snapshot points outside the tree")
                elif kind == "hardlink":
                    aim = _member_parts(member.linkname, "link target")
                    _real_directory(root, aim[:-1], real, create=False)
                    linked = _lstat(os.path.join(root, *aim)) if aim else None
                    if linked is None or not stat.S_ISREG(linked.st_mode):
                        raise SnapshotError(f"hard link {_shown(relative)} in the snapshot does not point at "
                                            "a file unpacked before it")
                else:
                    unpacked += member.size
                    if unpacked > max_unpacked_bytes:
                        raise SnapshotTooLarge("the snapshot unpacks to more than this runner accepts")
                    if files is not None:
                        files.append((relative, member.mtime, member.size))
                if kind == "symlink":
                    # Symlink containment is already enforced above (before creation)
                    # and below (via os.path.realpath after the whole tree unpacks).
                    # Create the symlink directly rather than through tarfile.data_filter,
                    # whose Python 3.10.12 backport falsely rejects valid in-tree '../'
                    # relative symlinks (vap-wqyw).
                    os.symlink(member.linkname, target)
                    links.append(target)
                    os.utime(target, (member.mtime, member.mtime), follow_symlinks=False)
                else:
                    archive.extract(tarfile.data_filter(member, root), root, filter="data")
        reader.finish()
        # A link judged while the tree was incomplete can come to point outside
        # it through a link unpacked later; judge them all again now.
        for link in links:
            resolved = os.path.realpath(link)
            if resolved != root and not resolved.startswith(root + os.sep):
                raise SnapshotError(f"link {_shown(os.path.relpath(link, root))} in the snapshot points outside the tree")
        for path, mtime in reversed(directories):
            os.utime(path, (mtime, mtime))
    except SnapshotError:
        raise
    except (tarfile.TarError, zlib.error, OSError, EOFError, ValueError, OverflowError,
            NotImplementedError) as error:
        raise SnapshotError(f"the snapshot cannot be unpacked: {str(error)[:300]}") from None
    return count


# --- packing declared outputs ------------------------------------------------

def output_pattern(pattern: object) -> "re.Pattern[str]":
    """The expression for one declared output path, or ValueError.

    Paths are relative to the tree's top and use `/`. `*` and `?` match within
    one name, `**` matches any number of directories, and a pattern that
    matches a directory takes everything beneath it.
    """
    if not isinstance(pattern, str) or not pattern or len(pattern) > 1024 or "\0" in pattern or "\n" in pattern:
        raise ValueError("an output path must be a short, non-empty string")
    names = pattern.rstrip("/").split("/")
    if pattern.startswith("/") or any(name in ("", ".", "..") for name in names):
        raise ValueError(f"output path {pattern!r} must be relative and stay inside the tree")
    expression = ""
    for index, name in enumerate(names):
        last = index == len(names) - 1
        if name == "**":
            expression += ".*" if last else "(?:[^/]+/)*"
            continue
        expression += "".join("[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char)
                              for char in name)
        expression += "" if last else "/"
    return re.compile(expression + "(?:/.*)?", re.DOTALL)


@dataclass
class Packed:
    """What became of a run's declared outputs."""
    path: Optional[Path] = None     # the tar, while it is there to fetch
    files: int = 0
    size: int = 0                   # bytes of the tar
    skipped: List[str] = field(default_factory=list)    # matched but not packed, with the reason
    error: str = ""

    def describe(self) -> dict:
        return {"available": self.path is not None, "files": self.files, "bytes": self.size,
                "skipped": self.skipped, "error": self.error}


def pack_outputs(workspace: Path, patterns: Sequence[str], destination: Path, *, max_bytes: int) -> Packed:
    """Write the files under *workspace* that match *patterns* to a gzip tar at *destination*.

    Only regular files are packed, by paths relative to the workspace. The
    tree is walked through directory descriptors without following links, so
    a link the run left behind is never read through: nothing outside the
    workspace can be packed. What matched but could not be packed (a link, a
    special file, a file or directory the runner's user cannot read) is listed
    in `skipped`, never silently dropped.
    """
    expressions = [output_pattern(pattern) for pattern in patterns]
    packed = Packed()

    def skip(relative: str, reason: str) -> None:
        if len(packed.skipped) < _MAX_SKIPPED_LISTED:
            packed.skipped.append(f"{relative}: {reason}")

    def unreadable(error: OSError) -> None:
        skip(str(error.filename), "directory cannot be read")

    total = 0
    try:
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as zipped, \
                tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for directory, directories, files, handle in os.fwalk(str(workspace), onerror=unreadable):
                directories.sort()
                inside = os.path.relpath(directory, str(workspace))
                for name in sorted(files):
                    relative = name if inside == "." else f"{inside}/{name}"
                    if not any(expression.fullmatch(relative) for expression in expressions):
                        continue
                    try:
                        opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=handle)
                    except OSError as error:
                        skip(relative, "is a link" if os.path.islink(os.path.join(directory, name))
                             else error.strerror or "cannot be opened")
                        continue
                    with os.fdopen(opened, "rb") as content:
                        found = os.fstat(opened)
                        if not stat.S_ISREG(found.st_mode):
                            skip(relative, "not a regular file")
                            continue
                        total += found.st_size
                        if total > max_bytes:
                            raise SnapshotTooLarge(f"the declared outputs are larger than {max_bytes} bytes")
                        member = tarfile.TarInfo(relative)
                        member.size, member.mtime = found.st_size, found.st_mtime
                        member.mode = stat.S_IMODE(found.st_mode) & 0o777
                        archive.addfile(member, content)
                        packed.files += 1
        packed.path, packed.size = destination, destination.stat().st_size
    except (OSError, tarfile.TarError, SnapshotTooLarge, RecursionError, ValueError) as error:
        # RecursionError: the walk recurses on older Pythons, and a run can leave a tree of any depth.
        if isinstance(error, SnapshotTooLarge):
            packed.error = str(error)
        elif isinstance(error, RecursionError):
            packed.error = "outputs could not be packed: the run left a tree too deep to walk"
        else:
            packed.error = f"outputs could not be packed: {str(error)[:300]}"
        packed.skipped = []
        packed.files = 0
        try:
            os.unlink(destination)
        except OSError:
            pass
    return packed


_OUTPUTS_HELPER_TIMEOUT = 120


def pack_outputs_in_container(
    spec: ex.RunSpec, docker: Sequence[str], list_helper: str, tar_helper: str,
    patterns: Sequence[str], destination: Path, *, max_bytes: int,
) -> Packed:
    """Pack declared outputs through a one-off helper container running as 10001:<gid>."""
    expressions = [output_pattern(pattern) for pattern in patterns]
    packed = Packed()

    def skip(relative: str, reason: str) -> None:
        if len(packed.skipped) < _MAX_SKIPPED_LISTED:
            packed.skipped.append(f"{relative}: {reason}")

    list_script = (
        "cd /workspace && { "
        "find . -mindepth 1 -type f | sed 's|^\\./|F:|'; "
        "find . -mindepth 1 -type l | sed 's|^\\./|L:|'; "
        "}"
    )
    total = 0
    proc: Optional[subprocess.Popen] = None
    try:
        listed = subprocess.run(
            [*docker, *ex.outputs_pack_argv(spec, list_helper, list_script)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
            timeout=_OUTPUTS_HELPER_TIMEOUT,
        )
        if listed.returncode != 0:
            raise OSError(listed.stderr.strip() or f"find exited {listed.returncode}")
        wanted: List[str] = []
        for line in listed.stdout.splitlines():
            kind, _, rel = line.partition(":")
            if not rel or not any(expression.fullmatch(rel) for expression in expressions):
                continue
            if kind == "L":
                skip(rel, "is a link")
            elif kind == "F":
                if "\n" in rel or "\r" in rel:
                    skip(rel, "unsupported file name")
                else:
                    wanted.append(rel)
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as zipped, \
                tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive:
            if wanted:
                tar_script = (
                    "if tar --help 2>&1 | grep -q -- --format; then fmt=--format=posix; else fmt=; fi; "
                    "exec tar $fmt -C /workspace -cf - -T -"
                )
                proc = subprocess.Popen(
                    [*docker, *ex.outputs_pack_argv(spec, tar_helper, tar_script, interactive=True)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                payload = ("\n".join(wanted) + "\n").encode("utf-8")
                def feed() -> None:
                    try:
                        assert proc is not None and proc.stdin is not None
                        proc.stdin.write(payload)
                        proc.stdin.close()
                    except OSError:
                        pass
                feeder = threading.Thread(target=feed, daemon=True)
                feeder.start()
                assert proc.stdout is not None
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tar_in:
                    for member in tar_in:
                        if not member.isreg():
                            skip(member.name, "not a regular file")
                            continue
                        total += member.size
                        if total > max_bytes:
                            raise SnapshotTooLarge(f"the declared outputs are larger than {max_bytes} bytes")
                        extracted = tar_in.extractfile(member)
                        if extracted is None:
                            skip(member.name, "cannot be opened")
                            continue
                        out_member = tarfile.TarInfo(member.name)
                        out_member.size, out_member.mtime = member.size, member.mtime
                        out_member.mode = member.mode & 0o777
                        archive.addfile(out_member, extracted)
                        packed.files += 1
                feeder.join(timeout=5)
                err_text = proc.stderr.read().decode("utf-8", "replace").strip() if proc.stderr else ""
                if proc.wait(timeout=_OUTPUTS_HELPER_TIMEOUT) != 0:
                    raise OSError(err_text or f"tar exited {proc.returncode}")
        packed.path, packed.size = destination, destination.stat().st_size
    except (OSError, tarfile.TarError, SnapshotTooLarge, RecursionError, ValueError, subprocess.SubprocessError) as error:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        if isinstance(error, SnapshotTooLarge):
            packed.error = str(error)
        elif isinstance(error, RecursionError):
            packed.error = "outputs could not be packed: the run left a tree too deep to walk"
        else:
            packed.error = f"outputs could not be packed: {str(error)[:300]}"
        packed.skipped = []
        packed.files = 0
        try:
            os.unlink(destination)
        except OSError:
            pass
    return packed


# --- runs --------------------------------------------------------------------

class Refused(Exception):
    """A request is refused with an HTTP status and a one-line reason for the client."""

    def __init__(self, status: int, message: str, drain: bool = True, reason: str = ""):
        super().__init__(message)
        self.status = status
        self.message = message
        self.drain = drain      # whether to read some of an unread upload before answering
        self.reason = reason    # a fixed word for the client's code to act on ("reason" in the answer)


@dataclass(frozen=True)
class Request:
    """What a client asked for, already checked against the configuration."""
    command: Sequence[str]
    image: str
    workdir: str
    cpus: float
    memory: str
    timeout: float
    network: str                    # a Docker network name taken from the configuration, or "none"
    caches: Sequence[ex.CacheVolume]
    outputs: Sequence[str]
    detach: bool
    warm: Optional[warmth.WarmRequest] = None       # the build directories to keep, when the repository asks
    env: Sequence[tuple[str, str]] = ()
    services: Sequence[ex.ServiceSpec] = ()


_REQUEST_KEYS = {"command", "image", "workdir", "cpus", "memory", "timeout", "network", "caches", "outputs", "detach",
                 "warm", "env", "services"}
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SVC_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_SVC_KEYS = {"image", "env", "ready", "ready_timeout", "memory", "cpus"}


def check_request(config: Config, raw: object, *, repo: str = "") -> Request:
    """Turn the decoded request object into a Request, or raise Refused.

    Anything not named here is refused, so there is no way to pass a docker
    flag. The image must be on the runner's allowlist; the network is the
    configured one or none; a cache is named by a short word and becomes the
    volume `vrun-cache-<scope>-<word>` (or `vrun-cache-<word>` when unscoped);
    sizes are held to the configured maxima. Warm paths are plain relative
    paths (warm.check); the volume they are kept in is named by the runner,
    from the ticket's client among other things.
    """
    def bad(message: str, status: int = 400) -> Refused:
        return Refused(status, message)

    def amount(name: str, default: float, limit: float) -> float:
        value = raw.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= limit:
            raise bad(f"{name} must be a number above 0 and at most {limit:g} on this runner")
        return value

    if not isinstance(raw, dict):
        raise bad("the run request must be a JSON object")
    unknown = sorted(str(key) for key in set(raw) - _REQUEST_KEYS)
    if unknown:
        raise bad(f"unknown request fields: {', '.join(unknown)[:200]}")
    command = raw.get("command")
    if (not isinstance(command, list) or not command or len(command) > _MAX_COMMAND_WORDS
            or any(not isinstance(word, str) or "\0" in word for word in command) or not command[0]):
        raise bad("command must be a non-empty list of strings")
    image = raw.get("image", config.default_image)
    if not isinstance(image, str) or not image:
        raise bad("the request names no image and this runner has no default")
    if image not in config.images:
        raise bad("that image is not on this runner's allowlist", 403)
    workdir = raw.get("workdir", "")
    if not isinstance(workdir, str):
        raise bad("workdir must be a string")
    memory = raw.get("memory", config.default_memory)
    if not isinstance(memory, str) or not _SIZE.fullmatch(memory) or _size(memory) > _size(config.max_memory):
        raise bad(f"memory must be a size such as 4g, at most {config.max_memory} on this runner")
    network = raw.get("network", "default")
    if network not in ("default", "none"):
        raise bad('network must be "default" or "none"')
    declared = raw.get("caches", {})
    if not isinstance(declared, dict) or len(declared) > config.max_caches:
        raise bad(f"caches must be an object of at most {config.max_caches} names and paths")
    caches = []
    scope_prefix = f"{tickets.cache_scope(repo)}-" if repo else ""
    for name, target in sorted(declared.items()):
        if not _CACHE_NAME.fullmatch(name) or not isinstance(target, str):
            raise bad("a cache needs a short lower-case name and a path")
        caches.append(ex.CacheVolume(ex.CACHE_PREFIX + scope_prefix + name, target))
    outputs = raw.get("outputs", [])
    if not isinstance(outputs, list) or len(outputs) > _MAX_OUTPUT_PATTERNS:
        raise bad(f"outputs must be a list of at most {_MAX_OUTPUT_PATTERNS} paths")
    try:
        for pattern in outputs:
            output_pattern(pattern)
    except ValueError as error:
        raise bad(str(error)) from None
    detach = raw.get("detach", False)
    if not isinstance(detach, bool):
        raise bad("detach must be true or false")
    kept = None
    if "warm" in raw:
        try:
            kept = warmth.check(raw["warm"])
        except ValueError as error:
            raise bad(str(error)) from None

    def check_env(obj, label):
        if not isinstance(obj, dict) or len(obj) > 32:
            raise bad(f"{label} must be an object of at most 32 environment variables")
        items = []
        for k, v in sorted(obj.items()):
            if not isinstance(k, str) or not _ENV_NAME.fullmatch(k):
                raise bad(f"{label}: invalid environment variable name {k!r}")
            if not isinstance(v, str) or "\0" in v or len(v) > 1024:
                raise bad(f"{label}.{k} must be a string of at most 1024 characters")
            items.append((k, v))
        return tuple(items)

    run_env = check_env(raw.get("env", {}), "env")
    raw_services = raw.get("services", {})
    if not isinstance(raw_services, dict) or len(raw_services) > 4:
        raise bad("services must be an object of at most 4 side services")
    allowed_svc_images = set(config.service_images) | set(config.images)
    services = []
    for svc_name, svc_raw in sorted(raw_services.items()):
        if not isinstance(svc_name, str) or not _SVC_NAME.fullmatch(svc_name):
            raise bad(f"invalid service name {svc_name!r}")
        if not isinstance(svc_raw, dict):
            raise bad(f"services.{svc_name} must be an object")
        extra_svc = sorted(str(k) for k in set(svc_raw) - _SVC_KEYS)
        if extra_svc:
            raise bad(f"services.{svc_name} has unknown fields: {', '.join(extra_svc)[:100]}")
        svc_image = svc_raw.get("image")
        if not isinstance(svc_image, str) or not svc_image:
            raise bad(f"services.{svc_name}.image must be a non-empty string")
        if svc_image not in allowed_svc_images:
            raise bad(f"service image {svc_image!r} is not on this runner's allowlist", 403)
        svc_env = check_env(svc_raw.get("env", {}), f"services.{svc_name}.env")
        svc_ready = svc_raw.get("ready", ())
        if svc_ready:
            if (not isinstance(svc_ready, list) or len(svc_ready) > 32
                    or any(not isinstance(w, str) or "\0" in w or not w for w in svc_ready)):
                raise bad(f"services.{svc_name}.ready must be a non-empty list of strings")
            svc_ready = tuple(svc_ready)
        else:
            svc_ready = ()
        rt = svc_raw.get("ready_timeout", 60.0)
        if isinstance(rt, bool) or not isinstance(rt, (int, float)) or not 0 < rt <= 180:
            raise bad(f"services.{svc_name}.ready_timeout must be between 1 and 180")
        svc_mem = svc_raw.get("memory", "1g")
        if not isinstance(svc_mem, str) or not _SIZE.fullmatch(svc_mem) or _size(svc_mem) > _size(config.max_memory):
            raise bad(f"services.{svc_name}.memory must be a size at most {config.max_memory}")
        svc_cpus = svc_raw.get("cpus", 1.0)
        if isinstance(svc_cpus, bool) or not isinstance(svc_cpus, (int, float)) or not 0 < svc_cpus <= config.cpu_limit:
            raise bad(f"services.{svc_name}.cpus must be above 0 and at most {config.cpu_limit:g}")
        services.append(ex.ServiceSpec(
            name=svc_name, image=svc_image, env=svc_env, ready=svc_ready,
            ready_timeout=float(rt), memory=svc_mem, cpus=float(svc_cpus),
        ))
    return Request(
        command=command, image=image, workdir=workdir,
        cpus=amount("cpus", min(config.default_cpus, config.cpu_limit), config.cpu_limit),
        memory=memory, timeout=amount("timeout", min(config.default_timeout, config.max_timeout), config.max_timeout),
        network=config.docker_network if network == "default" else "none",
        caches=caches, outputs=outputs, detach=detach, warm=kept,
        env=run_env, services=tuple(services))


def _public_error(error: Exception) -> str:
    """What a client is told of a runner failure: what failed, not Docker's message."""
    text = str(error)
    summary = text.partition(": ")[0][:200] if isinstance(error, ex.RunnerError) else text[:300]
    lowered = text.lower()
    if isinstance(error, ex.RunnerError) and any(
            sign in lowered for sign in ("no such image", "unable to find image", "pull access denied", "manifest unknown")):
        summary += " (the image is not available on this host)"
    return summary


class Record:
    """One run as the data port knows it, from the accepted request until it is forgotten."""

    def __init__(self, run_id: str, client: str, request: Request):
        self.run_id = run_id
        self.client = client
        self.request = request
        self.state = "starting"             # starting, running, finished or failed
        self.run: Optional[ex.Run] = None
        self.exit_status: Optional[int] = None
        self.outcome: Optional[str] = None
        self.error = ""                     # why the runner failed, when state is failed
        self.clean: Optional[bool] = None   # whether everything the run created was removed
        self.outputs: Optional[Packed] = None
        # For a request with warm paths: what became of the tree's slot (warm.Slots), and the
        # snapshot's files as unpacked, which the slot's record is made from.
        self.warm: Optional[dict] = None
        self.files: list = []
        self.tail = bytearray()
        self.finished_at: Optional[float] = None
        self.accepted_at = time.monotonic()         # when the runner took the request
        self.executed_at: Optional[float] = None    # when the command was started, if it ever was
        self.done = threading.Event()
        self.cancelled = threading.Event()

    def cancel(self) -> None:
        self.cancelled.set()
        run = self.run
        if run is not None:
            run.cancel()

    def keep_tail(self, chunk: bytes) -> None:
        self.tail += chunk
        if len(self.tail) > _TAIL_BYTES:
            del self.tail[:len(self.tail) - _TAIL_BYTES]

    def describe(self, tail: bool = False) -> dict:
        found = {"run_id": self.run_id, "state": self.state, "detached": self.request.detach,
                 "exit_status": self.exit_status, "outcome": self.outcome, "error": self.error,
                 "clean": self.clean, "outputs": self.outputs.describe() if self.outputs else None}
        if self.request.warm is not None:
            found["warm"] = self.warm
        if self.state == "failed":
            found["code"] = RUNNER_FAILED
        if tail:
            found["output_tail"] = bytes(self.tail).decode("utf-8", "replace")
        return found


class Service:
    """The runs of one runner: which exist, how many may run, and what they leave to fetch."""

    def __init__(self, config: Config, *, docker: Sequence[str] = ex.DOCKER):
        self.config = config
        self.docker = list(docker)
        self.work_root = Path(config.work_root).resolve()
        self.work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # One runner per work root, held for the life of this Service. Everything below takes
        # the work root for its own: the outputs are cleared here, and the sweeper removes every
        # run directory and every container of this work root that is not in this table.
        self._root_lock: Optional[int] = os.open(self.work_root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(self._root_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(self._root_lock)
            if error.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise ConfigError(f"another runner is using the work root {self.work_root}; "
                                  "each runner needs a work root of its own") from None
            # Not held by anyone: this file system gives no such lock (some network mounts).
            raise ConfigError(f"the work root {self.work_root} cannot be locked ({error.strerror}); "
                              "it must be on a local file system") from None
        self.started_at = time.time()
        self.outputs_dir = self.work_root / "outputs"
        self.outputs_dir.mkdir(mode=0o700, exist_ok=True)
        self._journal = self.work_root / "started.log"
        self._lock = threading.Lock()
        self._records: Dict[str, Record] = {}
        self._active = 0
        self._stopping = False
        self._sweeping: set = set()     # run ids whose leftovers the sweeper is removing now
        self.caches = caching.Caches(self.work_root, docker=self.docker, allowed_images=config.images,
                                     budget_bytes=config.warm_budget_bytes)
        self.slots = warmth.Slots(self.work_root, docker=self.docker, max_slots=config.warm_max_slots,
                                  max_slot_bytes=config.warm_max_slot_bytes, budget_bytes=config.warm_budget_bytes,
                                  max_total_slots=config.warm_max_total_slots,
                                  other_bytes=self.caches.total_bytes)
        from .prune import ImageUsage
        self.images = ImageUsage(self.work_root, docker=self.docker, allowed_images=config.images,
                                 active_images=self.active_images)
        # The directory Docker keeps its volumes under, once `find_docker_root` has found it.
        self.docker_root: Optional[Path] = None
        # Run ids a ticket has started, until that ticket expires. Kept on disk
        # too, so a restart does not let a still-valid ticket start a run again.
        self._started: Dict[str, int] = {}
        # Told of every run that ends, started or not (control.py reports them to the controller).
        # Called before the run stops counting as live, and must not block.
        self.listener: Optional[Callable[[Record], None]] = None
        # Called, at the start of a run, when the work root's disk is short (prune.py asks for a
        # pruning pass). Must not block: the run does not wait for it.
        self.disk_short: Optional[Callable[[], None]] = None
        # On a run refused as busy: control.py tells the controller at once. Must not block.
        self.busy_noticed: Optional[Callable[[], None]] = None
        self.updating = ""          # why no run is taken while the runner updates itself (update.py)
        self._load_journal()
        self._clear_outputs()       # no record survives a restart, so nothing can fetch these
        self._stop = threading.Event()
        self._janitor = threading.Thread(target=self._prune_forever, name="vapula-runner-prune", daemon=True)
        self._janitor.start()

    # - tickets and the one start per run id

    def ticket(self, text: str, run_id: str) -> tickets.Ticket:
        return tickets.verify(self.config.ticket_secret, text, run_id,
                              max_lifetime=self.config.ticket_max_lifetime)

    def _load_journal(self) -> None:
        now = time.time()
        try:
            lines = self._journal.read_text().splitlines()
        except OSError:
            lines = []
        for line in lines:
            run_id, _, expires = line.partition(" ")
            if ex._RUN_ID.fullmatch(run_id) and expires.isdigit() and int(expires) > now:
                self._started[run_id] = int(expires)
        self._write_journal()

    def _write_journal(self) -> None:
        scratch = self._journal.with_suffix(".new")
        descriptor = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.writelines(f"{run_id} {expires}\n" for run_id, expires in sorted(self._started.items()))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(scratch, self._journal)

    def _clear_outputs(self) -> None:
        for path in self.outputs_dir.iterdir():
            try:
                path.unlink()
            except OSError as error:
                log.warning("cannot remove %s: %s", path, error.strerror)

    # - other work on this host

    def busy_elsewhere(self) -> str:
        """Why no new run is taken now: the runner updating itself, or a lock file of `busy_locks` held
        by another process; else "". Asked before every heartbeat and run; holds no lock on return."""
        return self.updating or (busy.reason(self.config.busy_locks) if self.config.busy_locks else "")

    def refuse_if_busy(self) -> None:
        """Refuse a new run (503, reason BUSY_REASON) while the host is busy elsewhere."""
        why = self.busy_elsewhere()
        if not why:
            return
        noticed = self.busy_noticed
        if noticed is not None:
            try:
                noticed()
            except Exception:
                log.exception("telling the control loop that the host is busy failed")
        raise Refused(503, f"this host is busy with other work and takes no new run now: {why}",
                      reason=BUSY_REASON)

    # - the life of a run

    def reserve(self, found: tickets.Ticket, request: Request) -> Record:
        """Take one of the runner's run slots for a new run, or raise Refused."""
        with self._lock:
            if found.run_id in self._records or found.run_id in self._started:
                raise Refused(409, "this run id has already been used on this runner")
            if found.run_id in self._sweeping:
                raise Refused(409, "what an earlier run of this id left is being removed from this runner")
            if self._stopping or self.updating:     # checked under the lock: Control._consider_update
                raise Refused(503, self.updating or "the runner is stopping", reason=BUSY_REASON if self.updating else "")
            if self._active >= self.config.max_runs:
                raise Refused(503, f"the runner is at its limit of {self.config.max_runs} runs")
            record = Record(found.run_id, found.client, request)
            self._records[found.run_id] = record
            self._active += 1
            return record

    def active_images(self) -> set[str]:
        """Images currently used by active (unfinished) runs on this Service."""
        with self._lock:
            images = set()
            for rec in self._records.values():
                if not rec.done.is_set():
                    images.add(rec.request.image)
                    for svc in rec.request.services:
                        images.add(svc.image)
            return images

    def prepare(self, record: Record, expires: int) -> ex.RunSpec:
        """Make the run's directory and record that its ticket has started a run."""
        request = record.request
        self.images.record(request.image)
        for svc in request.services:
            self.images.record(svc.image)
        try:
            workspace = ex.create_run_dir(self.work_root, record.run_id, request.image)
        except FileExistsError:
            raise Refused(409, "a directory for this run id is already on this runner") from None
        spec = ex.RunSpec(run_id=record.run_id, workspace=workspace, image=request.image,
                          command=list(request.command), workdir=request.workdir, cpus=request.cpus,
                          memory=request.memory, timeout=request.timeout, network=request.network,
                          caches=list(request.caches), pids_limit=self.config.pids_limit,
                          env=tuple(request.env), services=tuple(request.services))
        record.run = ex.Run(spec, docker=self.docker)
        if record.cancelled.is_set():
            record.run.cancel()
        # Everything but the working directory can be judged before the upload is read.
        ex.validate(replace(spec, workdir=""))
        with self._lock:
            self._started[record.run_id] = expires
            with open(self._journal, "a") as handle:
                handle.write(f"{record.run_id} {expires}\n")
                handle.flush()
                os.fsync(handle.fileno())
        return spec

    def _ended(self, record: Record) -> None:
        listener = self.listener
        if listener is not None:
            try:
                listener(record)
            except Exception:       # a run's end never depends on who listens to it
                log.exception("run %s: its end could not be noted", record.run_id)

    def live_run_ids(self) -> List[str]:
        """The runs this runner holds that have not ended, oldest first."""
        with self._lock:
            return [record.run_id for record in self._records.values() if not record.done.is_set()]

    def own_containers(self) -> List[tuple]:
        """(run id, the cores it may use, its container's id) of every run whose command is
        running now: what cores.py takes off the host's CPU use, since it is not other work."""
        with self._lock:
            records = [record for record in self._records.values() if not record.done.is_set()]
        found = []
        for record in records:
            container = record.run.container_id if record.run is not None else None
            if container:
                found.append((record.run_id, record.request.cpus, container))
        return found

    # - the sweeper's view of the table (sweep.py)

    def sweep_claim(self, run_id: str) -> Optional[str]:
        """Take *run_id* for the sweeper, or None when its container and directory are not the
        sweeper's to touch: the run is live here (from its accepted request until its own
        clean-up is over), the runner is stopping, or the id is already being swept.

        Otherwise "ended" (a run of this process that is over) or "unknown" (no run of this
        process: what a crash left). Until `sweep_release`, no run of this id is accepted, so
        nothing can create the container or the directory while they are being removed. The
        table and its lock are the only truth about what is live; a listing of Docker or of the
        work root is always older than this answer.
        """
        with self._lock:
            if self._stopping or run_id in self._sweeping:
                return None
            record = self._records.get(run_id)
            if record is not None and not record.done.is_set():
                return None
            self._sweeping.add(run_id)
            return "unknown" if record is None else "ended"

    def sweep_release(self, run_id: str) -> None:
        with self._lock:
            self._sweeping.discard(run_id)

    def cancel_run(self, run_id: str) -> bool:
        """Cancel a run on the controller's word. False, and nothing done, for a run this runner
        does not know or that has ended."""
        with self._lock:
            record = self._records.get(run_id)
        if record is None or record.done.is_set():
            return False
        record.cancel()
        return True

    def abandon(self, record: Record, reason: str = "") -> None:
        """Give up a run that never started: delete its directory and free its slot."""
        record.error = reason or "the run was not started"
        try:
            if record.run is not None:
                record.run.close()
        except ex.CleanupError as error:
            log.error("run %s: %s", record.run_id, error)
        except Exception:
            log.exception("run %s: its directory could not be removed", record.run_id)
        finally:
            # Whatever the clean-up did, the slot is free and the record gone.
            record.finished_at = time.monotonic()
            self._ended(record)
            with self._lock:
                self._records.pop(record.run_id, None)
                self._active -= 1
            record.done.set()

    def execute(self, record: Record, emit: Optional[Callable[[bytes], None]] = None) -> None:
        """Run the command, pack its outputs and remove everything else it created."""
        run, request = record.run, record.request
        log.info("run %s client %s: starting image=%s cpus=%g memory=%s network=%s detached=%s",
                 record.run_id, record.client, request.image, request.cpus, request.memory, request.network,
                 request.detach)
        lease = None
        short = self._check_disk()
        cache_volumes = [c.volume for c in request.caches]
        self.caches.hold(cache_volumes)
        ran_container = False
        try:
            with run:
                record.executed_at = time.monotonic()
                record.state = "running"
                if request.warm is not None and short:
                    log.info("run %s: runs cold: %s", record.run_id, _DISK_SHORT)
                    record.warm = {"state": "cold", "kept": False, "bytes": None, "reason": _DISK_SHORT}
                elif request.warm is not None and not record.cancelled.is_set():
                    lease, record.warm = self._acquire_slot(record)
                    if lease is not None:
                        run.spec = replace(run.spec, warm=lease.mounts)
                watchdog_stop = threading.Event()
                watchdog: Optional[threading.Thread] = None
                exceeded_reason: List[str] = []
                if lease is not None:
                    def over_cap(size: int) -> None:
                        exceeded_reason.append(
                            f"the warm slot passed the {self.slots.max_slot_bytes}-byte limit ({size} bytes)")
                        run.cancel()
                    watchdog = threading.Thread(
                        target=self.slots.watch, args=(lease, watchdog_stop, over_cap),
                        name=f"vapula-warm-watch-{record.run_id}", daemon=True,
                    )
                    watchdog.start()
                try:
                    ran_container = True
                    for chunk in run.output():
                        record.keep_tail(chunk)
                        if emit is not None:
                            emit(chunk)
                finally:
                    watchdog_stop.set()
                    if watchdog is not None:
                        watchdog.join(timeout=5)
                if exceeded_reason:
                    record.error = exceeded_reason[0]
                record.exit_status, record.outcome = run.exit_status, run.outcome
                # While the workspace is still there. A cancelled run has nobody to fetch them.
                if request.outputs and run.outcome != ex.CANCELLED:
                    if type(run) is ex.Run:
                        record.outputs = pack_outputs_in_container(
                            run.spec, self.docker, run._helper("out1"), run._helper("out2"),
                            request.outputs, self.outputs_dir / f"{record.run_id}.tar.gz",
                            max_bytes=self.config.max_outputs_bytes)
                    else:
                        record.outputs = pack_outputs(
                            Path(run.spec.workspace), request.outputs,
                            self.outputs_dir / f"{record.run_id}.tar.gz",
                            max_bytes=self.config.max_outputs_bytes)
        except ex.CleanupError as error:
            log.error("run %s: %s", record.run_id, error)
        except (ex.RunnerError, ex.SpecError) as error:
            # Docker's own words name paths on this host: they go to the log, a summary to the client.
            log.error("run %s: %s", record.run_id, error)
            record.error = _public_error(error)
        except Exception:       # the client must still be told, and the slot freed
            log.exception("run %s: unexpected failure", record.run_id)
            record.error = "the runner failed unexpectedly"
        finally:
            self.caches.release(cache_volumes, run.spec.image, used=ran_container)
            if lease is not None:
                # After the run's own clean-up, so that its container no longer holds the volume.
                # A slot is kept only from a command that ended by itself: what a killed build
                # left may be half-written and look finished to the next one.
                ended = run.outcome == ex.EXITED and not record.error and not run.cleanup_errors
                record.warm = self.slots.release(lease, ended, "" if ended else
                                                 "the run did not end by itself, so what it built is not kept")
            # Clean means it was looked at: no reported leftover, and the directory really gone.
            record.clean = not run.cleanup_errors and not os.path.lexists(Path(run.spec.workspace).parent)
            if record.error or record.exit_status is None:
                record.error = record.error or "the run did not finish"
                self.discard_outputs(record)
            record.finished_at = time.monotonic()
            record.state = "failed" if record.error else "finished"
            self._ended(record)
            with self._lock:
                self._active -= 1
            record.done.set()
            log.info("run %s client %s: %s exit=%s outcome=%s clean=%s%s", record.run_id, record.client,
                     record.state, record.exit_status, record.outcome, record.clean,
                     f" error={record.error!r}" if record.error else "")

    def find_docker_root(self) -> Optional[Path]:
        """Ask Docker, once at start-up, where it keeps its data: the warm slots are volumes
        there, and that may be another disk than the work root's. One bounded call. None (and
        the work root's disk stands in) when Docker does not say, or names no directory of
        this machine whose free space can be read. Never raises."""
        try:
            done = ex._docker_call(self.docker, ["info", "--format", "{{.DockerRootDir}}"], _DOCKER_ROOT_TIMEOUT)
            said = done.stdout.strip() if done.returncode == 0 else ""
            if said and "\n" not in said and len(said) < 4096 and os.path.isabs(said) and os.path.isdir(said):
                shutil.disk_usage(said)
                self.docker_root = Path(said)
        except Exception as error:
            log.warning("Docker did not say where it keeps its data (%s)", type(error).__name__)
        if self.docker_root is None:
            log.info("free space for warm slots is read under the work root: Docker named no local directory")
        return self.docker_root

    def _check_disk(self) -> bool:
        """Ask for a pruning pass when the disk the work root is on, or the one Docker keeps
        its volumes on, is short. Whether the second is short (the first stands in when it is
        not known): a run then gets no warm slot, because nothing bounds what a run writes to
        a slot while it runs. The run goes on at once, whatever this finds and whatever the
        pass then does."""
        least = self.config.prune_min_free_bytes
        if least <= 0:
            return False
        short = []
        for place in (self.work_root, self.docker_root or self.work_root):
            try:
                short.append(shutil.disk_usage(place).free < least)
            except Exception:       # a run never fails, or waits, or loses its slot for this
                log.warning("the free space under %s could not be read", place)
                short.append(False)
        if any(short) and self.disk_short is not None:
            try:
                self.disk_short()
            except Exception:
                log.warning("the pruner could not be asked for a pass")
        return short[1]

    def _acquire_slot(self, record: Record) -> tuple:
        """The warm slot of the run's tree, if it can be had: (lease or None, what to tell the client)."""
        spec = record.run.spec
        try:
            return self.slots.acquire(record.run_id, record.client, spec.image, Path(spec.workspace),
                                      record.request.warm, record.files, spec.create_timeout,
                                      record.cancelled)
        except Exception:       # a slot is an optimisation: without one the run is cold, never failed
            log.exception("run %s: its warm slot could not be had", record.run_id)
            return None, {"state": "cold", "kept": False, "bytes": None, "reason": "the slot could not be had"}
        finally:
            record.files = []

    def find(self, found: tickets.Ticket) -> Record:
        with self._lock:
            record = self._records.get(found.run_id)
        if record is None:
            raise Refused(404, "this runner has no such run")
        if record.client != found.client:
            raise Refused(403, "this run belongs to another client")
        return record

    def discard_outputs(self, record: Record) -> None:
        packed = record.outputs
        if packed is not None and packed.path is not None:
            path, packed.path = packed.path, None
            try:
                os.unlink(path)
            except OSError:
                pass

    # - forgetting

    def prune(self) -> None:
        """Forget finished runs kept long enough, with their outputs, and expired tickets' run ids."""
        now, wall = time.monotonic(), time.time()
        with self._lock:
            old = [record for record in self._records.values() if record.finished_at is not None
                   and now - record.finished_at >= self.config.retain_seconds]
            for record in old:
                del self._records[record.run_id]
            expired = [run_id for run_id, expires in self._started.items() if expires <= wall]
            for run_id in expired:
                del self._started[run_id]
            if expired:
                self._write_journal()
        for record in old:
            self.discard_outputs(record)

    def _prune_forever(self) -> None:
        while not self._stop.wait(min(30.0, max(1.0, self.config.retain_seconds / 4))):
            try:
                self.prune()
            except Exception:
                log.exception("pruning failed")

    def stop(self, wait: float = 120) -> None:
        """Cancel every run, wait for each to clean up, and delete what was kept to fetch."""
        self._stop.set()
        with self._lock:
            self._stopping = True
            records = list(self._records.values())
        for record in records:
            record.cancel()
        deadline = time.monotonic() + wait
        stopped = True
        for record in records:
            if not record.done.wait(max(0.0, deadline - time.monotonic())):
                log.error("run %s did not stop in time", record.run_id)
                stopped = False
        for record in records:
            self.discard_outputs(record)
        if not stopped:
            # A run is still cleaning up in this process. The work root stays this runner's until
            # the process ends, so that no other runner sweeps under it.
            return
        with self._lock:
            held, self._root_lock = self._root_lock, None
        if held is not None:
            os.close(held)      # the work root is free for the next runner


# --- the HTTP side -----------------------------------------------------------

class _Body:
    """The request body: at most the declared length, with an idle and a total time limit."""

    def __init__(self, handler: "Handler", cancelled: Optional[threading.Event] = None):
        config = handler.server.service.config
        self._handler = handler
        self._file = handler.rfile
        self._deadline = time.monotonic() + config.upload_timeout
        self._cancelled = cancelled
        handler.connection.settimeout(config.body_idle_timeout)

    def read(self, size: int = 65536) -> bytes:
        left = self._handler.unread
        if left <= 0:
            return b""
        if time.monotonic() > self._deadline:
            raise UploadError("the upload took too long")
        if self._cancelled is not None and self._cancelled.is_set():
            raise UploadError("the run was cancelled during the upload")
        try:
            data = self._file.read1(min(size, left))
        except OSError:
            raise UploadError("the upload stalled or the connection failed") from None
        if not data:
            raise UploadError("the client closed the connection during the upload")
        self._handler.unread -= len(data)
        return data


class _Stream:
    """Writes frames to an attached client and notices when it has gone."""

    def __init__(self, connection: socket.socket, keepalive: float, lost: Callable[[], None],
                 unanswered: float = 60):
        self._connection = connection
        # A peer that vanished without closing acknowledges nothing: fail the connection
        # after *unanswered* seconds of that, not after the kernel's many retries (Linux).
        if hasattr(socket, "TCP_USER_TIMEOUT"):
            try:
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, max(1, int(unanswered * 1000)))
            except OSError:
                pass
        self._keepalive = keepalive
        self._lost = lost
        self._lock = threading.Lock()
        self._alive = True
        self._last = time.monotonic()
        self._finished = threading.Event()
        self._watcher = threading.Thread(target=self._watch, name="vapula-runner-watch", daemon=True)
        self._watcher.start()

    def send(self, kind: bytes, payload: bytes = b"", last: bool = False) -> bool:
        """Write one frame. After the *last* one nothing more is written, not even a keep-alive."""
        with self._lock:
            if not self._alive:
                return False
            try:
                self._connection.sendall(_FRAME.pack(kind, len(payload)) + payload)
                self._last = time.monotonic()
                self._alive = not last
                return True
            except (OSError, ValueError):
                self._alive = False
        self._lost()
        return False

    def output(self, chunk: bytes) -> None:
        self.send(FRAME_OUTPUT, chunk)

    def _gone(self) -> bool:
        """Whether the client closed its side. It sends nothing after the snapshot, so any
        byte or end-of-file here is the client leaving."""
        try:
            readable, _, _ = select.select([self._connection], [], [], 0.2)
            if not readable:
                return False
            self._connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
            return True
        except (BlockingIOError, InterruptedError):
            return False
        except (OSError, ValueError):
            return True

    def _watch(self) -> None:
        while not self._finished.is_set():
            if self._gone():
                with self._lock:
                    self._alive = False
                self._lost()
                return
            if time.monotonic() - self._last >= self._keepalive:
                self.send(FRAME_KEEPALIVE)

    def finish(self) -> None:
        self._finished.set()
        self._watcher.join()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "vapula-runner"
    sys_version = ""
    timeout = None                      # set per phase below
    disable_nagle_algorithm = True      # output frames are small and should not wait

    def setup(self) -> None:
        super().setup()
        config = self.server.service.config
        self.connection.settimeout(config.header_timeout)
        # The socket timeout is per read; this bounds the request line and headers as a whole.
        self._header_timer = threading.Timer(config.header_timeout, self._abort)
        self._header_timer.daemon = True
        self._header_timer.start()

    def _abort(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def parse_request(self) -> bool:
        try:
            return super().parse_request()
        finally:
            self._header_timer.cancel()

    def finish(self) -> None:
        self._header_timer.cancel()
        try:
            super().finish()
        except OSError:
            pass

    # Headers are never logged, and of the request line only the method and the path
    # before any "?": a ticket belongs in a header, but a client may get that wrong.
    def log_request(self, code="-", size="-") -> None:
        path = (getattr(self, "path", "") or "").partition("?")[0][:200].translate(_LOG_SAFE)
        log.info("%s %s %s -> %s", self.client_address[0], (self.command or "-")[:16].translate(_LOG_SAFE), path,
                 getattr(code, "value", code))

    def log_error(self, format, *args) -> None:
        log.info("%s request refused", self.client_address[0])

    def log_message(self, format, *args) -> None:
        pass

    # - answers

    def _json(self, status: int, payload: dict, extra: Sequence[tuple] = ()) -> None:
        body = (json.dumps(payload) + "\n").encode()
        self.close_connection = True
        try:
            self.connection.settimeout(self.server.service.config.send_timeout)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            for name, value in extra:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def _refuse(self, status: int, message: str, extra: Sequence[tuple] = (), drain: bool = True,
                reason: str = "") -> None:
        """Answer a refusal. Some of an unread upload is read first, or the client,
        still writing, would see a reset connection instead of the reason.

        A sender without a ticket, or asking for a path that does not exist,
        gets a quarter of a second of that and no more: enough to take in a
        small upload that has already arrived, too little to hold a connection.
        """
        left = self.unread
        if left and drain:
            quick = status in (401, 404)
            self.connection.settimeout(0.1 if quick else 2)
            left = min(left, _DRAIN_LIMIT)
            deadline = time.monotonic() + (_QUICK_DRAIN_SECONDS if quick else _DRAIN_SECONDS)
            try:
                while left > 0 and time.monotonic() < deadline:
                    data = self.rfile.read1(min(65536, left))
                    if not data:
                        break
                    left -= len(data)
            except OSError:
                pass
        self._json(status, {"error": message, **({"reason": reason} if reason else {})}, extra)

    def _length(self, quiet: bool = False) -> int:
        text = self.headers.get("Content-Length", "")
        if text.isascii() and text.isdigit() and len(text) < 20:
            return int(text)
        if quiet or (not text and self.command == "GET"):
            return 0
        raise Refused(411 if not text else 400, "the request needs a Content-Length")

    # - routes

    def do_GET(self) -> None:
        self._route()

    def do_POST(self) -> None:
        self._route()

    def _route(self) -> None:
        self.close_connection = True
        self.unread = self._length(quiet=True)      # bytes of the request body not read yet
        service: Service = self.server.service
        try:
            route = _ROUTE.fullmatch(self.path)
            if route is None:
                raise Refused(404, "no such path")
            run_id, action = route.groups()
            scheme, _, text = self.headers.get("Authorization", "").partition(" ")
            if scheme != TICKET_SCHEME or not text:
                raise Refused(401, "a ticket is required")
            try:
                found = service.ticket(text.strip(), run_id)
            except tickets.TicketError as error:
                log.warning("%s run %s: ticket refused (%s)", self.client_address[0], run_id, error.reason)
                raise Refused(401, str(error)) from None
            if self.command == "POST" and action is None:
                self._start(service, found)
            elif self.command == "POST" and action == "/cancel":
                record = service.find(found)
                record.cancel()
                log.info("run %s client %s: cancel requested", record.run_id, record.client)
                self._json(202, record.describe())
            elif self.command == "GET" and action is None:
                self._json(200, service.find(found).describe(tail=True))
            elif self.command == "GET" and action == "/outputs":
                self._outputs(service, service.find(found))
            else:
                raise Refused(405, "that method is not used on this path")
        except Refused as refusal:
            extra = [("WWW-Authenticate", TICKET_SCHEME)] if refusal.status == 401 else []
            if refusal.status == 503:
                extra.append(("Retry-After", "5"))
            self._refuse(refusal.status, refusal.message, extra, refusal.drain, refusal.reason)

    def _start(self, service: Service, found: tickets.Ticket) -> None:
        config = service.config
        length = self._length()
        if length > config.max_snapshot_bytes:
            raise Refused(413, f"the snapshot is larger than {config.max_snapshot_bytes} bytes")
        malformed = Refused(400, f"the {RUN_HEADER} header must be base64url of a JSON object")
        try:
            encoded = self.headers.get(RUN_HEADER, "")
            sent = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        except (binascii.Error, ValueError):
            raise malformed from None
        # The ticket was signed for one request. The bytes that arrived are hashed as they
        # are, before anything reads them, so there is no second encoding to disagree with.
        try:
            tickets.check_request(found, sent)
        except tickets.TicketError as error:
            log.warning("%s run %s client %s: request refused (%s)", self.client_address[0], found.run_id,
                        found.client, error.reason)
            raise Refused(403, str(error)) from None
        try:
            raw = json.loads(sent.decode("utf-8"))
        except (ValueError, RecursionError):      # RecursionError: JSON nested too deep
            raise malformed from None
        request = check_request(config, raw, repo=found.repo)
        # Only now, for a request that would otherwise start: what this host is doing is told to
        # nobody without a ticket. Nothing has been reserved or written yet.
        service.refuse_if_busy()
        record = service.reserve(found, request)
        try:
            spec = service.prepare(record, found.expires)
            body = _Body(self, record.cancelled)
            members = unpack_snapshot(body, Path(spec.workspace), max_unpacked_bytes=config.max_unpacked_bytes,
                                      max_members=config.max_members,
                                      files=record.files if request.warm is not None else None)
            ex.validate(spec)
            if request.warm is not None:
                warmth.mount_points(Path(spec.workspace), request.warm.paths, spec.workdir)
        except Exception as error:
            if isinstance(error, Refused):
                refusal = error
            elif isinstance(error, UploadError):
                refusal = Refused(408, str(error), drain=False)     # it stalled; more waiting helps nobody
            elif isinstance(error, (SnapshotError, ex.SpecError, warmth.WarmError)):
                refusal = Refused(413 if isinstance(error, SnapshotTooLarge) else 400, str(error))
            else:
                log.exception("run %s: could not be prepared", record.run_id)
                refusal = Refused(500, "the runner could not prepare the run")
            # Whatever went wrong, the directory goes and the slot is freed.
            service.abandon(record, refusal.message)
            if refusal is error:
                raise
            log.warning("run %s client %s: not started: %s", record.run_id, record.client, refusal.message)
            raise refusal from None
        log.info("run %s client %s: snapshot of %d bytes unpacked, %d members",
                 record.run_id, record.client, length, members)
        self.connection.settimeout(config.send_timeout)
        if request.detach:
            threading.Thread(target=service.execute, args=(record,), name=f"vapula-run-{record.run_id}",
                             daemon=True).start()
            self._json(202, record.describe())
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", STREAM_TYPE)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
        except OSError:
            record.cancel()
        stream = _Stream(self.connection, config.keepalive, record.cancel, config.send_timeout)
        try:
            service.execute(record, stream.output)
            # After the last output, the clean-up and the packing: the one final frame.
            stream.send(FRAME_ERROR if record.state == "failed" else FRAME_EXIT,
                        json.dumps(record.describe()).encode(), last=True)
        finally:
            stream.finish()

    def _outputs(self, service: Service, record: Record) -> None:
        if not record.done.is_set():
            raise Refused(409, "the run has not finished")
        packed = record.outputs
        path = packed.path if packed is not None else None
        if path is None:
            raise Refused(404, "this run has no outputs to fetch")
        try:
            content = open(path, "rb")
        except OSError:
            raise Refused(404, "this run has no outputs to fetch") from None
        with content:
            size = os.fstat(content.fileno()).st_size
            self.connection.settimeout(service.config.send_timeout)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                deadline = time.monotonic() + service.config.outputs_timeout
                block = content.read(1 << 16)
                while block:
                    if time.monotonic() > deadline:
                        # send_timeout bounds one block, this the whole download: a reader
                        # that takes a block a minute does not hold the connection for days.
                        log.warning("run %s: outputs download took too long", record.run_id)
                        break
                    following = content.read(1 << 16)
                    if not following:
                        # Deleted before the last block goes out, so that a client that has
                        # read the whole tar finds nothing of the run left on this host.
                        service.discard_outputs(record)
                    self.connection.sendall(block)
                    block = following
            except OSError:
                pass        # broken before the last block: kept, so the client can fetch again


_LOG_SAFE = {code: "?" for code in [*range(32), 127]}


class DataServer(ThreadingHTTPServer):
    """The data port. It listens on the configured address only."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, config: Config, *, docker: Sequence[str] = ex.DOCKER):
        self.address_family = socket.AF_INET6 if ":" in config.host else socket.AF_INET
        self._connections = threading.BoundedSemaphore(config.max_connections)
        self._per_address: Dict[str, int] = {}
        self._per_address_lock = threading.Lock()
        self.service = Service(config, docker=docker)
        try:
            super().__init__((config.host, config.port), Handler)
        except BaseException:
            self.service.stop(0)
            raise

    def server_bind(self) -> None:
        # HTTPServer's own version also looks the host's name up in DNS, which is never used.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def _admit(self, address: str) -> bool:
        """Count a new connection, unless its sender or the runner already has too many."""
        with self._per_address_lock:
            held = self._per_address.get(address, 0)
            if held >= self.service.config.max_connections_per_address:
                return False
            if not self._connections.acquire(blocking=False):
                return False
            self._per_address[address] = held + 1
            return True

    def _release(self, address: str) -> None:
        with self._per_address_lock:
            held = self._per_address.get(address, 1) - 1
            if held > 0:
                self._per_address[address] = held
            else:
                self._per_address.pop(address, None)
        self._connections.release()

    def process_request(self, request, client_address) -> None:
        if not self._admit(client_address[0]):
            self.shutdown_request(request)      # too many connections: no thread is spent on it
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(client_address[0])
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(client_address[0])

    def handle_error(self, request, client_address) -> None:
        log.exception("request from %s failed", client_address[0])

    def close(self) -> None:
        """Stop listening, cancel every run and wait for each to be cleaned up."""
        self.server_close()
        self.service.stop()
