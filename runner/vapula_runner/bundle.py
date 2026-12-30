"""The runner bundle: what of runner/ a pool host runs, and a hash of it.

A pool host and the controller compute the same hash from the same files, so
the controller can tell which hosts run an older runner (vap-mqap). The hash
covers the runner's code, its systemd unit, install.sh and the run images'
build contexts; tests, caches and Markdown are left out, so a change to them
does not mark every host stale.

An installed runner checks a new bundle with its own, older copy of these
functions. What is left out must therefore be left out of the bundle itself
(`_skipped`), not only of one hash: a file that is packed but not counted gives
the older runner another hash, and it refuses the bundle for good (vap-6h9g).

    python3 -m vapula_runner.bundle hash DIR          # code hash of DIR
    python3 -m vapula_runner.bundle images-hash DIR   # hash of DIR/images
    python3 -m vapula_runner.bundle pack DIR OUT.tar.gz
"""

import gzip
import hashlib
import io
import os
import sys
import tarfile
from pathlib import Path
from typing import List

# What install.sh copies to the host, less README.md.
PARTS = ("vapula_runner", "systemd", "images", "install.sh")
IMAGES_HASH_FILE = "images.sha256"


def _skipped(rel: Path) -> bool:
    return any(p == "__pycache__" or p == "tests" for p in rel.parts) or rel.suffix in (".pyc", ".pyo", ".md")


def files(root: Path, parts=PARTS) -> List[Path]:
    """The bundle's files under root, as paths relative to it, sorted."""
    out = []
    for part in parts:
        top = root / part
        if top.is_file():
            out.append(Path(part))
            continue
        if not top.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames.sort()
            for name in filenames:
                rel = (Path(dirpath) / name).relative_to(root)
                if not _skipped(rel) and (root / rel).is_file():
                    out.append(rel)
    return sorted(out, key=lambda p: p.as_posix())


def _digest(root: Path, rels: List[Path]) -> str:
    h = hashlib.sha256()
    for rel in rels:
        h.update(rel.as_posix().encode() + b"\0")
        h.update(hashlib.sha256((root / rel).read_bytes()).hexdigest().encode() + b"\n")
    return h.hexdigest()


def code_hash(root: Path) -> str:
    """The hash of the whole bundle under root; "" when root holds none of it."""
    rels = files(Path(root))
    return _digest(Path(root), rels) if rels else ""


def images_hash(root: Path) -> str:
    """The hash of the run images' build contexts under root/images."""
    rels = files(Path(root), ("images",))
    return _digest(Path(root), rels) if rels else ""


def built_images_hash(code_dir: Path) -> str:
    """The images hash install.sh recorded when it last built the images, or ""."""
    try:
        return (Path(code_dir) / IMAGES_HASH_FILE).read_text().strip()
    except OSError:
        return ""


def pack(root: Path, out: Path) -> str:
    """Write the bundle as a gzip tar with fixed metadata; return its code hash."""
    root = Path(root)
    buf = io.BytesIO()
    # mtime=0: the gzip header would otherwise carry the time of the pack.
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode="w") as tar:
        for rel in files(root):
            data = (root / rel).read_bytes()
            info = tarfile.TarInfo(rel.as_posix())
            info.size = len(data)
            info.mode = 0o755 if os.access(root / rel, os.X_OK) else 0o644
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    Path(out).write_bytes(buf.getvalue())
    return code_hash(root)


def _main(argv: List[str]) -> int:
    if len(argv) == 2 and argv[0] == "hash":
        print(code_hash(Path(argv[1])))
        return 0
    if len(argv) == 2 and argv[0] == "images-hash":
        print(images_hash(Path(argv[1])))
        return 0
    if len(argv) == 3 and argv[0] == "pack":
        print(pack(Path(argv[1]), Path(argv[2])))
        return 0
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
