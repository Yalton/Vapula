"""Keep the digest-pinned images the controller runs on the host after a deploy.

An image pulled by digest alone has no tag, so `docker image prune` counts it
as dangling and deletes it. deploy.sh prunes after each worker-image build;
this then pulls every pinned image back and tags it, so the host is ready for
the next scan and a later prune leaves the image alone.
"""

from __future__ import annotations

import subprocess
import sys

# Through maintenance: importing maintenance_go first is a circular import.
from . import isolation, maintenance

# Every digest-pinned image constant in fleet/ (tests/test_fleet_pinned_images.py checks).
# Bumping a digest leaves the old fleet-pinned/ tag holding the old image; remove it by hand.
PINNED = (maintenance.GO_IMAGE,)


def tag_for(image):
    """fleet-pinned/<name>:<digest prefix>, a tag that names the exact image."""
    name, digest = image.split("@sha256:", 1)
    name = name.rsplit("/", 1)[-1].split(":", 1)[0]
    return f"fleet-pinned/{name}:{digest[:12]}"


def keep(images=PINNED, docker="docker"):
    """Pull each image unless present, then tag it. Raises on any failure."""
    for image in images:
        isolation.pull_missing(image, docker)
        subprocess.run([docker, "tag", image, tag_for(image)], text=True, capture_output=True,
                       check=True, timeout=60)


def main():
    try:
        keep()
    except isolation.InfrastructureError as exc:
        print(f"cannot keep a pinned image: {exc}", file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", "") or exc
        print(f"cannot tag a pinned image: {detail}", file=sys.stderr)
        return 1
    print("pinned images: " + " ".join(tag_for(image) for image in PINNED))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
