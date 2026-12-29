"""The disk Docker keeps its volumes on: where it is and what is free there. Standard library only."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Optional, Sequence

from . import execute as ex

log = logging.getLogger("vapula_runner")

DOCKER_ROOT_TIMEOUT = 20        # the one question at start-up where Docker keeps its data


def docker_root(docker: Sequence[str]) -> Optional[Path]:
    """Where Docker says it keeps its data, or None when it does not say or names no directory
    of this machine whose free space can be read. One bounded call; never raises."""
    try:
        done = ex._docker_call(docker, ["info", "--format", "{{.DockerRootDir}}"], DOCKER_ROOT_TIMEOUT)
        said = done.stdout.strip() if done.returncode == 0 else ""
        if said and "\n" not in said and len(said) < 4096 and os.path.isabs(said) and os.path.isdir(said):
            shutil.disk_usage(said)
            return Path(said)
    except Exception as error:
        log.warning("Docker did not say where it keeps its data (%s)", type(error).__name__)
    return None


def free(place: Path) -> Optional[int]:
    """The bytes free on the disk *place* is on, or None when that cannot be read."""
    try:
        return shutil.disk_usage(place).free
    except Exception:       # whatever it was, the caller decides what not knowing means
        return None
