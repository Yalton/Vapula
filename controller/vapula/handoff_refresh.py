"""Bring the strict handoff pilot's plugin and image up to date with this release (vap-4976).

deploy.sh runs this on the host when vapula.service names a handoff configuration
(VAPULA_HANDOFF_CONFIG). Both used to be copied and built by hand, and went stale: the
image still set HOME=/home/openhands after workers moved to /home/worker, so OpenCode
could not start.

* The plugin source replaces the configured ``pluginDir``.
* The image is rebuilt from adapters/opencode-vapula/strict-image.Dockerfile around
  the OpenCode binary of the configured image, so the OpenCode version stays as the
  operator chose it. A build with the same layers and configuration changes nothing:
  under the containerd image store each build gets a new id even then.
* The configuration names the new image only while no container runs the old one: a
  running recipient is checked against the configured image after a restart, and a
  mismatch would leave its handoff uncertain. Such an update waits for the next deploy.

Usage: python3 -m vapula.handoff_refresh CONFIG PLUGIN_SRC DOCKERFILE
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

IMAGE_TAG = "vapula-opencode-handoff:strict"
BINARY = "/usr/local/bin/opencode"
SKIP = shutil.ignore_patterns("node_modules", "*.test.js", "tests", ".*")


def _docker(*args, run=subprocess.run):
    return run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()


def refresh_plugin(source, target):
    """Replace *target* with a copy of *source*, leaving a whole directory at every moment."""
    source, target = Path(source), Path(target)
    staged = target.with_name(target.name + ".new")
    old = target.with_name(target.name + ".old")
    for leftover in (staged, old):
        shutil.rmtree(leftover, ignore_errors=True)
    shutil.copytree(source, staged, ignore=SKIP)
    if target.exists():
        target.rename(old)
    staged.rename(target)
    shutil.rmtree(old, ignore_errors=True)


def build_image(current, dockerfile, *, run=subprocess.run):
    """The id of the strict image built around *current*'s OpenCode binary."""
    with tempfile.TemporaryDirectory(prefix="vapula-opencode-image.") as context:
        container = _docker("create", current, run=run)
        try:
            _docker("cp", f"{container}:{BINARY}", str(Path(context) / "opencode"), run=run)
        finally:
            _docker("rm", container, run=run)
        return _docker("build", "-q", "-f", str(dockerfile), "-t", IMAGE_TAG, context, run=run)


def _content(image, *, run=subprocess.run):
    return _docker("image", "inspect", "--format", "{{json .RootFS.Layers}} {{json .Config}}", image, run=run)


def refresh(config_path, plugin_src, dockerfile, *, run=subprocess.run, now=time.time):
    """Refresh the plugin and image; returns a line for the deploy log."""
    config_path = Path(config_path)
    settings = json.loads(config_path.read_text())
    refresh_plugin(plugin_src, settings["pluginDir"])
    current = _docker("image", "inspect", "--format", "{{.Id}}", settings["image"], run=run)
    built = build_image(current, dockerfile, run=run)
    if built == current or _content(built, run=run) == _content(current, run=run):
        return f"handoff pilot: plugin refreshed; image {current[:19]} is current"
    if _docker("ps", "-q", "--filter", f"ancestor={current}", run=run):
        return (f"handoff pilot: plugin refreshed; image {built[:19]} built but not used yet: "
                f"a container still runs {current[:19]}; the next deploy switches")
    backup = config_path.with_name(f"{config_path.name}.bak-{int(now())}")
    shutil.copy2(config_path, backup)
    settings["image"] = built
    staged = config_path.with_name(config_path.name + ".tmp")
    staged.write_text(json.dumps(settings, indent=2) + "\n")
    os.chmod(staged, config_path.stat().st_mode & 0o777)
    staged.replace(config_path)
    return f"handoff pilot: plugin refreshed; image {current[:19]} -> {built[:19]} (old config {backup.name})"


def main(argv=None):
    config_path, plugin_src, dockerfile = (argv or sys.argv[1:])
    print(refresh(config_path, plugin_src, dockerfile))


if __name__ == "__main__":
    main()
