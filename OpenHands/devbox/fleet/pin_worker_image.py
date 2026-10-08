"""Keep the image used by a running Messenger launchable across a deploy."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


PIN = "fleet-worker:messenger-active"


def pin_active_image(*, proc_root=Path("/proc"), run=subprocess.run):
    """Tag Messenger's live image before deploy replaces fleet-worker:latest.

    worker-image.env can already name a newer image when a prior deploy left
    Messenger running, so the process environment is the source of truth.
    """
    active = run(["systemctl", "--user", "is-active", "--quiet", "fleet-messenger.service"])
    if active.returncode in (3, 4):  # inactive or not installed yet
        return None
    if active.returncode:
        raise RuntimeError(f"cannot determine whether Messenger is active (systemctl exit {active.returncode})")
    shown = run(["systemctl", "--user", "show", "-p", "MainPID", "--value",
                 "fleet-messenger.service"], capture_output=True, text=True, check=True)
    pid = shown.stdout.strip()
    if not pid.isdecimal() or int(pid) == 0:
        raise RuntimeError("active Messenger has no readable MainPID")
    entries = (proc_root / pid / "environ").read_bytes().split(b"\0")
    images = [entry.split(b"=", 1)[1] for entry in entries if entry.startswith(b"FLEET_AGENT_IMAGE=")]
    image = os.fsdecode(images[-1]) if images else "fleet-worker:latest"
    if not image:
        raise RuntimeError("active Messenger has an empty FLEET_AGENT_IMAGE")
    run(["docker", "tag", image, PIN], check=True)
    return image


def main():
    try:
        image = pin_active_image()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"cannot preserve Messenger worker image before build: {exc}", file=sys.stderr)
        return 1
    if image:
        print(f"preserved running Messenger image as {PIN}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
