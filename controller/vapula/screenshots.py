"""Read one bounded browser screenshot from a stopped worker checkout."""

from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
import stat

from PIL import Image, UnidentifiedImageError

MAX_BYTES = 4 * 1024 * 1024
MAX_SIDE = 4096
MAX_PIXELS = 16_000_000
Image.MAX_IMAGE_PIXELS = MAX_PIXELS


class ScreenshotError(ValueError):
    pass


def read(workspace: str | Path, attempt_id: int):
    """Return (PNG, width, height), None if absent; reject untrusted files.

    Directory descriptors and O_NOFOLLOW prevent a worker from redirecting the
    controller to a host file between path checks and the read.
    """
    try:
        root = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        cache = os.open(".fleet-cache", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        try:
            directory = os.open("screenshots", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=cache)
            try:
                try:
                    fd = os.open(f"{attempt_id}.png", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=directory)
                except FileNotFoundError:
                    return None
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise ScreenshotError("screenshot is not a regular file")
                    chunks, size = [], 0
                    while size <= MAX_BYTES:
                        chunk = os.read(fd, min(64 * 1024, MAX_BYTES + 1 - size))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        size += len(chunk)
                    data = b"".join(chunks)
                finally:
                    os.close(fd)
            finally:
                os.close(directory)
        finally:
            os.close(cache)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ScreenshotError("screenshot path is unsafe") from exc
    finally:
        os.close(root)
    return (data, *check_png(data))


def check_png(data: bytes):
    """(width, height) of a still PNG within the size limits; raises ScreenshotError otherwise."""
    if len(data) > MAX_BYTES:
        raise ScreenshotError("screenshot is larger than 4 MiB")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format != "PNG" or getattr(image, "n_frames", 1) != 1:
                raise ScreenshotError("screenshot must be a still PNG")
            width, height = image.size
            if not (1 <= width <= MAX_SIDE and 1 <= height <= MAX_SIDE
                    and width * height <= MAX_PIXELS):
                raise ScreenshotError("screenshot dimensions are too large")
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
    except (OSError, ValueError, UnidentifiedImageError) as exc:
        raise ScreenshotError("screenshot is not a valid PNG") from exc
    return width, height
