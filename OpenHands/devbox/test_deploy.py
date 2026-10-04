"""deploy.sh ordering and broker-restart policy, run against fake ssh/scp."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

SRC = Path(__file__).parent
FAKE_SSH = textwrap.dedent("""\
    #!/usr/bin/env python3
    import hashlib, os, sys
    from pathlib import Path
    state = Path(os.environ["FAKE_STATE"])
    command = sys.argv[-1]
    with open(state / "log", "a") as log:
        log.write(command.replace("\\n", " ") + "\\n")
    if not sys.stdin.isatty():
        sys.stdin.buffer.read()
    if "is-enabled" in command and "agent-fleet-scan.timer" in command:
        print(os.environ.get("FAKE_TIMER", "enabled active"))
        sys.exit(0)
    if "is-active" in command:
        sys.exit(0 if os.environ["FAKE_ACTIVE"] == "yes" else 3)
    if "| sha256sum" in command:
        seen = state / "fingerprints"
        count = int(seen.read_text()) if seen.exists() else 0
        seen.write_text(str(count + 1))
        print(os.environ["FAKE_BEFORE"] if count == 0 else os.environ["FAKE_AFTER"])
    elif command.startswith("sudo sha256sum "):
        relative = command.split()[2].split("/controller/", 1)[1]
        digest = hashlib.sha256((Path(os.environ["FAKE_SRC"]) / relative).read_bytes()).hexdigest()
        print(f"{digest}  {relative}")
    elif "enable fleet-messenger.service" in command:
        print("messenger: enabled")
    elif "docker ps" in command and "fleet-worker-" not in command:
        print(os.environ.get("FAKE_DIRECT", ""))
    elif "docker ps" in command:
        print(os.environ["FAKE_WORKERS"])
    elif "network inspect -f" in command:
        print(os.environ.get("FAKE_ICC", "false"))
""")
FAKE_NPM = "#!/bin/sh\nmkdir -p dist\n"
FAKE_SCP = "#!/bin/sh\necho \"scp $*\" >> \"$FAKE_STATE/log\"\n"


class DeployTests(unittest.TestCase):
    def deploy(self, *, active="yes", before="a", after="b", workers="", direct="", icc="false",
               ok=True, script=None, timer="enabled active"):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            for name, body in (("ssh", FAKE_SSH), ("scp", FAKE_SCP), ("npm", FAKE_NPM)):
                (bin_dir / name).write_text(body)
                (bin_dir / name).chmod(0o755)
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_STATE": tmp,
                   "FAKE_SRC": str(SRC), "FAKE_ACTIVE": active, "FAKE_BEFORE": before,
                   "FAKE_AFTER": after, "FAKE_WORKERS": workers, "FAKE_DIRECT": direct,
                   "FAKE_ICC": icc, "FAKE_TIMER": timer}
            result = subprocess.run(["bash", str(script or SRC / "deploy.sh")], env=env, text=True,
                                    capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
            log_path = Path(tmp) / "log"
            log = log_path.read_text().splitlines() if log_path.exists() else []
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result, log

    @staticmethod
    def index(log, needle):
        return next(i for i, line in enumerate(log) if needle in line)

    def test_an_existing_network_that_allows_worker_traffic_stops_the_deploy(self):
        result, log = self.deploy(icc="true", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fleet-workers allows inter-container traffic", result.stderr)
        self.assertFalse([line for line in log if "docker build" in line
                          or "enable --now agent-fleet-scan.timer" in line])

    def test_image_and_broker_come_before_the_scan_timer(self):
        _, log = self.deploy()
        build = self.index(log, "docker build")
        broker = self.index(log, "enable --now fleet-broker.service")
        timer = self.index(log, "enable --now agent-fleet-scan.timer")
        self.assertLess(build, broker)
        self.assertLess(broker, timer)
        self.assertIn("python3 -m fleet.image_smoke", log[build])
        self.assertLess(log[build].index("docker build"),
                        log[build].index("python3 -m fleet.image_smoke"))
        self.assertLess(log[build].index("python3 -m fleet.image_smoke"),
                        log[build].index("worker-image.env"))

    def test_isolated_worker_network_is_created_before_the_image_and_scan_timer(self):
        _, log = self.deploy()
        network = self.index(log, "docker network create --driver bridge "
                                  "-o com.docker.network.bridge.enable_icc=false fleet-workers")
        self.assertIn("docker network inspect fleet-workers", log[network])
        self.assertLess(network, self.index(log, "docker build"))
        self.assertLess(network, self.index(log, "enable --now agent-fleet-scan.timer"))

    def test_changed_broker_restarts_only_with_no_workers_running(self):
        result, log = self.deploy(before="a", after="b", workers="")
        self.assertTrue(any("restart fleet-broker.service" in line for line in log))
        result, log = self.deploy(before="a", after="b", workers="abc123")
        self.assertFalse(any("restart fleet-broker.service" in line for line in log))
        self.assertIn("restart pending", result.stderr)

    def test_unchanged_broker_is_never_restarted(self):
        result, log = self.deploy(before="same", after="same")
        self.assertFalse(any("restart fleet-broker.service" in line for line in log))
        self.assertFalse(any("name=^fleet-worker-" in line for line in log))
        self.assertIn("broker unchanged", result.stdout)

    def test_registry_dir_is_private_and_retired_fleet_view_is_removed(self):
        _, log = self.deploy()
        dirs = self.index(log, "agent-fleet/view")
        self.assertIn("-m 0700", log[dirs])
        self.assertNotIn(".fleet-view", log[dirs])
        cleanup = self.index(log, "fleet-view.service")
        line = log[cleanup]
        self.assertIn("if [ -f $unit ]", line)
        self.assertLess(line.index("disable --now fleet-view.service"), line.index("rm -f $unit"))
        self.assertLess(line.index("rm -f $unit"), line.index("daemon-reload"))
        self.assertIn("/controller/fleet/native_canvas.py", line)
        self.assertFalse([entry for entry in log if "restart fleet-view.service" in entry
                          or "install -m 0644 /tmp/fleet-view.service" in entry])

    def test_deploy_no_longer_touches_the_canvas_api(self):
        script = (SRC / "deploy.sh").read_text()
        self.assertNotIn("canvas-extension", script)
        self.assertNotIn("X-Session-API-Key", script)
        self.assertNotIn('scp "$SRC/fleet-view.service"', script)

    def test_first_install_starts_without_a_restart(self):
        result, log = self.deploy(active="no", before="a", after="b")
        self.assertTrue(any("enable --now fleet-broker.service" in line for line in log))
        self.assertFalse(any("restart fleet-broker.service" in line for line in log))

    def test_messenger_modules_ui_and_unit_are_shipped_and_started_only_when_configured(self):
        script = (SRC / "deploy.sh").read_text()
        self.assertIn("'messenger/*.py'", script)
        _, log = self.deploy()
        staged = self.index(log, "cat > /tmp/fleet-deploy.tar")
        self.assertTrue(any(line.startswith("sudo sha256sum ") and
                            line.endswith("/controller/messenger/engine.py") for line in log))
        self.assertTrue(any("py_compile" in line and "/messenger/engine.py" in line for line in log))
        self.assertNotIn("playwright-backend", script)
        self.assertIn("messenger-ui/dist", script)
        ui = self.index(log, "agent-fleet/messenger-ui")
        unit = self.index(log, "fleet-messenger.service")
        deps = self.index(log, "uv pip install --python")
        self.assertLess(staged, ui)
        self.assertLess(deps, ui)
        self.assertLess(ui, unit)
        start = next(line for line in log if "enable fleet-messenger.service" in line)
        self.assertIn("if [ -f $HOME/.config/agent-fleet/messenger.json ]", start)
        self.assertIn("not started", start)

    def test_scan_timer_keeps_its_pre_deploy_state(self):
        cases = {"new": "systemctl --user enable --now agent-fleet-scan.timer",
                 "enabled active": "systemctl --user enable --now agent-fleet-scan.timer",
                 "enabled inactive": "systemctl --user enable agent-fleet-scan.timer",
                 "disabled active": "systemctl --user start agent-fleet-scan.timer"}
        for state, expected in cases.items():
            with self.subTest(state=state):
                result, log = self.deploy(timer=state)
                install = self.index(log, "install -m 0644 /tmp/agent-fleet-scan.timer")
                self.assertTrue(log[install].endswith(expected), log[install])
                self.assertLess(self.index(log, "is-enabled --quiet $unit"),
                                self.index(log, "cat > /tmp/fleet-deploy.tar"))

    def test_a_paused_scan_timer_stays_paused(self):
        result, log = self.deploy(timer="disabled inactive")
        install = log[self.index(log, "install -m 0644 /tmp/agent-fleet-scan.timer")]
        self.assertNotIn("enable", install.split("daemon-reload", 1)[1])
        self.assertNotIn("start", install.split("daemon-reload", 1)[1])
        self.assertIn("left stopped", result.stderr)

    def test_unreadable_scan_timer_state_stops_the_deploy_before_staging(self):
        result, log = self.deploy(timer="", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not read agent-fleet-scan.timer state", result.stderr)
        self.assertFalse([line for line in log if "fleet-deploy.tar" in line])

    def test_untracked_modules_are_never_shipped(self):
        probe = SRC / "fleet" / f"untracked_probe_{os.getpid()}.py"
        probe.write_text("")
        self.addCleanup(probe.unlink, missing_ok=True)
        _, log = self.deploy()
        self.assertFalse([line for line in log if probe.name in line])
        self.assertTrue(any(line.startswith("sudo sha256sum ") and line.endswith("/controller/fleet/isolation.py")
                            for line in log))

    def test_deploy_outside_a_git_checkout_fails_before_touching_the_host(self):
        with tempfile.TemporaryDirectory() as copy:
            script = Path(copy) / "deploy.sh"
            script.write_text((SRC / "deploy.sh").read_text())
            result, log = self.deploy(ok=False, script=script)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must run from a git checkout", result.stderr)
        self.assertEqual(log, [])

    def test_messenger_restarts_only_with_no_direct_workers_running(self):
        result, log = self.deploy(direct="")
        self.assertLess(self.index(log, "enable fleet-messenger.service"),
                        self.index(log, "systemctl --user restart fleet-messenger.service"))
        self.assertIn("messenger restarted", result.stdout)
        result, log = self.deploy(direct="abc123")
        self.assertFalse([line for line in log if "restart fleet-messenger.service" in line])
        self.assertIn("messenger restart pending", result.stderr)

    def test_messenger_unit_is_a_plain_lan_service_without_test_overrides(self):
        unit = (SRC / "fleet-messenger.service").read_text()
        self.assertNotIn("FLEET_MESSENGER_SKIP_WRITE_CHECK", unit)
        self.assertIn("FLEET_MESSENGER_PORT=8800", unit)
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("-m messenger", unit)
        self.assertIn("messenger-venv/bin/python", unit)
        self.assertIn("FLEET_GITEA_TOKEN_FILE=%h/.config/agent-fleet/messenger-gitea-token", unit)
        self.assertIn("Environment=FLEET_MESSENGER_BEADS_DIR=%h/agent-fleet/beads/messenger", unit)
        self.assertIn("Environment=BD_BIN=%h/.local/bin/bd", unit)


if __name__ == "__main__":
    unittest.main()
