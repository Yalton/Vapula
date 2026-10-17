"""Agent pictures: WebP or PNG only, checked by their own headers, stored by content hash.

The browser crops and encodes 256x256 WebP (PNG where WebP encoding is
missing). The server trusts none of that: it checks the magic bytes, parses
the image header for the size, and caps the decoded bytes.
"""

from __future__ import annotations

import base64
import binascii
import struct
from pathlib import Path

from fleet import settings as fleet_settings

MAX_BYTES = 512 * 1024
MAX_SIDE = 1024
# The upload is base64 in JSON: 4/3 of the picture plus room for the wrapper.
MAX_BODY = (MAX_BYTES * 4) // 3 + 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
TYPES = {"webp": "image/webp", "png": "image/png"}


class AvatarError(ValueError):
    pass


def decode(payload) -> bytes:
    """The picture bytes in an upload body {"image": "<base64>"} (a data: URL prefix is allowed)."""
    data = payload.get("image") if isinstance(payload, dict) else None
    if not isinstance(data, str) or not data:
        raise AvatarError("image must be a base64 picture")
    if data.startswith("data:"):
        data = data.partition(",")[2]
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise AvatarError("image is not valid base64") from None
    if not raw:
        raise AvatarError("the picture is empty")
    if len(raw) > MAX_BYTES:
        raise AvatarError("the picture is larger than 512 KB")
    return raw


def _webp_size(data):
    chunk = data[12:16]
    if chunk == b"VP8X":
        return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
    if chunk == b"VP8 ":
        if data[23:26] != b"\x9d\x01\x2a":
            raise AvatarError("not a valid WebP picture")
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if chunk == b"VP8L":
        if data[20] != 0x2F:
            raise AvatarError("not a valid WebP picture")
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    raise AvatarError("not a valid WebP picture")


def image_info(data) -> tuple[str, int, int]:
    """(kind, width, height) from the picture's own header; AvatarError for anything else."""
    if data[:8] == PNG_MAGIC and len(data) >= 24 and data[12:16] == b"IHDR":
        kind, (width, height) = "png", struct.unpack(">II", data[16:24])
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        kind, (width, height) = "webp", _webp_size(data)
    else:
        raise AvatarError("only WebP or PNG pictures are accepted")
    if not (1 <= width <= MAX_SIDE and 1 <= height <= MAX_SIDE):
        raise AvatarError(f"the picture must be at most {MAX_SIDE}x{MAX_SIDE}")
    return kind, width, height


def store(directory, agent_id, data) -> str:
    """Check and write one picture; return its file name (<id>-<hash>.<kind>)."""
    kind, _, _ = image_info(data)
    name = fleet_settings.avatar_name(agent_id, data, kind)
    fleet_settings.write_avatar(directory, name, data)
    return name


def prune(directory, keep) -> None:
    """Remove avatar files no agent references; anything not named like an avatar is left alone."""
    try:
        entries = list(Path(directory).iterdir())
    except FileNotFoundError:
        return
    for path in entries:
        if fleet_settings.AVATAR.fullmatch(path.name) and path.name not in keep:
            path.unlink(missing_ok=True)


def read(directory, name):
    """(bytes, content type) of one stored picture, or None for any name that is not one."""
    if not fleet_settings.AVATAR.fullmatch(name):
        return None
    path = Path(directory) / name
    if path.is_symlink() or not path.is_file():
        return None
    return path.read_bytes(), TYPES[name.rsplit(".", 1)[1]]
