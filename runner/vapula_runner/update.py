"""The runner updates itself from the controller (vap-mqap.2).

controller/deploy.sh leaves the runner of each deployed commit on the
controller host as a bundle (bundle.py), and the controller names its hashes
in every heartbeat answer. A runner whose configuration has `self_update`
and whose code or run images differ waits until it has no run, takes no new
one, and then:

1. downloads the bundle (GET /api/v1/compute/runner/bundle?code_hash=..., with
   its token; the controller refuses it when it now has another);
2. unpacks it into a fresh directory under its work root and checks that
   what it unpacked has the code and images hashes the controller named, so
   a bundle cut short or swapped is never installed;
3. runs that bundle's own `install.sh install --no-start` with this
   interpreter, adding `--build-images` when the images differ and
   `--no-fence` when this host has none; the configuration is kept;
4. exits, and systemd starts the new code (Restart=on-failure).

A runner restart cancels every run (KillMode=process: the runner's SIGTERM
handler cancels them), which is why nothing here happens while a run is
going. A failed update is logged, reported in the heartbeats, and tried again
for the same hashes only after RETRY_SECONDS.

Standard library only.
"""

from __future__ import annotations

import io
import logging
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

from . import bundle

log = logging.getLogger("vapula_runner.update")

BUNDLE_PATH = "/runner/bundle"
MAX_BUNDLE_BYTES = 64 << 20         # a runner bundle is well under 1 MiB; this bounds a bad answer
MAX_UNPACKED_BYTES = 256 << 20      # and what it unpacks to, before anything is written
RETRY_SECONDS = 600                 # a failed update (a deploy half done, the network) is tried again
INSTALL_TIMEOUT_SECONDS = 3600      # building every run image from scratch can take a while
MAX_ERROR = 300

Fetch = Callable[[str, int], bytes]           # (path, the most bytes) -> the body; raises on failure
Run = Callable[..., "subprocess.CompletedProcess[str]"]


class UpdateError(Exception):
    """An update that did not happen; the message is fit for the log and the controller."""


def install_command(root: Path, python: str, build_images: bool, fence: bool) -> Sequence[str]:
    command = ["bash", str(root / "install.sh"), "install", "--python", python, "--no-start"]
    if build_images:
        command.append("--build-images")
    if not fence:
        command.append("--no-fence")
    return command


def unpack(data: bytes, into: Path) -> None:
    """Unpack a bundle with tarfile's "data" filter: no links out, no device files, no absolute
    paths and no path that climbs out of *into*."""
    if not hasattr(tarfile, "data_filter"):     # a Python before 3.12 or an old 3.8-3.11 release
        raise UpdateError("this Python cannot unpack a bundle safely (no tarfile data filter)")
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            if sum(member.size for member in tar.getmembers()) > MAX_UNPACKED_BYTES:
                raise UpdateError(f"the bundle unpacks to more than {MAX_UNPACKED_BYTES >> 20} MiB")
            tar.extractall(into, filter="data")
    except (tarfile.TarError, OSError, EOFError) as error:
        raise UpdateError(f"the bundle could not be unpacked ({type(error).__name__})") from None


def apply(fetch: Fetch, want_code: str, want_images: str, build_images: bool, *, work_root: str,
          fence: bool, python: str = sys.executable, run: Run = subprocess.run,
          timeout: float = INSTALL_TIMEOUT_SECONDS) -> None:
    """Download, check and install the runner named *want_code* (and *want_images*, when given).
    UpdateError when it was not installed; on return the new code is in place and the runner
    should exit to start it."""
    for left in Path(work_root).glob("update-*"):      # what an update cut short left behind
        shutil.rmtree(left, ignore_errors=True)
    try:
        data = fetch(f"{BUNDLE_PATH}?code_hash={want_code}", MAX_BUNDLE_BYTES)
    except Exception as error:      # the fetch says why; never with the token
        raise UpdateError(f"the bundle could not be downloaded: {error}") from None
    with tempfile.TemporaryDirectory(prefix="update-", dir=work_root) as staging:
        root = Path(staging)
        unpack(data, root)
        got = bundle.code_hash(root)
        if got != want_code:
            raise UpdateError(f"the bundle has hash {got[:12] or 'none'}, not {want_code[:12]}: not installed")
        images = bundle.images_hash(root)
        if want_images and images != want_images:
            raise UpdateError(f"the bundle has images {images[:12]}, not {want_images[:12]}: not installed")
        command = install_command(root, python, build_images, fence)
        log.info("installing runner %s%s", want_code[:12], " and building the run images" if build_images else "")
        try:
            done = run(command, cwd=staging, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise UpdateError(f"install.sh did not finish in {int(timeout)} s") from None
        except OSError as error:
            raise UpdateError(f"install.sh could not be started ({type(error).__name__})") from None
        if done.returncode != 0:
            last = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or [""]
            raise UpdateError(f"install.sh failed with status {done.returncode}: {last[0][:MAX_ERROR]}")


class Updates:
    """When to update: the hashes the controller wants, against what this runner has.

    `wanted()` takes each heartbeat answer's "runner" object; `due()` says whether an update
    should start now; `failed()` and `error` keep a failure from being tried again in a loop."""

    def __init__(self, enabled: bool, have_code: str, have_images: str,
                 clock: Callable[[], float] = time.monotonic):
        self.enabled = enabled
        self._clock = clock
        self.have_code = have_code
        self.have_images = have_images
        self.want_code = ""
        self.want_images = ""
        self.error = ""
        self._failed_for: Optional[tuple] = None
        self._failed_at = 0.0
        self.running = False

    def wanted(self, answer) -> None:
        if isinstance(answer, dict):
            code, images = answer.get("code_hash"), answer.get("images_hash")
            self.want_code = code if isinstance(code, str) else ""
            self.want_images = images if isinstance(images, str) else ""

    def build_images(self) -> bool:
        return bool(self.want_images) and self.want_images != self.have_images

    def due(self) -> bool:
        if not self.enabled or self.running or not self.want_code or not self.have_code:
            return False
        if self.want_code == self.have_code and not self.build_images():
            return False
        return self._failed_for != self.target() or self._clock() - self._failed_at >= RETRY_SECONDS

    def target(self) -> tuple:
        """(code, images) wanted now; an update takes this once and keeps it to the end."""
        return self.want_code, self.want_images

    def failed(self, target: tuple, why: str) -> None:
        """The update to *target* failed: not tried again for RETRY_SECONDS."""
        self._failed_for, self._failed_at = target, self._clock()
        self.error = why[:MAX_ERROR]
