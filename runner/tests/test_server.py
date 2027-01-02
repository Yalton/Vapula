"""The data port: tickets, snapshots, the output stream, outputs, limits and clean-up.

As in test_execute.py, the unit tests drive a stand-in `docker` program and
need no Docker; the tests at the end start real containers from a run image
and skip when it is not present locally. Every server here listens on
127.0.0.1 on a port the system picks.
"""

from __future__ import annotations

import base64
import gzip
import http.client
import io
import json
import logging
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from pathlib import Path

import pytest

from test_execute import FAKE_DOCKER, IMAGE, needs_run_image
from vapula_runner import execute as ex
from vapula_runner import request as rq
from vapula_runner import server as srv
from vapula_runner import ticket

SECRET = "runner-secret-" + "s" * 30
HOME_TMPFS = "rw,exec,nosuid,nodev,size=1g,uid=10001,gid=10001,mode=700"


# --- building snapshots ------------------------------------------------------

def member(name, data=b"", *, mtime=1_600_000_000, mode=0o644, kind=tarfile.REGTYPE, link="", pax=None):
    info = tarfile.TarInfo(name)
    info.type, info.mtime, info.mode, info.linkname = kind, mtime, mode, link
    info.size = len(data) if kind == tarfile.REGTYPE else 0
    if pax:
        info.pax_headers = pax
    return info, data


def directory(name, mtime=1_500_000_000):
    return member(name, kind=tarfile.DIRTYPE, mtime=mtime, mode=0o755)


def symlink(name, target, mtime=1_400_000_000):
    return member(name, kind=tarfile.SYMTYPE, link=target, mtime=mtime)


def hardlink(name, target):
    return member(name, kind=tarfile.LNKTYPE, link=target)


def snapshot(*members) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        for info, data in members:
            archive.addfile(info, io.BytesIO(data))
    return raw.getvalue()


SMALL = snapshot(directory("src"), member("src/a.txt", b"a\n"), member("results/a.xml", b"<a/>", mtime=1_650_000_000.5),
                 member("results/sub/b.txt", b"b"), member("other.txt", b"other"))


def unpack(tmp_path, data: bytes, **limits) -> Path:
    workspace = tmp_path / "workspace"
    shutil.rmtree(workspace, ignore_errors=True)        # each snapshot gets an empty one
    workspace.mkdir()
    limits = {"max_unpacked_bytes": 1 << 20, "max_members": 100, **limits}
    srv.unpack_snapshot(io.BytesIO(data), workspace, **limits)
    return workspace


def refused(tmp_path, data: bytes, **limits) -> str:
    """The reason a snapshot is refused; nothing may be written outside the workspace."""
    (tmp_path / "outside.txt").write_text("outside")
    before = sorted(path.name for path in tmp_path.iterdir()) + ["workspace"]
    with pytest.raises(srv.SnapshotError) as caught:
        unpack(tmp_path, data, **limits)
    assert sorted(set(path.name for path in tmp_path.iterdir()) | {"workspace"}) == sorted(set(before))
    assert (tmp_path / "outside.txt").read_text() == "outside"
    return str(caught.value)


# --- unpacking ---------------------------------------------------------------

def test_unpack_restores_modification_times_of_files_directories_and_links(tmp_path):
    workspace = unpack(tmp_path, snapshot(
        directory("src", mtime=1_500_000_000), member("src/a.txt", b"a", mtime=1_600_000_000.25),
        directory("src/deep", mtime=1_450_000_000), member("src/deep/b.txt", b"b", mtime=1_234_567_890),
        symlink("src/link", "a.txt", mtime=1_400_000_000), member("implied/dir/c.txt", b"c", mtime=1_111_111_111)))
    assert (workspace / "src/a.txt").stat().st_mtime == pytest.approx(1_600_000_000.25, abs=1e-5)
    assert (workspace / "src/deep/b.txt").stat().st_mtime == 1_234_567_890
    assert (workspace / "implied/dir/c.txt").stat().st_mtime == 1_111_111_111
    # Directories are set last, or the files written into them would reset them.
    assert (workspace / "src").stat().st_mtime == 1_500_000_000
    assert (workspace / "src/deep").stat().st_mtime == 1_450_000_000
    assert (workspace / "src/link").lstat().st_mtime == 1_400_000_000
    assert (workspace / "src/link").read_text() == "a"


def test_unpack_keeps_links_that_stay_inside_the_tree(tmp_path):
    workspace = unpack(tmp_path, snapshot(
        member("a/file.txt", b"x"), symlink("a/up", "../b"), directory("b"), symlink("dangling", "nowhere"),
        hardlink("b/same.txt", "a/file.txt"), directory(".")))
    assert os.readlink(workspace / "a/up") == "../b" and os.readlink(workspace / "dangling") == "nowhere"
    assert (workspace / "b/same.txt").stat().st_ino == (workspace / "a/file.txt").stat().st_ino


def test_unpack_allows_deep_in_tree_relative_symlink_without_python310_data_filter(tmp_path, monkeypatch):
    """vap-wqyw: Python 3.10.12's backported tarfile.data_filter falsely rejects valid '../..'
    symlinks; unpack_snapshot enforces containment itself and creates symlinks directly."""
    real_filter = tarfile.data_filter

    def buggy_310_filter(member, dest):
        if member.issym() and ".." in member.linkname:
            raise tarfile.LinkOutsideDestinationError(member, dest)
        return real_filter(member, dest)

    monkeypatch.setattr(tarfile, "data_filter", buggy_310_filter)
    workspace = unpack(tmp_path, snapshot(
        member(".agents/skills/foo/SKILL.md", b"ok"),
        symlink(".claude/skills/foo", "../../.agents/skills/foo"),
    ))
    assert os.readlink(workspace / ".claude/skills/foo") == "../../.agents/skills/foo"
    assert (workspace / ".claude/skills/foo/SKILL.md").read_text() == "ok"


@pytest.mark.parametrize("bad, reason", [
    (member("/etc/evil", b"x"), "absolute"),
    (member("../evil", b"x"), "leaves the tree"),
    (member("a/../../evil", b"x"), "leaves the tree"),
    (directory("../evil"), "leaves the tree"),
    (symlink("link", "/etc"), "absolute"),
    (symlink("link", "../outside.txt"), "outside the tree"),
    (symlink("a/b/link", "../../../outside.txt"), "outside the tree"),
    (symlink("link", ""), "empty"),
    (hardlink("link", "/etc/passwd"), "absolute"),
    (hardlink("link", "../outside.txt"), "leaves the tree"),
    (hardlink("link", "missing.txt"), "does not point at a file"),
    (member("dev", kind=tarfile.CHRTYPE), "special"),
    (member("blk", kind=tarfile.BLKTYPE), "special"),
    (member("fifo", kind=tarfile.FIFOTYPE), "special"),
    (member("cont", kind=tarfile.CONTTYPE), "special"),
])
def test_unpack_refuses_what_could_leave_the_tree_or_is_not_a_file(tmp_path, bad, reason):
    assert reason in refused(tmp_path, snapshot(member("ok.txt", b"ok"), bad))


def test_unpack_never_writes_through_a_link_unpacked_earlier(tmp_path):
    assert "is a link" in refused(tmp_path, snapshot(
        directory("real"), symlink("door", "real"), member("door/x.txt", b"x")))
    assert not (tmp_path / "workspace/real/x.txt").exists()
    # Nor over one: the file would land wherever the link points.
    (tmp_path / "second").mkdir()
    assert "twice" in refused(tmp_path / "second", snapshot(member("t.txt", b"1"), symlink("l", "t.txt"),
                                                            member("l", b"2")))
    assert (tmp_path / "second/workspace/t.txt").read_text() == "1"


def test_unpack_refuses_a_hard_link_to_a_link(tmp_path):
    assert "does not point at a file" in refused(tmp_path, snapshot(
        member("t.txt", b"1"), symlink("l", "t.txt"), hardlink("h", "l")))


def test_unpack_leaves_no_link_that_leaves_the_tree_once_a_later_link_exists(tmp_path):
    # "way/.." is the tree's top while "way" is missing, and its parent once "way" points at ".".
    # Newer Pythons rewrite the target to "." in the extraction filter; older ones keep it, and
    # the check of every link after the unpack refuses the snapshot. Either way nothing leads out.
    data = snapshot(symlink("out", "way/.."), symlink("way", "."), symlink("a/b/c", "../x/../../way/../.."))
    try:
        workspace = unpack(tmp_path, data)
    except srv.SnapshotError as error:
        assert "outside the tree" in str(error)
    else:
        for link in ("out", "way", "a/b/c"):
            assert Path(os.path.realpath(workspace / link)).is_relative_to(workspace), link


def test_unpack_strips_setuid_setgid_and_others_write(tmp_path):
    workspace = unpack(tmp_path, snapshot(member("tool", b"#!/bin/sh\n", mode=0o6777),
                                          member("d/", kind=tarfile.DIRTYPE, mode=0o7777)))
    mode = (workspace / "tool").stat().st_mode
    assert not mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX | 0o022) and mode & 0o100
    assert not (workspace / "d").stat().st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX | 0o002)
    assert (workspace / "tool").stat().st_uid == os.getuid()


def test_unpack_refuses_too_many_members_and_too_many_bytes(tmp_path):
    many = snapshot(*[member(f"f{index}", b"x") for index in range(11)])
    assert "more than 10 members" in refused(tmp_path, many, max_members=10)
    big = snapshot(member("a", b"x" * 600), member("b", b"x" * 600))
    assert "more than this runner accepts" in refused(tmp_path, big, max_unpacked_bytes=1000)
    unpack(tmp_path, big, max_unpacked_bytes=1200)


def test_unpack_refuses_a_decompression_bomb(tmp_path):
    bomb = gzip.compress(bytes(64 << 20))           # 64 MiB of zeros in about 64 kB
    assert len(bomb) < 100_000
    with pytest.raises(srv.SnapshotTooLarge):
        unpack(tmp_path, bomb, max_unpacked_bytes=1 << 20, max_members=10)
    # One member that claims little but whose compressed data is a file of zeros.
    with pytest.raises(srv.SnapshotTooLarge):
        unpack(tmp_path, snapshot(member("zeros", bytes(8 << 20))), max_unpacked_bytes=1 << 20)
    assert not (tmp_path / "workspace/zeros").exists()


def test_unpack_refuses_an_oversized_extended_header_before_reading_it(tmp_path):
    reads = []

    class Counted(io.BytesIO):
        def read(self, size=-1):
            reads.append(size)
            return super().read(size)

    huge = snapshot(member("a.txt", b"a", pax={"comment": "x" * (3 << 20)}))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(srv.SnapshotError, match="extended header"):
        srv.unpack_snapshot(Counted(huge), workspace, max_unpacked_bytes=64 << 20, max_members=10)
    assert list(workspace.iterdir()) == []


def test_unpack_refuses_a_truncated_or_padded_or_wrong_stream(tmp_path):
    good = snapshot(member("a.txt", b"a" * 5000))
    assert "ends before" in refused(tmp_path, good[:-9])
    assert "cannot be unpacked" in refused(tmp_path, good[:-8] + b"\0\0\0\0" + good[-4:])  # the checksum
    assert "after the end" in refused(tmp_path, good + b"more")
    assert "cannot be unpacked" in refused(tmp_path, b"this is not gzip at all")
    plain = io.BytesIO()
    with tarfile.open(fileobj=plain, mode="w") as archive:
        archive.addfile(*[(info, io.BytesIO(data)) for info, data in [member("a.txt", b"a")]][0])
    assert "cannot be unpacked" in refused(tmp_path, plain.getvalue())             # tar without gzip


def test_unpack_refuses_a_path_that_is_too_deep_or_too_long_and_keeps_its_message_short(tmp_path):
    deep = "/".join(["d"] * 1500) + "/f.txt"
    reason = refused(tmp_path, snapshot(member(deep, b"x")))
    assert "deeper than 200 directories" in reason and len(reason) < 400
    assert list((tmp_path / "workspace").iterdir()) == []       # refused before a directory was made
    reason = refused(tmp_path, snapshot(member("a/" + "n" * 250 + "/" + "m" * 250 + "/" * 0 + "x" * 3000, b"x")))
    assert "longer than 3072 bytes" in reason and len(reason) < 400
    reason = refused(tmp_path, snapshot(symlink("link", "/".join(["d"] * 300))))
    assert "deeper than 200" in reason
    unpack(tmp_path, snapshot(member("/".join(["d"] * 199) + "/f.txt", b"x")), max_members=300)
    for bad in (member("../" + "e" * 2000, b"x"), member("t" * 2000, b"1"), symlink("l", "../" + "s" * 2000)):
        assert len(refused(tmp_path, snapshot(member("t" * 2000, b"0"), bad))) < 400


def test_unpack_counts_the_directories_a_path_implies_as_members(tmp_path):
    # Forty members, each down a fresh chain of 150 directories: 6,040 things to create.
    chains = snapshot(*[member(f"p{index}/" + "/".join(["d"] * 150) + "/f", b"x") for index in range(40)])
    assert len(chains) < 20_000
    assert "more than 1000 members" in refused(tmp_path, chains, max_members=1000)
    made = sum(len(directories) + len(files) for _, directories, files in os.walk(tmp_path / "workspace"))
    assert made <= 1000
    workspace = unpack(tmp_path, snapshot(member("a/b/c/f1", b"x"), member("a/b/c/f2", b"x")), max_members=5)
    assert (workspace / "a/b/c/f2").exists()
    assert "more than 4 members" in refused(tmp_path, snapshot(member("a/b/c/f1", b"x"), member("a/b/c/f2", b"x")),
                                            max_members=4)


def test_unpack_refuses_global_headers_and_bounds_extended_headers_in_total(tmp_path):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": "x"}) as archive:
        archive.addfile(*[(info, io.BytesIO(data)) for info, data in [member("a.txt", b"a")]][0])
    assert "global extended header" in refused(tmp_path, raw.getvalue())
    # Each header is under the limit for one; together they are not.
    many = snapshot(*[member(f"f{index}", b"x", pax={"comment": "x" * 900_000}) for index in range(6)])
    assert "extended headers in the snapshot are too large" in refused(tmp_path, many, max_unpacked_bytes=64 << 20)
    unpack(tmp_path, snapshot(*[member(f"f{index}", b"x", pax={"comment": "x" * 900_000}) for index in range(4)]),
           max_unpacked_bytes=64 << 20)


# --- declared outputs --------------------------------------------------------

@pytest.mark.parametrize("pattern, matches, misses", [
    ("TestResults/**", ["TestResults/a.xml", "TestResults/x/y/z.trx"], ["TestResults", "Other/TestResults/a", "aTestResults/b"]),
    ("tests/**/bin", ["tests/bin", "tests/a/b/bin", "tests/a/bin/x.dll"], ["tests/abin", "bin"]),
    ("*.log", ["a.log", ".log"], ["d/a.log", "a.logx"]),
    ("out", ["out", "out/a/b"], ["outer", "a/out"]),
    ("out/", ["out/a"], ["a/out/b"]),
    ("r?.txt", ["r1.txt"], ["r12.txt", "r/.txt"]),
    ("a+b/[x].txt", ["a+b/[x].txt"], ["aab/x.txt"]),
    ("**", ["a", "a/b"], []),
])
def test_output_patterns(pattern, matches, misses):
    expression = srv.output_pattern(pattern)
    assert [path for path in matches if not expression.fullmatch(path)] == []
    assert [path for path in misses if expression.fullmatch(path)] == []


@pytest.mark.parametrize("pattern", ["", "/etc/passwd", "../x", "a/../../x", "a/..", "./a", "a//b", "a\0b", "a\nb",
                                     7, None, "x" * 2000])
def test_output_patterns_that_could_leave_the_tree_are_refused(pattern):
    with pytest.raises(ValueError):
        srv.output_pattern(pattern)


def names(path: Path) -> dict:
    with tarfile.open(path, "r:gz") as archive:
        return {info.name: (info.type, archive.extractfile(info).read()) for info in archive}


def test_pack_takes_matching_files_only_and_never_reads_through_a_link(tmp_path):
    secret = tmp_path / "host-secret.txt"
    secret.write_text("host secret")
    (tmp_path / "host-dir").mkdir()
    (tmp_path / "host-dir/inner.txt").write_text("host secret too")
    workspace = tmp_path / "workspace"
    (workspace / "out/sub").mkdir(parents=True)
    (workspace / "out/r.txt").write_text("result")
    os.utime(workspace / "out/r.txt", (1_650_000_000.5, 1_650_000_000.5))
    (workspace / "out/sub/deep.txt").write_text("deep")
    (workspace / "src.txt").write_text("not declared")
    os.symlink(secret, workspace / "out/stolen.txt")           # what a run could leave behind
    os.symlink(tmp_path / "host-dir", workspace / "out/stolen-dir")
    os.symlink("/etc", workspace / "out/etc")
    os.mkfifo(workspace / "out/pipe")
    unprivileged = os.getuid() != 0  # root (CI) reads through any mode, so nothing would be skipped
    if unprivileged:
        (workspace / "out/locked.txt").write_text("x")
        (workspace / "out/locked.txt").chmod(0)
        (workspace / "out/closed").mkdir()
        (workspace / "out/closed/in.txt").write_text("x")
        (workspace / "out/closed").chmod(0)
    try:
        packed = srv.pack_outputs(workspace, ["out/**"], tmp_path / "o.tar.gz", max_bytes=1 << 20)
    finally:
        if unprivileged:
            (workspace / "out/closed").chmod(0o700)
    found = names(tmp_path / "o.tar.gz")
    assert found == {"out/r.txt": (tarfile.REGTYPE, b"result"), "out/sub/deep.txt": (tarfile.REGTYPE, b"deep")}
    assert (packed.files, packed.error, packed.path) == (2, "", tmp_path / "o.tar.gz")
    with tarfile.open(tmp_path / "o.tar.gz") as archive:
        assert archive.getmember("out/r.txt").mtime == pytest.approx(1_650_000_000.5, abs=1e-5)
    skipped = " | ".join(packed.skipped)
    assert "out/stolen.txt: is a link" in skipped and "out/pipe: not a regular file" in skipped
    if unprivileged:
        assert "directory cannot be read" in skipped
        assert "out/locked.txt: Permission denied" in skipped
    assert stat.S_IMODE((tmp_path / "o.tar.gz").stat().st_mode) == 0o600


def test_pack_refuses_outputs_over_the_limit_and_leaves_no_file(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "big.bin").write_bytes(b"x" * 5000)
    packed = srv.pack_outputs(workspace, ["*.bin"], tmp_path / "o.tar.gz", max_bytes=4000)
    assert packed.path is None and "larger than 4000 bytes" in packed.error
    assert not (tmp_path / "o.tar.gz").exists()


def test_pack_reports_a_tree_too_deep_to_walk_and_leaves_no_file(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "r.txt").write_text("r")

    def too_deep(*args, **options):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(srv.os, "fwalk", too_deep)      # what older Pythons do on a deep tree
    packed = srv.pack_outputs(workspace, ["**"], tmp_path / "o.tar.gz", max_bytes=1 << 20)
    assert packed.path is None and "too deep" in packed.error and packed.files == 0
    assert not (tmp_path / "o.tar.gz").exists()


# --- configuration -----------------------------------------------------------

def config(tmp_path, **changes) -> srv.Config:
    # prune_min_free_bytes 0: whether a warm run is warm must not hang on how full the disk of
    # the machine the tests run on is. The tests of that key set it.
    values = dict(host="127.0.0.1", port=0, work_root=str(tmp_path / "work"), ticket_secret=SECRET,
                  images=["run-python:local", "run-dotnet8:local"], default_image="run-python:local", max_cpus=16,
                  prune_min_free_bytes=0)
    values.update(changes)
    return srv.Config(**values)


def write_config(tmp_path, mode=0o600, **changes) -> Path:
    values = dict(host="127.0.0.1", port=0, work_root=str(tmp_path / "work"), ticket_secret=SECRET,
                  images=["run-python:local"])
    values.update(changes)
    path = tmp_path / "config.json"
    path.write_text(json.dumps({key: value for key, value in values.items() if value is not None}))
    path.chmod(mode)
    return path


def test_the_configuration_file_is_read(tmp_path):
    found = srv.load_config(write_config(tmp_path, max_runs=3, default_image="run-python:local"))
    assert (found.host, found.max_runs, found.default_image) == ("127.0.0.1", 3, "run-python:local")
    assert (found.max_snapshot_bytes, found.default_cpus, found.default_timeout) == (1 << 30, 2, 3600)
    assert SECRET not in repr(found)


@pytest.mark.parametrize("changes, reason", [
    (dict(host=None), "missing keys: host"),
    (dict(host="0.0.0.0"), "wildcard"),
    (dict(host="::"), "wildcard"),
    (dict(host=""), "IP address"),
    (dict(host="localhost"), "not a name"),
    (dict(ticket_secret="too short"), "32 to 256"),
    (dict(ticket_secret=None), "missing keys: ticket_secret"),
    (dict(images=None), "missing keys: images"),
    (dict(images=["--privileged"]), "image references"),
    (dict(default_image="other:latest"), "one of images"),
    (dict(docker_network="host"), "other than host"),
    (dict(gpus="all --privileged"), "gpus must be"),
    (dict(gpus=True), "gpus must be"),
    (dict(work_root="relative"), "absolute"),
    (dict(max_runs=0), "max_runs"),
    (dict(max_runs=True), "max_runs"),
    (dict(max_runs=4, max_connections=4), "above max_runs"),
    (dict(max_connections_per_address=0), "max_connections_per_address"),
    (dict(max_connections_per_address=64), "at most max_connections"),
    (dict(outputs_timeout=0), "outputs_timeout"),
    (dict(max_memory="lots"), "max_memory"),
    (dict(default_memory="16g"), "above max_memory"),
    (dict(docker_flags=["--privileged"]), "unknown keys: docker_flags"),
])
def test_an_unusable_configuration_is_refused_without_quoting_the_secret(tmp_path, changes, reason):
    with pytest.raises(srv.ConfigError) as caught:
        srv.load_config(write_config(tmp_path, **changes))
    assert reason in str(caught.value) and SECRET not in str(caught.value)


def test_a_configuration_file_others_can_read_is_refused(tmp_path):
    for mode in (0o640, 0o604, 0o644):
        with pytest.raises(srv.ConfigError, match="owner only"):
            srv.load_config(write_config(tmp_path, mode=mode))
    path = write_config(tmp_path)
    path.write_text('{"ticket_secret": "' + SECRET + '", broken')
    with pytest.raises(srv.ConfigError) as caught:
        srv.load_config(path)
    assert SECRET not in str(caught.value)


# --- a data port with a stand-in docker --------------------------------------

def encode(request: dict) -> str:
    return base64.urlsafe_b64encode(ticket.canonical_request(request)).rstrip(b"=").decode()


def frames(data: bytes) -> list:
    found, at = [], 0
    while at < len(data):
        kind, size = srv._FRAME.unpack_from(data, at)
        at += srv._FRAME.size
        found.append((kind, data[at:at + size]))
        at += size
    assert at == len(data), "the stream ends inside a frame"
    return found


class Port:
    """A data port on 127.0.0.1 and a client for it."""

    def __init__(self, tmp_path: Path, docker, **changes):
        self.tmp_path = tmp_path
        self.docker = docker
        self.config = config(tmp_path, **changes)
        self.work_root = tmp_path / "work"
        self.start()

    def start(self) -> None:
        self.server = srv.DataServer(self.config, docker=self.docker)
        self.service = self.server.service
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.thread.join()
        self.server.close()

    def ticket(self, run_id: str, client: str = "alice", lifetime: float = 120, secret: str = SECRET,
               request=None, repo: str = "") -> str:
        """A ticket for the run; with *request* (an object, or the bytes sent) one that starts it."""
        if isinstance(request, dict):
            request = ticket.canonical_request(request)
        return ticket.sign(secret, run_id, client, int(time.time() + lifetime), request, repo=repo)

    def call(self, method: str, path: str, *, ticket=None, body=None, request=None, headers=None):
        """One request: (status, body). A JSON body is decoded."""
        sent = dict(headers or {})
        if ticket is not None:
            sent["Authorization"] = f"Vapula-Ticket {ticket}"
        if request is not None:
            sent["Vapula-Run"] = encode(request)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(method, path, body=body, headers=sent)
            response = connection.getresponse()
            data = response.read()
        finally:
            connection.close()
        if response.getheader("Content-Type") == "application/json":
            data = json.loads(data)
        self.last = response
        return response.status, data

    def start_ticket(self, run_id: str, request=None, **options) -> str:
        """The ticket `run` sends for *request*."""
        return self.ticket(run_id, request={"command": ["pytest", "-q"], **(request or {})}, **options)

    def run(self, run_id: str, request=None, data: bytes = SMALL, **options):
        request = {"command": ["pytest", "-q"], **(request or {})}
        options.setdefault("ticket", self.ticket(run_id, request=request))
        return self.call("POST", f"/v1/runs/{run_id}", body=data, request=request, **options)

    def record(self, run_id: str) -> srv.Record:
        return self.service._records[run_id]

    def wait(self, run_id: str) -> srv.Record:
        record = self.record(run_id)
        assert record.done.wait(20), "the run did not finish"
        return record

    def wait_gone(self, run_id: str) -> bool:
        """Whether a run that never started has been given up."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if run_id not in self.service._records and self.service._active == 0:
                return True
            time.sleep(0.02)
        return False

    def left_behind(self) -> list:
        """Run directories and kept outputs; the journal, the outputs directory and the records of
        the warm slots are the daemon's own."""
        return sorted(str(path.relative_to(self.work_root)) for path in self.work_root.rglob("*")
                      if path.name not in ("outputs", "started.log", "image-usage.json")
                      and path.relative_to(self.work_root).parts[0] != "warm")


class FakeDocker:
    def __init__(self, tmp_path: Path, monkeypatch):
        self.state = tmp_path / "docker-state"
        self.state.mkdir()
        script = tmp_path / "fake_docker.py"
        script.write_text(FAKE_DOCKER)
        monkeypatch.setenv("FAKE_DOCKER_STATE", str(self.state))
        self.monkeypatch = monkeypatch
        self.mode("exit:0")
        self.argv = [sys.executable, str(script)]

    def mode(self, mode: str) -> None:
        self.monkeypatch.setenv("FAKE_DOCKER_MODE", mode)

    def calls(self) -> list:
        log = self.state / "log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def verbs(self) -> list:
        return [call[0] for call in self.calls()]

    def containers(self) -> list:
        return sorted(path.name for path in self.state.glob("container-*"))


@pytest.fixture
def docker(tmp_path, monkeypatch):
    return FakeDocker(tmp_path, monkeypatch)


@pytest.fixture
def make_port(tmp_path, docker):
    made = []

    def make(**changes) -> Port:
        made.append(Port(tmp_path, docker.argv, **changes))
        return made[-1]

    yield make
    for port in made:
        port.stop()
        assert port.left_behind() == [] and docker.containers() == []
    assert threading.active_count() < 12, "threads were left running"


@pytest.fixture
def port(make_port):
    return make_port()


def test_a_run_streams_its_output_then_the_exit_status_and_leaves_nothing(port, docker):
    docker.mode("exit:3")
    status, data = port.run("r1", {"workdir": "src"})
    assert status == 200 and port.last.getheader("Content-Type") == srv.STREAM_TYPE
    found = frames(data)
    kinds = [kind for kind, _ in found]
    # Output first, in order; the exit status is the last thing on the wire.
    assert kinds[-1] == b"X" and set(kinds[:-1]) == {b"O"}
    assert b"".join(payload for kind, payload in found if kind == b"O") == b"out\nerr\n"
    final = json.loads(found[-1][1])
    assert final == {"run_id": "r1", "state": "finished", "detached": False, "exit_status": 3, "outcome": "exited",
                     "error": "", "clean": True, "outputs": None}
    assert port.left_behind() == [] and docker.containers() == []
    assert docker.verbs() == ["create", "start", "rm", "ps"]


def test_the_container_gets_only_what_the_runner_allows(port, docker):
    status, _ = port.run("r1", {"image": "run-dotnet8:local", "command": ["sh", "-c", "echo $HOME; --privileged"],
                                "workdir": "src", "cpus": 8, "memory": "2g", "timeout": 60,
                                "caches": {"nuget": "/home/worker/.nuget/packages"}})
    assert status == 200
    create = next(call for call in docker.calls() if call[0] == "create")
    assert create == [
        "create", "--rm", "--name", "vrun-r1",
        "--label", "vapula.runner=1", "--label", "vapula.runner.kind=run", "--label", "vapula.runner.run=r1",
        "--label", f"vapula.runner.instance={ex.instance_id(port.work_root)}",
        "--network", "bridge",
        "--user", f"10001:{os.getgid()}",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "1024", "--memory", "2g", "--shm-size", "2g", "--cpus", "8",
        "--ulimit", "core=0",
        "--log-driver", "none",
        "--tmpfs", f"/home/worker:{HOME_TMPFS}",
        "--tmpfs", f"/home/worker/.nuget:{HOME_TMPFS}",
        "--mount", "type=volume,src=vrun-cache-nuget,dst=/home/worker/.nuget/packages",
        "--mount", f"type=bind,src={port.work_root.resolve()}/vrun-r1/workspace,dst=/workspace",
        "--workdir", "/workspace/src",
        "run-dotnet8:local", "sh", "-c", "echo $HOME; --privileged",
    ]


def test_cache_volumes_are_scoped_per_repo_when_ticket_carries_repo(port, docker):
    req = {"caches": {"pip": "/home/worker/.cache/pip"}}
    for run_id, repo in (("r1", "fleet/alpha"), ("r2", "fleet/beta")):
        signed = port.start_ticket(run_id, req, repo=repo)
        assert port.run(run_id, req, ticket=signed)[0] == 200
    creates = [call for call in docker.calls() if call[0] == "create"]
    mounts = [[arg for arg in call if arg.startswith("type=volume,")] for call in creates]
    assert mounts == [
        [f"type=volume,src=vrun-cache-{ticket.cache_scope('fleet/alpha')}-pip,dst=/home/worker/.cache/pip"],
        [f"type=volume,src=vrun-cache-{ticket.cache_scope('fleet/beta')}-pip,dst=/home/worker/.cache/pip"],
    ]
    assert mounts[0] != mounts[1]


def test_defaults_come_from_the_configuration_and_the_network_is_never_named_by_the_request(make_port, docker):
    port = make_port(docker_network="vrun-net", default_cpus=2, default_memory="1g", pids_limit=512)
    assert port.run("r1")[0] == 200 and port.run("r2", {"network": "none"})[0] == 200
    first, second = [call for call in docker.calls() if call[0] == "create"]
    flags = lambda call, name: call[call.index(name) + 1]
    assert (flags(first, "--network"), flags(first, "--cpus"), flags(first, "--memory"), flags(first, "--pids-limit")) \
        == ("vrun-net", "2", "1g", "512")
    assert flags(second, "--network") == "none" and "run-python:local" in first


@pytest.mark.parametrize("request_fields, status, reason", [
    ({"image": "evil/image:latest"}, 403, "allowlist"),
    ({"image": "run-python:local --privileged"}, 403, "allowlist"),
    ({"image": ""}, 400, "no image"),
    ({"network": "host"}, 400, "network"),
    ({"network": "bridge"}, 400, "network"),
    ({"docker_args": ["--privileged"]}, 400, "unknown request fields: docker_args"),
    ({"mounts": ["/:/host"]}, 400, "unknown request fields"),
    ({"volumes": {}, "privileged": True}, 400, "unknown request fields"),
    ({"cpus": 17}, 400, "cpus"),
    ({"cpus": 0}, 400, "cpus"),
    ({"cpus": "4 --privileged"}, 400, "cpus"),
    ({"memory": "64g"}, 400, "memory"),
    ({"memory": "1g --privileged"}, 400, "memory"),
    ({"timeout": 10 ** 9}, 400, "timeout"),
    ({"command": "rm -rf /"}, 400, "command"),
    ({"command": []}, 400, "command"),
    ({"caches": {"../x": "/home/worker/x"}}, 400, "cache"),
    ({"caches": {"x,src=/": "/home/worker/x"}}, 400, "cache"),
    ({"caches": {"pip": "/etc"}}, 400, "cache path"),
    ({"caches": {"pip": "/home/worker/../../etc"}}, 400, "cache path"),
    ({"caches": {f"c{index}": f"/home/worker/c{index}" for index in range(9)}}, 400, "at most 8"),
    ({"outputs": ["../../etc/passwd"]}, 400, "stay inside the tree"),
    ({"outputs": ["/etc/passwd"]}, 400, "stay inside the tree"),
    ({"outputs": "results"}, 400, "outputs"),
    ({"workdir": "../.."}, 400, "working directory"),
    ({"workdir": "/etc"}, 400, "working directory"),
    ({"workdir": "missing"}, 400, "working directory"),
    ({"detach": "yes"}, 400, "detach"),
    ({"gpus": True}, 403, "gives runs no GPU"),
    ({"gpus": "all"}, 400, "gpus must be true or false"),
])
def test_a_request_outside_what_the_runner_allows_is_refused_and_starts_nothing(port, docker, request_fields,
                                                                               status, reason):
    found, data = port.run("r2", request_fields)
    assert found == status and reason in data["error"], data
    assert docker.calls() == [] and port.left_behind() == []


def test_a_run_asking_for_a_gpu_gets_the_ones_the_runner_offers_and_others_get_none(make_port, docker):
    # vap-xm42: the runner's configuration says which GPUs a run may have; the request only
    # asks for them, and a run that does not ask is given none.
    port = make_port(gpus="device=0")
    assert port.run("r1", {"gpus": True})[0] == 200 and port.run("r2")[0] == 200
    first, second = [call for call in docker.calls() if call[0] == "create"]
    assert first[first.index("--gpus") + 1] == "device=0"
    assert "--gpus" not in second
    assert "--cap-drop" in first and "no-new-privileges" in first


def test_a_gpu_error_from_docker_tells_the_client_the_host_lacks_gpu_support():
    error = ex.RunnerError('docker create failed: could not select device driver "" with capabilities: [[gpu]]')
    assert "NVIDIA Container Toolkit" in srv._public_error(error)


def test_a_request_that_is_not_a_json_object_is_refused(port):
    # Each ticket is signed for the bytes that are sent, so it is the request that is refused.
    for headers, sent in (({}, b""), ({"Vapula-Run": "!!!"}, b""), ({"Vapula-Run": "WyJhIiwibGlzdCJd"}, b'["a","list"]'),
                          ({"Vapula-Run": base64.urlsafe_b64encode(b"\xff{").decode()}, b"\xff{")):
        status, data = port.call("POST", "/v1/runs/r1", ticket=port.ticket("r1", request=sent), body=SMALL,
                                 headers=headers)
        assert status == 400 and "JSON object" in data["error"], data


# - tickets

def test_a_request_without_a_valid_ticket_is_refused_before_anything_happens(port, docker):
    expired = ticket.sign(SECRET, "r1", "alice", int(time.time()) - 1)
    lasting = ticket.sign(SECRET, "r1", "alice", int(time.time()) + 86400)
    good = port.ticket("r1")
    cases = [
        (None, "ticket is required"), ("", "ticket is required"), ("not-a-ticket", "malformed"),
        (expired, "expired"), (lasting, "too far ahead"),
        (port.ticket("r2"), "bad signature"),                           # a ticket for another run
        (port.ticket("r1", secret="another-runner-" + "x" * 30), "bad signature"),
        (good[:-3] + "AAA", "bad signature"),
    ]
    for text, reason in cases:
        for method, path in (("POST", "/v1/runs/r1"), ("GET", "/v1/runs/r1"), ("GET", "/v1/runs/r1/outputs"),
                             ("POST", "/v1/runs/r1/cancel")):
            status, data = port.call(method, path, ticket=text, body=SMALL if method == "POST" else None,
                                     request={"command": ["true"]})
            assert status == 401 and reason in data["error"], (text, method, path, data)
            assert port.last.getheader("WWW-Authenticate") == "Vapula-Ticket"
    # A bearer token of another scheme is not a ticket either.
    assert port.call("GET", "/v1/runs/r1", headers={"Authorization": f"Bearer {good}"})[0] == 401
    assert docker.calls() == [] and port.left_behind() == [] and port.service._records == {}


def test_a_ticket_starts_one_run_only(port, docker):
    text = port.start_ticket("r1")
    assert port.run("r1", ticket=text)[0] == 200
    status, data = port.run("r1", ticket=text)
    assert status == 409 and "already been used" in data["error"]
    # Nor does a fresh ticket for the same run id, while the runner remembers the run.
    assert port.run("r1")[0] == 409
    assert docker.verbs().count("create") == 1


def test_a_ticket_cannot_start_its_run_again_after_the_runner_restarts(port, docker):
    text = port.start_ticket("r1")
    assert port.run("r1", ticket=text)[0] == 200
    assert port.run("r9", {"network": "host"})[0] == 400     # refused: not used up
    port.stop()
    assert (port.work_root / "started.log").read_text().split()[0] == "r1"
    assert stat.S_IMODE((port.work_root / "started.log").stat().st_mode) == 0o600
    port.start()
    assert port.service._records == {}
    assert port.run("r1", ticket=text)[0] == 409
    assert port.run("r9")[0] == 200
    assert docker.verbs().count("create") == 2


def test_a_started_run_id_is_forgotten_only_once_its_ticket_has_expired(make_port, monkeypatch):
    # The expiry is driven by a fake wall clock: with a real 2-second
    # ticket a loaded host let it expire before the first prune (vap-lqn2).
    port = make_port(retain_seconds=0)
    assert port.run("r1", ticket=port.start_ticket("r1", lifetime=60))[0] == 200
    port.service.prune()
    assert port.service._records == {} and "r1" in port.service._started
    assert port.run("r1")[0] == 409
    later = time.time() + 61
    monkeypatch.setattr(srv.time, "time", lambda: later)
    port.service.prune()
    assert port.service._started == {} and (port.work_root / "started.log").read_text() == ""


def test_another_clients_ticket_for_the_same_run_id_sees_nothing(port):
    assert port.run("r1", {"outputs": ["results/**"]})[0] == 200
    mallory = port.ticket("r1", client="mallory")
    for method, path in (("GET", "/v1/runs/r1"), ("GET", "/v1/runs/r1/outputs"), ("POST", "/v1/runs/r1/cancel")):
        status, data = port.call(method, path, ticket=mallory)
        assert status == 403 and "another client" in data["error"]
    assert port.call("GET", "/v1/runs/r1/outputs", ticket=port.ticket("r1"))[0] == 200


# - the request a ticket was signed for

APPROVED = {"command": ["pytest", "-q"], "image": "run-python:local", "workdir": "src", "cpus": 1, "memory": "1g",
            "timeout": 60, "network": "none", "caches": {"pip": "/home/worker/.cache/pip"},
            "outputs": ["results/**"], "detach": False, "gpus": False,
            "warm": {"paths": ["obj"], "repo": "fleet/demo", "tree": "t1"},
            "env": {"FOO": "bar"},
            "services": {"db": {"image": "postgres:16-alpine"}}}


@pytest.mark.parametrize("change", [
    {"image": "run-dotnet8:local"}, {"command": ["pytest", "-q", "-x"]}, {"command": ["sh", "-c", "pytest -q"]},
    {"workdir": ""}, {"cpus": 2}, {"memory": "2g"}, {"timeout": 61}, {"network": "default"},
    {"caches": {"pip": "/home/worker/.cache/other"}}, {"caches": {"pip": "/home/worker/.cache/pip", "b": "/home/worker/b"}},
    {"outputs": ["results/**", "src/**"]}, {"outputs": []}, {"detach": True},
    {"warm": {"paths": ["obj", "bin"], "repo": "fleet/demo", "tree": "t1"}},
    {"warm": {"paths": ["obj"], "repo": "fleet/other", "tree": "t1"}},
    {"warm": {"paths": ["obj"], "repo": "fleet/demo", "tree": "t2"}},
    {"warm": {"paths": ["obj"], "repo": "fleet/demo", "tree": "t1", "clean": True}}, {"warm": None},
    {"env": {"FOO": "baz"}}, {"env": None},
    {"services": {"db": {"image": "redis:7-alpine"}}}, {"services": None},
    {"image": None}, {"workdir": None}, {"cpus": None}, {"memory": None}, {"timeout": None}, {"network": None},
    {"gpus": True},
    {"caches": None}, {"outputs": None}, {"detach": None}, {"gpus": None},             # the key left out
    {"extra": 1},
])
def test_a_ticket_signed_for_one_request_does_not_start_another(make_port, docker, change):
    port = make_port(images=["run-python:local", "run-dotnet8:local"],
                     service_images=["postgres:16-alpine", "redis:7-alpine"],
                     default_image="run-python:local", gpus="all")
    assert set(APPROVED) == rq._REQUEST_KEYS, "a request field the ticket test does not vary"
    other = {key: value for key, value in {**APPROVED, **change}.items() if value is not None}
    text = port.ticket("r1", request=APPROVED)
    status, data = port.call("POST", "/v1/runs/r1", ticket=text, body=SMALL, request=other)
    assert status == 403 and data == {"error": "ticket refused: signed for another run request"}
    assert docker.calls() == [] and port.left_behind() == [] and port.service._records == {}
    # The run id is not used up: the request the ticket was signed for still starts.
    status, data = port.call("POST", "/v1/runs/r1", ticket=text, body=SMALL, request=APPROVED)
    assert status == 200 and docker.verbs().count("create") == 1


def test_a_request_altered_on_the_way_is_refused_whatever_it_then_says(port, docker):
    sent = ticket.canonical_request({"command": ["pytest", "-qq"]})
    text = port.ticket("r1", request=sent)
    for altered in (sent + b" ", b" " + sent, sent.replace(b'","', b'", "'), sent.replace(b"pytest", b"pytesT"),
                    sent[:-1], b"", b"{}", sent + sent, b'{"command":["pytest","-qq"],"command":["id"]}'):
        header = base64.urlsafe_b64encode(altered).decode()
        status, data = port.call("POST", "/v1/runs/r1", ticket=text, body=SMALL, headers={"Vapula-Run": header})
        assert status == 403 and data == {"error": "ticket refused: signed for another run request"}, altered
    # No header at all is not the request either.
    assert port.call("POST", "/v1/runs/r1", ticket=text, body=SMALL)[0] == 403
    assert docker.calls() == [] and port.left_behind() == []
    # The same bytes in another spelling of the base64 are the same request.
    padded = base64.urlsafe_b64encode(sent).decode()
    assert padded.endswith("=") and padded != encode({"command": ["pytest", "-qq"]})
    assert port.call("POST", "/v1/runs/r1", ticket=text, body=SMALL, headers={"Vapula-Run": padded})[0] == 200


def test_the_runner_hashes_the_bytes_it_received_not_its_own_encoding_of_them(port, docker):
    # Signed for these bytes, which are not the canonical encoding: what was signed is what runs.
    sent = b'{ "command" : ["pytest", "-q"] }'
    assert sent != ticket.canonical_request(json.loads(sent))
    header = base64.urlsafe_b64encode(sent).decode()
    status, data = port.call("POST", "/v1/runs/r1", ticket=port.ticket("r1", request=sent), body=SMALL,
                             headers={"Vapula-Run": header})
    assert status == 200
    # And a ticket for the canonical encoding does not cover them.
    status, data = port.call("POST", "/v1/runs/r2", ticket=port.ticket("r2", request=json.loads(sent)), body=SMALL,
                             headers={"Vapula-Run": header})
    assert status == 403


def test_a_ticket_signed_without_a_request_cannot_start_a_run_but_follows_one(port, docker):
    docker.mode("hang")
    status, data = port.run("r1", ticket=port.ticket("r1"))
    assert status == 403 and data == {"error": "ticket refused: not signed to start a run"}
    assert docker.calls() == [] and port.service._records == {}
    assert port.run("r1", {"detach": True})[0] == 202
    # Status, outputs and cancel need no request: such a ticket is enough, and so is the one that started the run.
    for text in (port.ticket("r1"), port.start_ticket("r1", {"detach": True})):
        assert port.call("GET", "/v1/runs/r1", ticket=text)[0] == 200
        assert port.call("GET", "/v1/runs/r1/outputs", ticket=text)[0] == 409
    assert port.call("POST", "/v1/runs/r1/cancel", ticket=port.ticket("r1"))[0] == 202
    port.wait("r1")


def test_a_v1_ticket_is_refused_on_every_route(port, docker):
    import hashlib
    import hmac
    expires = str(int(time.time()) + 120)
    encode64 = lambda data: base64.urlsafe_b64encode(data).rstrip(b"=").decode()    # noqa: E731
    message = b"\0".join([b"vapula-run-ticket", b"v1", b"r1", b"alice", expires.encode()])
    old = f"v1.{expires}.{encode64(b'alice')}.{encode64(hmac.new(SECRET.encode(), message, hashlib.sha256).digest())}"
    for method, path in (("POST", "/v1/runs/r1"), ("GET", "/v1/runs/r1"), ("GET", "/v1/runs/r1/outputs"),
                         ("POST", "/v1/runs/r1/cancel")):
        status, data = port.call(method, path, ticket=old, body=SMALL if method == "POST" else None,
                                 request={"command": ["true"]})
        assert status == 401 and "malformed" in data["error"], (method, path, data)
    assert docker.calls() == [] and port.service._records == {}


def test_neither_the_secret_nor_a_ticket_is_ever_logged(port, docker, caplog):
    caplog.set_level(logging.DEBUG)
    good, other = port.start_ticket("r1", {"outputs": ["results/**"]}), port.ticket("r2")
    port.run("r1", {"outputs": ["results/**"]}, ticket=good)
    port.run("r1", {"outputs": ["results/**"]}, ticket=good)
    port.run("r5", {"image": "other"}, ticket=port.start_ticket("r5"))      # not the request it was signed for
    port.call("GET", "/v1/runs/r1", ticket=good)
    port.call("GET", "/v1/runs/r1/outputs", ticket=good)
    port.call("GET", "/v1/runs/r1", ticket=other)
    port.call("GET", "/v1/runs/r1", ticket=good[:-2] + "zz")
    port.call("GET", f"/v1/runs/r1?ticket={good}")
    port.run("r3", {"image": "nope"})
    port.run("r4", data=snapshot(member("../evil", b"x")))
    text = caplog.text
    assert "run r1 client alice" in text and "ticket refused (bad signature)" in text
    assert "run r5 client alice: request refused (signed for another run request)" in text
    assert SECRET not in text
    # Not even when a client puts it in the address by mistake; nor the digest a ticket was signed for.
    for secret in (good, other, good.rsplit(".", 1)[1], other.rsplit(".", 1)[1], good.split(".")[3]):
        assert secret not in text
    assert "GET /v1/runs/r1 -> 404" in text and "POST /v1/runs/r1 -> 200" in text


# - snapshots over the wire

def test_a_snapshot_is_unpacked_with_its_modification_times_for_the_run(port, docker, monkeypatch):
    seen = {}
    real = ex.Run.output

    def output(run):
        workspace = Path(run.spec.workspace)
        seen["mtimes"] = {str(path.relative_to(workspace)): path.stat().st_mtime for path in workspace.rglob("*")}
        return real(run)

    monkeypatch.setattr(ex.Run, "output", output)
    assert port.run("r1")[0] == 200
    assert seen["mtimes"]["src"] == 1_500_000_000 and seen["mtimes"]["src/a.txt"] == 1_600_000_000
    assert seen["mtimes"]["results/a.xml"] == pytest.approx(1_650_000_000.5, abs=1e-5)


@pytest.mark.parametrize("bad", [
    member("../evil.txt", b"x"), member("/tmp/evil.txt", b"x"), symlink("door", "/etc"),
    symlink("door", "../.."), hardlink("h", "../../etc/passwd"), member("dev", kind=tarfile.CHRTYPE),
    member("fifo", kind=tarfile.FIFOTYPE),
])
def test_a_snapshot_that_leaves_the_tree_is_refused_and_its_directory_removed(port, docker, bad):
    status, data = port.run("r1", data=snapshot(member("ok.txt", b"ok"), bad))
    assert status == 400 and "snapshot" in data["error"], data
    assert docker.calls() == [] and port.left_behind() == []
    assert not (port.tmp_path / "evil.txt").exists() and not Path("/tmp/evil.txt").exists()
    # The slot is free again, and the run id is spent: the client asks for a new run.
    assert port.service._active == 0 and port.run("r1")[0] == 409


def test_a_snapshot_over_the_size_limits_is_refused(make_port, docker):
    port = make_port(max_snapshot_bytes=20_000, max_unpacked_bytes=100_000, max_members=50)
    noise = os.urandom(30_000)
    status, data = port.run("r1", data=snapshot(member("noise", noise)))
    assert status == 413 and "larger than 20000 bytes" in data["error"]
    status, data = port.run("r2", data=snapshot(member("zeros", bytes(1 << 20))))      # small, unpacks large
    assert status == 413 and "unpacks to more" in data["error"]
    status, data = port.run("r3", data=gzip.compress(bytes(8 << 20)))
    assert status == 413
    status, data = port.run("r4", data=snapshot(*[member(f"f{index}") for index in range(51)]))
    assert status == 413 and "more than 50 members" in data["error"]
    assert docker.calls() == [] and port.left_behind() == [] and port.service._active == 0


def raw(port: Port, text: bytes, wait: float = 5.0) -> bytes:
    """Send bytes and read until the server closes the connection."""
    with socket.create_connection(("127.0.0.1", port.port), timeout=wait) as connection:
        connection.sendall(text)
        found = b""
        while True:
            data = connection.recv(65536)
            if not data:
                return found
            found += data


def head(port: Port, run_id: str, length, request=None) -> bytes:
    request = request or {"command": ["true"]}
    lines = [f"POST /v1/runs/{run_id} HTTP/1.1", "Host: runner",
             f"Authorization: Vapula-Ticket {port.ticket(run_id, request=request)}", f"Vapula-Run: {encode(request)}"]
    if length is not None:
        lines.append(f"Content-Length: {length}")
    return "\r\n".join(lines).encode() + b"\r\n\r\n"


def test_an_upload_must_declare_its_length_and_is_refused_by_it_before_it_is_read(make_port):
    port = make_port(max_snapshot_bytes=20_000)
    assert raw(port, head(port, "r1", None)).startswith(b"HTTP/1.1 411")
    assert raw(port, head(port, "r2", "abc")).startswith(b"HTTP/1.1 400")
    assert raw(port, head(port, "r3", 10 ** 12)).startswith(b"HTTP/1.1 413")
    assert raw(port, head(port, "r4", -5)).startswith(b"HTTP/1.1 400")
    assert port.left_behind() == []


def test_request_headers_must_arrive_within_their_time_limit(make_port):
    port = make_port(header_timeout=0.4)
    started = time.monotonic()
    assert raw(port, b"") == b""                                # silent
    assert raw(port, b"POST /v1/runs/r1 HTTP/1.1\r\nHost: x\r\n") == b""       # never finished
    assert time.monotonic() - started < 3
    # A byte now and then resets a per-read timeout; the limit is on the headers as a whole.
    with socket.create_connection(("127.0.0.1", port.port), timeout=5) as slow:
        started = time.monotonic()
        closed = False
        slow.sendall(b"POST /v1/runs/r1 HTTP/1.1\r\n")
        try:
            while time.monotonic() - started < 3:
                slow.sendall(b"X-Slow: 1\r\n")
                time.sleep(0.1)
        except OSError:
            closed = True
        assert closed and time.monotonic() - started < 2


def test_a_stalled_upload_is_given_up_and_its_directory_removed(make_port, docker):
    port = make_port(body_idle_timeout=0.3)
    started = time.monotonic()
    answer = raw(port, head(port, "r1", len(SMALL)) + SMALL[:40])
    assert answer.startswith(b"HTTP/1.1 408") and time.monotonic() - started < 3
    assert port.left_behind() == [] and port.service._active == 0 and docker.calls() == []


def test_a_slow_upload_is_cut_off_at_the_total_limit(make_port, docker):
    port = make_port(body_idle_timeout=5, upload_timeout=0.5)
    with socket.create_connection(("127.0.0.1", port.port), timeout=5) as slow:
        slow.sendall(head(port, "r1", len(SMALL)))
        started = time.monotonic()
        try:
            for byte in SMALL[:-1]:
                slow.sendall(bytes([byte]))
                time.sleep(0.05)
                if time.monotonic() - started > 4:
                    break
        except OSError:
            pass
        slow.settimeout(3)
        try:
            answer = slow.recv(65536)
        except OSError:
            answer = b""
    assert time.monotonic() - started < 4 and (answer == b"" or answer.startswith(b"HTTP/1.1 408"))
    assert port.wait_gone("r1") and port.left_behind() == [] and docker.calls() == []


def test_a_client_that_leaves_during_the_upload_leaves_nothing(port, docker):
    with socket.create_connection(("127.0.0.1", port.port), timeout=5) as connection:
        connection.sendall(head(port, "r1", len(SMALL)) + SMALL[:40])
        deadline = time.monotonic() + 5
        while "r1" not in port.service._records and time.monotonic() < deadline:
            time.sleep(0.01)
    assert port.wait_gone("r1") and port.left_behind() == [] and docker.calls() == []


def test_a_snapshot_that_is_too_deep_is_refused_and_frees_its_slot(make_port, docker):
    port = make_port(max_runs=1)
    for run_id in ("r1", "r2", "r3"):       # more of them than there are slots
        status, data = port.run(run_id, data=snapshot(member("/".join(["d"] * 1500) + "/f.txt", b"x")))
        assert status == 400 and "deeper than 200" in data["error"], data
        assert port.service._active == 0 and port.service._records == {} and port.left_behind() == []
    assert port.run("r4")[0] == 200


def test_a_run_given_up_frees_its_slot_even_if_its_directory_cannot_be_removed(make_port, docker, monkeypatch):
    port = make_port(max_runs=1)

    def close(run):
        raise RecursionError("maximum recursion depth exceeded")

    with monkeypatch.context() as patched:
        patched.setattr(ex.Run, "close", close)
        for run_id in ("r1", "r2"):
            status, data = port.run(run_id, data=snapshot(member("../evil", b"x")))
            assert status == 400 and "leaves the tree" in data["error"]
            assert port.service._active == 0 and port.service._records == {}
    for run_id in ("r1", "r2"):             # what the broken clean-up left; the sweeper's in real life
        shutil.rmtree(port.work_root / f"vrun-{run_id}")
    assert port.run("r3")[0] == 200


def test_a_request_nested_too_deep_to_parse_is_refused(port):
    sent = b"[" * 20000 + b"]" * 20000
    nested = base64.urlsafe_b64encode(sent).decode()
    status, data = port.call("POST", "/v1/runs/r1", ticket=port.ticket("r1", request=sent), body=SMALL,
                             headers={"Vapula-Run": nested})
    assert status == 400 and "JSON object" in data["error"]
    assert port.service._active == 0


# - limits on runs and connections

def test_runs_beyond_the_limit_are_refused_until_one_ends(make_port, docker):
    port = make_port(max_runs=1)
    docker.mode("hang")
    assert port.run("r1", {"detach": True})[0] == 202
    status, data = port.run("r2")
    assert status == 503 and "limit of 1 runs" in data["error"] and port.last.getheader("Retry-After")
    assert port.call("POST", "/v1/runs/r1/cancel", ticket=port.ticket("r1"))[0] == 202
    port.wait("r1")
    docker.mode("exit:0")
    assert port.run("r2")[0] == 200         # the refusal did not use the run id up


def test_connections_beyond_the_limit_are_dropped_without_a_thread(make_port):
    port = make_port(max_connections=2, max_connections_per_address=2, max_runs=1, header_timeout=5)
    held = [socket.create_connection(("127.0.0.1", port.port), timeout=5) for _ in range(2)]
    try:
        time.sleep(0.2)
        assert raw(port, b"GET /v1/runs/r1 HTTP/1.1\r\n\r\n") == b""
    finally:
        for connection in held:
            connection.close()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if raw(port, b"GET /v1/runs/r1 HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 401"):
            break
        time.sleep(0.05)
    else:
        pytest.fail("the connection slots were not given back")


def test_one_address_cannot_hold_every_connection(make_port):
    port = make_port(max_connections=10, max_connections_per_address=2, header_timeout=5)
    held = [socket.create_connection(("127.0.0.1", port.port), timeout=5) for _ in range(2)]
    try:
        time.sleep(0.2)
        assert raw(port, b"GET /v1/runs/r1 HTTP/1.1\r\n\r\n") == b""          # the third from this address
        # Another machine is still answered. 127.0.0.2 is this host too, with another source address.
        with socket.create_connection(("127.0.0.1", port.port), timeout=5, source_address=("127.0.0.2", 0)) as other:
            other.sendall(b"GET /v1/runs/r1 HTTP/1.1\r\n\r\n")
            assert other.recv(65536).startswith(b"HTTP/1.1 401")
    finally:
        for connection in held:
            connection.close()
    deadline = time.monotonic() + 5
    while port.server._per_address and time.monotonic() < deadline:
        time.sleep(0.02)
    assert port.server._per_address == {}


def test_a_sender_without_a_ticket_is_answered_without_waiting_for_its_upload(port):
    lines = ["POST /v1/runs/r1 HTTP/1.1", "Host: runner", "Authorization: Vapula-Ticket forged",
             "Content-Length: 100000", "", ""]
    started = time.monotonic()
    assert raw(port, "\r\n".join(lines).encode()).startswith(b"HTTP/1.1 401")
    lines[0] = "POST /v1/nowhere HTTP/1.1"
    assert raw(port, "\r\n".join(lines).encode()).startswith(b"HTTP/1.1 404")
    assert time.monotonic() - started < 1.5


# - disconnects, detached runs, cancelling

def attach(port: Port, run_id: str, request=None) -> socket.socket:
    """Start a run and return the connection once its first output frame has arrived."""
    connection = socket.create_connection(("127.0.0.1", port.port), timeout=10)
    connection.sendall(head(port, run_id, len(SMALL), {"command": ["sleep", "60"], **(request or {})}) + SMALL)
    found = b""
    while b"out\n" not in found:
        data = connection.recv(65536)
        assert data, found
        found += data
    assert found.startswith(b"HTTP/1.1 200")
    return connection


def test_a_client_that_disconnects_cancels_its_run(port, docker):
    docker.mode("hang")
    attach(port, "r1").close()
    record = port.wait("r1")
    assert (record.outcome, record.exit_status, record.state) == ("cancelled", 137, "finished")
    assert "kill" in docker.verbs() and port.left_behind() == [] and docker.containers() == []


def test_the_service_lists_the_containers_of_its_runs_while_their_commands_run(port, docker, monkeypatch):
    """For cores.py: whose CPU time is the runner's own runs', and how many cores each may use."""
    monkeypatch.setenv("FAKE_DOCKER_CONTAINER_ID", "9d" * 32)
    assert port.service.own_containers() == []
    docker.mode("hang")
    connection = attach(port, "r1", {"cpus": 1.5})
    assert port.service.own_containers() == [("r1", 1.5, "9d" * 32)]
    connection.close()
    port.wait("r1")
    assert port.service.own_containers() == []


def test_a_client_that_dies_without_closing_is_noticed_at_the_next_write(make_port, docker):
    port = make_port(keepalive=0.2)
    docker.mode("hang")
    connection = attach(port, "r1")
    # Closing with unread data makes the kernel answer the next keep-alive frame with a reset.
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
    connection.close()
    assert port.wait("r1").outcome == "cancelled" and docker.containers() == []


def test_an_attached_run_gets_keepalive_frames_while_it_is_silent(make_port, docker):
    port = make_port(keepalive=0.15)
    docker.mode("hang")
    connection = attach(port, "r1")
    found = b""
    deadline = time.monotonic() + 5
    while found.count(b"K\0\0\0\0") < 2 and time.monotonic() < deadline:
        found += connection.recv(65536)
    assert found.count(b"K\0\0\0\0") >= 2
    assert port.call("POST", "/v1/runs/r1/cancel", ticket=port.ticket("r1"))[0] == 202
    while True:
        data = connection.recv(65536)
        if not data:
            break
        found += data
    connection.close()
    final = frames(found[found.index(b"K\0\0\0\0"):])[-1]
    assert final[0] == b"X" and json.loads(final[1])["outcome"] == "cancelled"


def test_a_detached_run_outlives_its_connection_and_can_be_asked_about_and_cancelled(port, docker):
    docker.mode("hang")
    status, data = port.run("r1", {"detach": True, "outputs": ["results/**"]})
    assert status == 202 and data["detached"] is True and data["state"] in ("starting", "running")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status, data = port.call("GET", "/v1/runs/r1", ticket=port.ticket("r1"))
        if data["output_tail"] == "out\nerr\n":
            break
        time.sleep(0.05)
    assert (status, data["state"], data["exit_status"]) == (200, "running", None)
    status, data = port.call("GET", "/v1/runs/r1/outputs", ticket=port.ticket("r1"))
    assert status == 409 and "not finished" in data["error"]
    assert port.call("POST", "/v1/runs/r1/cancel", ticket=port.ticket("r1"))[0] == 202
    port.wait("r1")
    status, data = port.call("GET", "/v1/runs/r1", ticket=port.ticket("r1"))
    assert (data["state"], data["outcome"], data["exit_status"], data["clean"]) == ("finished", "cancelled", 137, True)
    assert data["outputs"] is None          # a cancelled run packs nothing
    assert port.call("GET", "/v1/runs/r1/outputs", ticket=port.ticket("r1"))[0] == 404


def test_stopping_the_daemon_cancels_its_runs_and_leaves_nothing(port, docker):
    docker.mode("hang")
    assert port.run("r1", {"detach": True})[0] == 202
    connection = attach(port, "r2")
    port.stop()
    connection.close()
    assert port.left_behind() == [] and docker.containers() == []
    assert {port.record("r1").outcome, port.record("r2").outcome} == {"cancelled"}
    port.start()        # the fixture stops it again


# - runner failures and timeouts

def test_a_runner_failure_is_an_error_frame_not_an_exit_status(port, docker, caplog):
    docker.mode("create-fails")
    status, data = port.run("r1", {"outputs": ["results/**"]})
    found = frames(data)
    assert status == 200 and [kind for kind, _ in found] == [b"E"]
    final = json.loads(found[0][1])
    assert final["state"] == "failed" and final["code"] == 70
    # What failed, not Docker's own message, which can name paths on the host; that is in the log.
    assert final["error"] == "cannot create the container (the image is not available on this host)"
    assert "Error response from daemon: no such image" in caplog.text
    assert final["exit_status"] is None and final["clean"] is True
    assert port.left_behind() == [] and port.service._active == 0


def test_a_timeout_is_reported_as_124_after_the_output(port, docker):
    docker.mode("hang")
    status, data = port.run("r1", {"timeout": 0.3})
    found = frames(data)
    final = json.loads(found[-1][1])
    assert found[-1][0] == b"X" and (final["exit_status"], final["outcome"]) == (124, "timeout")
    assert b"".join(payload for kind, payload in found if kind == b"O") == b"out\nerr\n"


def test_a_directory_that_could_not_be_removed_is_never_reported_clean(port, docker, monkeypatch):
    def too_deep(*args, **options):
        raise RecursionError("maximum recursion depth exceeded")

    with monkeypatch.context() as patched:
        patched.setattr(shutil, "rmtree", too_deep)      # older Pythons, on a tree a run left very deep
        status, data = port.run("r1")
    final = json.loads(frames(data)[-1][1])
    assert (final["state"], final["exit_status"], final["clean"]) == ("finished", 0, False)
    assert port.left_behind() != [] and port.service._active == 0
    shutil.rmtree(port.work_root / "vrun-r1")


# - outputs over the wire

def test_declared_outputs_are_served_once_as_a_tar(port, docker):
    status, data = port.run("r1", {"outputs": ["results/**", "missing/**"]})
    final = json.loads(frames(data)[-1][1])
    assert final["outputs"]["available"] is True and final["outputs"]["files"] == 2 and final["outputs"]["error"] == ""
    assert [path.name for path in port.service.outputs_dir.iterdir()] == ["r1.tar.gz"]
    status, data = port.call("GET", "/v1/runs/r1/outputs", ticket=port.ticket("r1"))
    assert status == 200 and port.last.getheader("Content-Type") == "application/gzip"
    assert int(port.last.getheader("Content-Length")) == len(data) == final["outputs"]["bytes"]
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        found = {info.name: archive.extractfile(info).read() for info in archive}
        assert archive.getmember("results/a.xml").mtime == pytest.approx(1_650_000_000.5, abs=1e-5)
    assert found == {"results/a.xml": b"<a/>", "results/sub/b.txt": b"b"}
    # Sent in full, it is deleted: nothing of the run is left on the host.
    assert list(port.service.outputs_dir.iterdir()) == []
    assert port.call("GET", "/v1/runs/r1/outputs", ticket=port.ticket("r1"))[0] == 404
    assert port.call("GET", "/v1/runs/r1", ticket=port.ticket("r1"))[1]["outputs"]["available"] is False


def test_an_outputs_download_has_a_total_time_limit(make_port, docker):
    port = make_port(outputs_timeout=0.3, send_timeout=10)
    noise = os.urandom(24 << 20)            # more than the socket buffers between the two ends hold
    assert port.run("r1", {"outputs": ["noise.bin"]}, data=snapshot(member("noise.bin", noise)))[0] == 200
    with socket.create_connection(("127.0.0.1", port.port), timeout=10) as slow:
        slow.sendall(f"GET /v1/runs/r1/outputs HTTP/1.1\r\nAuthorization: Vapula-Ticket {port.ticket('r1')}"
                     "\r\n\r\n".encode())
        time.sleep(1)                       # a reader that takes its time
        received = 0
        while True:
            data = slow.recv(1 << 20)
            if not data:
                break
            received += len(data)
    assert 0 < received < len(noise)
    # Cut off, not served: it is still there for a client that reads at a normal pace.
    assert [path.name for path in port.service.outputs_dir.iterdir()] == ["r1.tar.gz"]
    port.service.config = port.config = config(port.tmp_path)
    status, data = port.call("GET", "/v1/runs/r1/outputs", ticket=port.ticket("r1"))
    assert status == 200 and len(data) > len(noise)


def test_outputs_over_the_limit_are_reported_not_served(make_port, docker):
    port = make_port(max_outputs_bytes=3)
    status, data = port.run("r1", {"outputs": ["results"]})
    final = json.loads(frames(data)[-1][1])
    assert final["exit_status"] == 0 and final["outputs"]["available"] is False
    assert "larger than 3 bytes" in final["outputs"]["error"]
    assert port.call("GET", "/v1/runs/r1/outputs", ticket=port.ticket("r1"))[0] == 404


def test_kept_outputs_are_deleted_when_the_run_is_forgotten_or_the_daemon_restarts(make_port, docker):
    from dataclasses import replace
    port = make_port(retain_seconds=60)
    port.run("r1", {"outputs": ["results/**"]})
    assert len(list(port.service.outputs_dir.iterdir())) == 1
    port.service.config = replace(port.service.config, retain_seconds=0)
    port.service.prune()
    assert list(port.service.outputs_dir.iterdir()) == []
    assert port.call("GET", "/v1/runs/r1", ticket=port.ticket("r1"))[0] == 404
    (port.service.outputs_dir / "stale.tar.gz").write_bytes(b"left by a crash")
    port.stop()
    port.start()
    assert list(port.service.outputs_dir.iterdir()) == []


# - addresses and paths

def test_the_daemon_listens_on_the_configured_address_only(port):
    assert port.server.server_address[0] == "127.0.0.1"
    assert port.server.socket.getsockname()[0] == "127.0.0.1"


@pytest.mark.parametrize("method, path, status", [
    ("GET", "/", 404), ("GET", "/v1/runs", 404), ("GET", "/v1/runs/", 404), ("GET", "/v1/runs/R1", 404),
    ("GET", "/v1/runs/../r1", 404), ("GET", "/v1/runs/r1/workspace", 404), ("GET", "/v1/runs/r1?x=1", 404),
    ("GET", "/v1/runs/r1/cancel", 405), ("POST", "/v1/runs/r1/outputs", 405), ("GET", "/v1/runs/nope", 404),
    ("PUT", "/v1/runs/r1", 501), ("DELETE", "/v1/runs/r1", 501),
])
def test_other_paths_and_methods_are_refused(port, method, path, status):
    run_id = path.split("/")[3].split("?")[0] if path.count("/") >= 3 else "r1"
    text = port.ticket(run_id) if run_id in ("r1", "nope") else None
    assert port.call(method, path, ticket=text)[0] == status


# --- the daemon --------------------------------------------------------------

def test_the_daemon_starts_from_its_configuration_file_and_stops_on_sigterm(tmp_path):
    path = write_config(tmp_path)
    daemon = subprocess.Popen([sys.executable, "-m", "vapula_runner", "--config", str(path)],
                              stderr=subprocess.PIPE, text=True, cwd=Path(srv.__file__).parent.parent)
    try:
        line = daemon.stderr.readline()
        assert "listening on 127.0.0.1 port " in line and SECRET not in line
        number = int(line.split(" port ")[1].split(",")[0])
        # The port is bound before Docker is asked where it keeps its data, and nothing is
        # answered until Docker says or its bounded wait runs out: on a loaded host that is
        # most of disk.DOCKER_ROOT_TIMEOUT (vap-wlhw).
        connection = http.client.HTTPConnection("127.0.0.1", number, timeout=srv.disk.DOCKER_ROOT_TIMEOUT + 10)
        connection.request("GET", "/v1/runs/r1", headers={"Authorization": "Vapula-Ticket nope"})
        assert connection.getresponse().status == 401
        connection.close()
        daemon.send_signal(signal.SIGTERM)
        rest = daemon.stderr.read()
        assert daemon.wait(timeout=20) == 0 and "stopped" in rest and SECRET not in rest
    finally:
        if daemon.poll() is None:
            daemon.kill()
        daemon.stderr.close()
    assert sorted(path.name for path in (tmp_path / "work").iterdir()) in (
        ["outputs", "started.log"], ["image-usage.json", "outputs", "started.log"])


def test_the_daemon_refuses_a_bad_configuration(tmp_path):
    path = write_config(tmp_path, host="0.0.0.0")
    done = subprocess.run([sys.executable, "-m", "vapula_runner", "--config", str(path)], capture_output=True,
                          text=True, cwd=Path(srv.__file__).parent.parent, timeout=30)
    assert done.returncode == 2 and "wildcard" in done.stderr and SECRET not in done.stderr
    assert not (tmp_path / "work").exists()


# --- with real containers ----------------------------------------------------

def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60, check=True).stdout


@pytest.fixture
def real(tmp_path):
    port = Port(tmp_path, ex.DOCKER, images=[IMAGE], default_image=IMAGE, max_cpus=2, default_cpus=1,
                default_memory="512m")
    port.run_id = "t-" + uuid.uuid4().hex[:10]
    yield port
    port.stop()
    containers = _docker("ps", "--all", "--quiet", "--filter", f"label=vapula.runner.run={port.run_id}").strip()
    assert (containers, port.left_behind()) == ("", [])


@needs_run_image
def test_real_snapshot_runs_streams_and_returns_its_outputs(real):
    script = b"cat input.txt; echo to-stderr >&2; mkdir -p out/deep; date -r input.txt +%s > out/mtime.txt; " \
             b"echo result > out/deep/r.txt; ln -s /etc/hostname out/link; id -u; exit 5\n"
    data = snapshot(directory("sub"), member("sub/run.sh", script, mode=0o755),
                    member("sub/input.txt", b"from the snapshot\n", mtime=1_234_567_890))
    status, body = real.run(real.run_id, {"command": ["sh", "run.sh"], "workdir": "sub", "network": "none",
                                          "timeout": 60, "outputs": ["sub/out/**"]}, data=data)
    assert status == 200
    found = frames(body)
    text = b"".join(payload for kind, payload in found if kind == b"O").decode()
    final = json.loads(found[-1][1])
    assert found[-1][0] == b"X" and b"X" not in [kind for kind, _ in found[:-1]]
    # Docker delivers container stdout and stderr over separate pipes, so cross-stream
    # ordering of to-stderr relative to stdout lines is not guaranteed under load.
    assert "to-stderr" in text
    assert text.index("from the snapshot") < text.index("10001")
    assert (final["exit_status"], final["outcome"], final["clean"]) == (5, "exited", True)
    assert final["outputs"]["files"] == 2 and "sub/out/link: is a link" in final["outputs"]["skipped"]
    # The workspace and the container were gone before the exit status was sent.
    assert real.left_behind() == ["outputs/" + real.run_id + ".tar.gz"]
    status, body = real.call("GET", f"/v1/runs/{real.run_id}/outputs", ticket=real.ticket(real.run_id))
    assert status == 200
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        outputs = {info.name: archive.extractfile(info).read() for info in archive}
    assert outputs == {"sub/out/deep/r.txt": b"result\n", "sub/out/mtime.txt": b"1234567890\n"}


@needs_run_image
def test_real_outputs_at_mode_600_are_packed(real):
    script = b"mkdir -p out/private && chmod 700 out/private && echo secret > out/private/s.txt && chmod 600 out/private/s.txt\n"
    data = snapshot(member("run.sh", script, mode=0o755))
    status, body = real.run(real.run_id, {"command": ["sh", "run.sh"], "network": "none",
                                          "timeout": 60, "outputs": ["out/**"]}, data=data)
    assert status == 200
    final = json.loads(frames(body)[-1][1])
    assert (final["exit_status"], final["outcome"], final["clean"]) == (0, "exited", True)
    assert final["outputs"]["files"] == 1 and final["outputs"]["error"] == "", final["outputs"]
    status, body = real.call("GET", f"/v1/runs/{real.run_id}/outputs", ticket=real.ticket(real.run_id))
    assert status == 200
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        outputs = {info.name: (archive.extractfile(info).read(), info.mode & 0o777) for info in archive}
    assert outputs == {"out/private/s.txt": (b"secret\n", 0o600)}


@needs_run_image
def test_real_disconnect_removes_the_container(real):
    connection = socket.create_connection(("127.0.0.1", real.port), timeout=30)
    request = {"command": ["sh", "-c", "echo started; sleep 120"], "network": "none"}
    connection.sendall(head(real, real.run_id, len(SMALL), request) + SMALL)
    found = b""
    while b"started\n" not in found:
        data = connection.recv(65536)
        assert data, found
        found += data
    assert _docker("ps", "--quiet", "--filter", f"name=^vrun-{real.run_id}$").strip()
    # Docker keeps no log of the output: it is only ever read from the attached stream.
    assert _docker("inspect", "--format", "{{.HostConfig.LogConfig.Type}}", f"vrun-{real.run_id}").strip() == "none"
    connection.close()
    record = real.wait(real.run_id)
    assert (record.outcome, record.clean) == ("cancelled", True)
    assert _docker("ps", "--all", "--quiet", "--filter", f"name=^vrun-{real.run_id}$").strip() == ""


@needs_run_image
def test_real_tree_far_deeper_than_a_path_can_name_is_removed_and_reported_clean(real):
    script = b"import os\nfor _ in range(2500):\n    os.mkdir('d')\n    os.chdir('d')\nopen('f', 'w').close()\nprint('made')\n"
    status, body = real.run(real.run_id, {"command": ["python3", "deep.py"], "network": "none", "timeout": 60,
                                          "outputs": ["d/**"]}, data=snapshot(member("deep.py", script)))
    found = frames(body)
    final = json.loads(found[-1][1])
    assert status == 200 and b"made" in b"".join(payload for kind, payload in found if kind == b"O")
    assert (found[-1][0], final["exit_status"], final["clean"]) == (b"X", 0, True), final
    assert final["outputs"] is not None     # packed or reported, never a crash
    real.call("GET", f"/v1/runs/{real.run_id}/outputs", ticket=real.ticket(real.run_id))
    assert real.service._active == 0
