"""deploy.sh ordering and broker-restart policy, run against fake ssh/scp."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

SRC = Path(__file__).resolve().parents[1]
UNITS = SRC / "systemd"
SCRIPTS = SRC / "scripts"
FAKE_SSH_SH = textwrap.dedent("""\
    #!/bin/sh
    for cmd in "$@"; do :; done
    case "$cmd" in
      "sha256sum "*)
        printf '%s\\n' "$cmd" >> "$FAKE_STATE/log"
        set -- $cmd
        rel="${2#*/controller/}"
        digest=$(sha256sum "$FAKE_SRC/$rel")
        printf '%s  %s\\n' "${digest%% *}" "$rel"
        exit 0
        ;;
    esac
    exec python3 "$(dirname "$0")/_fake_ssh.py" "$@"
""")
FAKE_SSH = textwrap.dedent("""\
    #!/usr/bin/env python3
    import hashlib, os, sys
    from pathlib import Path
    state = Path(os.environ["FAKE_STATE"])
    command = sys.argv[-1]
    with open(state / "log", "a") as log:
        log.write(command.replace("\\n", " ") + "\\n")
    if not sys.stdin.isatty():
        data = sys.stdin.buffer.read()
        if "docker build" in command:
            (state / "build-context.tar").write_bytes(data)
    if "! -user" in command and "-print -quit" in command:
        print(os.environ.get("FAKE_OWNERSHIP", "own"))
        sys.exit(0)
    if "restart fleet-broker.service" in command and "docker ps" in command:
        # The broker check-and-restart runs as real shell against fake
        # docker/systemctl, so its fail-closed branches are exercised.
        import subprocess
        sys.exit(subprocess.run(["bash", "-c", command]).returncode)
    if "bash /tmp/fleet-broker-restart.sh" in command:
        sys.exit(int(os.environ.get("FAKE_BROKER_RESTART_RC", "0")))
    if "DEPLOYED.json" in command and command.lstrip().startswith("cat "):
        print(os.environ.get("FAKE_STAMP", ""))
        sys.exit(0)
    if "install-ui-managed" in command:
        print("yes" if os.environ.get("FAKE_UI_INSTALL") else "no")
        sys.exit(0)
    if "install.env.pending" in command and "then echo pending" in command:
        print("pending" if os.environ.get("FAKE_UI_INSTALL") else "active")
        sys.exit(0)
    if command.strip() == "cat $HOME/.config/agent-fleet/install.env.pending":
        print(os.environ.get("FAKE_UI_INSTALL", ""))
        sys.exit(0)
    if command.strip() == "cat $HOME/.config/agent-fleet/install.env":
        print(os.environ.get("FAKE_UI_INSTALL", ""))
        sys.exit(0)
    if "-m vapula.operator_install promote" in command:
        print("yes" if os.environ.get("FAKE_UI_INSTALL") and
              os.environ["FAKE_BEFORE"] != os.environ["FAKE_AFTER"] else "no")
        sys.exit(0)
    if command.startswith("if [ -e ") and "/controller ]" in command:
        print(os.environ.get("FAKE_INSTALLED", "no"))
        sys.exit(0)
    if command == "mktemp -d /tmp/fleet-deploy.XXXXXXXXXX":
        print("/tmp/fleet-deploy.ABCDEFGHIJ")
        sys.exit(0)
    if "is-enabled" in command and ("agent-fleet-scan.timer" in command or
                                    "agent-fleet-watchdog.timer" in command):
        print(os.environ.get("FAKE_TIMER", "enabled active"))
        sys.exit(0)
    if "beads-dolt.service" in command and "FAKE_BEADS_HOME" in os.environ:
        # The beads install runs as real shell against fake sudo/systemctl, so
        # which running units it restarts is the script's own decision.
        import shutil, subprocess, tempfile
        # deploy.sh scp'd these from systemd/ and scripts/ into one stage dir.
        stage = tempfile.mkdtemp()
        for name in ("beads-dolt.service", "beads-backup.service", "beads-backup.timer"):
            shutil.copy(os.path.join(os.environ["FAKE_SRC"], "systemd", name), stage)
        for name in ("beads-firewall.sh", "beads-backup.sh"):
            shutil.copy(os.path.join(os.environ["FAKE_SRC"], "scripts", name), stage)
        command = (command.replace("/tmp/fleet-deploy.ABCDEFGHIJ", stage)
                   .replace("/usr/local/bin/dolt", "/bin/sh"))
        env = {**os.environ, "HOME": os.environ["FAKE_BEADS_HOME"]}
        code = subprocess.run(["bash", "-c", command], env=env).returncode
        shutil.rmtree(stage)
        sys.exit(code)
    if "io-accounting:" in command:
        if "FAKE_IO_ETC" not in os.environ:
            print(os.environ.get("FAKE_IO_STATE", "io-accounting: unchanged"))
            sys.exit(0)
        # The drop-in install runs as real shell against a fake /etc and a
        # sudo that runs its command, so what it rewrites is its own decision.
        import subprocess
        command = (command.replace("/tmp/fleet-deploy.ABCDEFGHIJ", os.environ["FAKE_SRC"])
                   .replace("/etc/systemd", os.environ["FAKE_IO_ETC"]))
        env = {**os.environ, "PATH": os.environ["FAKE_IO_PATH"]}
        sys.exit(subprocess.run(["bash", "-c", command], env=env).returncode)
    if "workspace-migrate.sh" in command and "FAKE_WORKSPACE_HOME" in os.environ:
        # The checkout move runs as the real script against a fake home, so
        # what it moves is its own decision.
        import subprocess
        command = command.replace("/tmp/fleet-deploy.ABCDEFGHIJ", os.path.join(os.environ["FAKE_SRC"], "scripts"))
        env = {**os.environ, "HOME": os.environ["FAKE_WORKSPACE_HOME"], "WORKSPACE_MIGRATE_LOCK_SECONDS": "1"}
        sys.exit(subprocess.run(["bash", "-c", command], env=env).returncode)
    if "sysbox-install.sh" in command:
        print(os.environ.get("FAKE_SYSBOX_STATE", "sysbox: present"))
        sys.exit(int(os.environ.get("FAKE_SYSBOX_RC", "0")))
    if command.startswith("systemctl --user is-active"):
        sys.exit(0 if os.environ["FAKE_ACTIVE"] == "yes" else 3)
    if command == "systemctl --user show vapula.service -p Environment --value":
        print(os.environ.get("FAKE_HANDOFF_ENV", "VAPULA_EXPOSURE=local"))
        sys.exit(0)
    if "-m vapula.handoff_refresh" in command:
        sys.exit(int(os.environ.get("FAKE_HANDOFF_RC", "0")))
    if command.startswith("systemctl --user show -p InvocationID --value fleet-broker.service"):
        print(os.environ["FAKE_BROKER_INVOCATION"])
        sys.exit(0)
    if command.startswith("systemctl --user show -p InvocationID --value vapula.service"):
        print(os.environ.get("FAKE_VAPULA_INVOCATION", ""))
        sys.exit(0)
    if "| sha256sum" in command:
        seen = state / "fingerprints"
        count = int(seen.read_text()) if seen.exists() else 0
        seen.write_text(str(count + 1))
        print(os.environ["FAKE_BEFORE"] if count == 0 else
              os.environ["FAKE_INSTALLED_BEFORE"] if count == 1 else os.environ["FAKE_AFTER"])
        if count == 2 and os.environ.get("FAKE_RACE_GRANT") == "yes":
            with open(state / "log", "a") as log:
                log.write("EVENT new worker grant registered after broker check\\n")
    elif command.startswith("sha256sum "):
        relative = command.split()[1].split("/controller/", 1)[1]
        digest = hashlib.sha256((Path(os.environ["FAKE_SRC"]) / relative).read_bytes()).hexdigest()
        print(f"{digest}  {relative}")
    elif "for tool in jq" in command:
        if "FAKE_TOOLS_HOME" in os.environ:
            # The tool check runs as real shell against a fake home and PATH,
            # so where it finds uv is its own decision.
            import subprocess
            env = {**os.environ, "HOME": os.environ["FAKE_TOOLS_HOME"],
                   "PATH": os.environ["FAKE_TOOLS_PATH"]}
            sys.exit(subprocess.run(["/bin/bash", "-c", command], env=env).returncode)
        print(os.environ.get("FAKE_HOST_TOOLS", "tools:\\nuv:/usr/bin/uv"))
    elif "bd --version" in command:
        print(os.environ.get("FAKE_BD_VERSION", "bd version 1.3.0 (f45b249ce)"))
    elif "-m fleet.pin_worker_image" in command:
        sys.exit(1 if os.environ.get("FAKE_PIN_FAIL") == "yes" else 0)
    elif "-m fleet.pinned_images" in command:
        sys.exit(1 if os.environ.get("FAKE_PINNED_FAIL") == "yes" else 0)
    elif "install -m 0644 /tmp/vapula.service" in command:
        print("vapula: migrate" if "FAKE_MIGRATE_HOME" in os.environ else "vapula: enabled")
    elif "disable --now fleet-messenger.service" in command:
        # The one-time move runs as real shell against a fake home, so what it
        # moves and removes is its own decision.
        import subprocess
        env = {**os.environ, "HOME": os.environ["FAKE_MIGRATE_HOME"],
               "PATH": f"{os.environ['FAKE_MIGRATE_BIN']}:{os.environ['PATH']}"}
        sys.exit(subprocess.run(["bash", "-c", command], env=env).returncode)
    elif "vapula.direct_containers" in command:
        # The real report, against a store the test seeds.
        import subprocess
        names = command.split("vapula.direct_containers", 1)[1].split()
        env = {**os.environ, "PYTHONPATH": os.environ["FAKE_SRC"]}
        sys.exit(subprocess.run([sys.executable, "-m", "vapula.direct_containers", *names],
                                env=env).returncode)
    elif "--network fleet-workers" in command:
        print(os.environ["FAKE_PORTS"])
    elif "docker ps" in command and "fleet-worker-" not in command:
        print(os.environ.get("FAKE_DIRECT", ""))
    elif "docker ps" in command:
        print(os.environ["FAKE_WORKERS"])
    elif "network inspect -f" in command:
        print(os.environ.get("FAKE_ICC", "false"))
""")
FAKE_DOCKER = textwrap.dedent("""\
    #!/bin/sh
    [ -n "$FAKE_DOCKER_FAIL" ] && exit 1
    [ -n "$FAKE_WORKERS" ] && echo "$FAKE_WORKERS"
    exit 0
""")
FAKE_SYSTEMCTL = textwrap.dedent("""\
    #!/bin/sh
    echo "EXEC systemctl $*" >> "$FAKE_STATE/log"
    case "$*" in
      *is-active*beads-*) for unit; do :; done
        case " $FAKE_BEADS_ACTIVE " in *" $unit "*) exit 0 ;; esac; exit 3 ;;
      *is-active*) [ "$FAKE_SCANNING" = yes ] && exit 0; exit 3 ;;
      *restart*) exit "${FAKE_RESTART_RC:-0}" ;;
    esac
""")
FAKE_NPM = "#!/bin/sh\nmkdir -p dist\n"
FAKE_SUDO = "#!/bin/sh\necho \"sudo $*\" >> \"$FAKE_STATE/log\"\n"
# Runs its command as the caller: the owner flags only root may pass are dropped.
FAKE_RUNNING_SUDO = textwrap.dedent("""\
    #!/usr/bin/env python3
    import os, sys
    with open(os.path.join(os.environ["FAKE_STATE"], "log"), "a") as log:
        log.write("sudo " + " ".join(sys.argv[1:]) + "\\n")
    args, skip = [], False
    for arg in sys.argv[1:]:
        if skip:
            skip = False
        elif arg in ("-o", "-g"):
            skip = True
        else:
            args.append(arg)
    os.execvp(args[0], args)
""")
FAKE_SCP ="#!/bin/sh\necho \"scp $*\" >> \"$FAKE_STATE/log\"\n"


FAKE_IPTABLES = textwrap.dedent("""\
    #!/usr/bin/env python3
    # Just enough of iptables for vapula-firewall.sh: chains of rules kept
    # as the argument strings they were added with.
    import json, os, sys
    path = os.environ["FAKE_RULES"]
    with open(path) as f:
        chains = json.load(f)
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(" ".join(sys.argv[1:]) + "\\n")
    op, chain, rule = sys.argv[1], sys.argv[2], " ".join(sys.argv[3:])
    if op == "-S":
        if chain not in chains:
            sys.exit(1)
        print(f"-P {chain} ACCEPT" if chain == "INPUT" else f"-N {chain}")
        for r in chains[chain]:
            print(f"-A {chain} {r}")
        sys.exit(0)
    if op == "-N" and chain in chains or op != "-N" and chain not in chains:
        sys.exit(1)
    if op == "-C":
        sys.exit(0 if rule in chains[chain] else 1)
    if op == "-D":
        if rule not in chains[chain]:
            sys.exit(1)
        chains[chain].remove(rule)
    elif op == "-I":
        chains[chain].insert(0, rule)
    elif op == "-A":
        chains[chain].append(rule)
    elif op == "-N":
        chains[chain] = []
    elif op == "-F":
        chains[chain] = []
    elif op == "-X":
        if chains[chain] or any(r.endswith(f"-j {chain}") for rs in chains.values() for r in rs):
            sys.exit(1)
        del chains[chain]
    with open(path, "w") as f:
        json.dump(chains, f)
""")
# The owner's ctrlhost values, as an operator keeps them in ~/.config/agent-fleet/deploy.env
# (the code has no built-in ones). Most tests deploy with this file and no other.
DEVBOX_INSTALL = """FLEET_HOST=ops@192.168.1.154
GITEA_URL=https://gitea.example
VAPULA_EXPOSURE=legacy-lan
VAPULA_PUBLIC_ORIGIN=
FLEET_CATALOG_OWNERS=acme
FLEET_OPS_REPO=vapula-bot/agent-fleet-ops
FLEET_SKILLS_REPO=git@gitea.example:acme/fleet-skills.git
BEADS_BACKUP_GIT_URL=git@gitea.example:acme/beads-backup.git
FLEET_DOCKER_HOST_IP=172.17.0.1
FLEET_BROKER_UPSTREAM=
FLEET_OPENCODE_BASE_URL=http://192.168.1.174:8080/v1
FLEET_OPENCODE_MODEL=test-local-model
FLEET_SEARXNG_URL=http://192.168.1.112:7070
BEADS_SERVER_HOST=192.168.1.154
FLEET_MCP_TUNNEL_HOST=192.168.1.212
FLEET_MCP_TUNNEL_FORWARD=
FLEET_MCP_TUNNEL_KEY=
"""

PORTS_BLOCKED = "172.17.0.1:8800 blocked\n172.20.0.1:8800 blocked\n192.168.1.154:8800 blocked\n8801 open"


def eyesol8_repo(root: Path) -> tuple[str, str]:
    """A local stand-in for the Eyesol8 repository: its URL and one commit."""
    repo = root / "eyesol8"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "eyesol8"\n')
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    rev = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return str(repo), rev.stdout.strip()


_SNAPSHOT: tempfile.TemporaryDirectory | None = None


def snapshot_source() -> Path:
    """A committed copy of this checkout's controller files, made once per process.

    deploy.sh hashes each file locally and again through the fake ssh. Run
    against the live checkout, an edit landing between the two reads fails the
    deploy with a checksum mismatch (vap-5jbb), so the fake deploys run here.
    """
    global _SNAPSHOT
    if _SNAPSHOT is None:
        _SNAPSHOT = tempfile.TemporaryDirectory()
        root = Path(_SNAPSHOT.name) / "controller"
        has_git = (SRC.parent / ".git").exists() or (SRC / ".git").exists()
        if has_git:
            listed = [p for p in subprocess.run(
                ["git", "-C", str(SRC), "ls-files", "-co", "--exclude-standard", "-z", "."],
                check=True, capture_output=True, text=True).stdout.split("\0") if p]
        else:
            # Running in an unpacked snapshot without .git (e.g. vapula run):
            # the snapshot is already filtered by git ls-files on the client.
            skip_dirs = {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv"}
            skip_files = {"install.env"}
            listed = []
            for dirpath, dirnames, filenames in os.walk(SRC):
                dirnames[:] = [d for d in dirnames if d not in skip_dirs]
                rel_dir = Path(dirpath).relative_to(SRC)
                for fname in filenames:
                    if fname in skip_files or fname.endswith(".pyc"):
                        continue
                    listed.append(str(rel_dir / fname) if str(rel_dir) != "." else fname)
        for relative in listed:
            source = SRC / relative
            if source.is_file() and not source.is_symlink():
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, root / relative)
        git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t"]
        # deploy.sh ships the OpenCode plugin from beside the controller to the handoff pilot.
        shutil.copytree(SRC.parent / "adapters/opencode-vapula", Path(_SNAPSHOT.name) / "adapters/opencode-vapula",
                        ignore=shutil.ignore_patterns("node_modules"))
        # deploy.sh ships bin/vapula into the worker image build context (vap-oq6f.14).
        (Path(_SNAPSHOT.name) / "bin").mkdir(exist_ok=True)
        shutil.copy2(SRC.parent / "bin/vapula", Path(_SNAPSHOT.name) / "bin/vapula")
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "snapshot"], check=True)
    return Path(_SNAPSHOT.name) / "controller"


class DeployTests(unittest.TestCase):
    def deploy(self, *, active="yes", before="same", after="same", workers="", direct="", icc="false",
               ok=True, script=None, timer="enabled active", docker_fails=False, scanning="no",
               restart_rc=0, bd_version="bd version 1.3.0 (f45b249ce)", eyesol8_rev=None,
               pin_fails=False, pinned_fails=False, beads=None, ports=PORTS_BLOCKED, io_etc=None, io_state=None,
               args=("--force",), stamp=None, migrate_home=None, sysbox_state=None, sysbox_rc=0,
               installed="no", install_config=None, host_tools="tools:\nuv:/usr/bin/uv", ui_install=None,
               tools_home=None, tools_path=None, ownership=None,
               race_grant=False, broker_invocation="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
               vapula_invocation="11111111111111111111111111111111",
               installed_before=None, operator_config=DEVBOX_INSTALL, workspace_home=None,
               broker_restart_rc=0):
        with tempfile.TemporaryDirectory() as tmp:
            eyesol8_url, rev = eyesol8_repo(Path(tmp))
            # The snapshot never holds the developer's own controller/install.env
            # (it is ignored), and HOME is a scratch one, so with no named file
            # deploy.sh reads *operator_config* from ~/.config/agent-fleet/deploy.env.
            config_path = Path(tmp) / "install.env"
            if install_config is not None:
                config_path.write_text(install_config)
            operator_home = Path(tmp) / "operator-home"
            (operator_home / ".config/agent-fleet").mkdir(parents=True)
            if operator_config is not None:
                (operator_home / ".config/agent-fleet/deploy.env").write_text(operator_config)
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            for name, body in (("ssh", FAKE_SSH_SH), ("_fake_ssh.py", FAKE_SSH), ("scp", FAKE_SCP),
                               ("npm", FAKE_NPM), ("docker", FAKE_DOCKER), ("systemctl", FAKE_SYSTEMCTL)):
                (bin_dir / name).write_text(body)
                (bin_dir / name).chmod(0o755)
            beads_env = {}
            if beads is not None:
                # {unit: (running, installed copy matches this checkout)}
                home = Path(tmp) / "home"
                units = home / ".config/systemd/user"
                for d in (units, home / ".local/bin", home / "beads-server", Path(tmp) / "sbin"):
                    d.mkdir(parents=True)
                for unit, (_, same) in beads.items():
                    (units / unit).write_text((UNITS / unit).read_text() if same else "old\n")
                (Path(tmp) / "sbin" / "sudo").write_text(FAKE_SUDO)
                (Path(tmp) / "sbin" / "sudo").chmod(0o755)
                beads_env = {"FAKE_BEADS_HOME": str(home),
                             "FAKE_BEADS_ACTIVE": " ".join(u for u, (up, _) in beads.items() if up),
                             "PATH": f"{bin_dir}:{Path(tmp) / 'sbin'}:{os.environ['PATH']}"}
            migrate_env = {}
            if migrate_home is not None:
                migrate_bin = Path(tmp) / "migrate-bin"  # sudo only logs: never the real one
                migrate_bin.mkdir()
                (migrate_bin / "sudo").write_text(FAKE_SUDO)
                (migrate_bin / "sudo").chmod(0o755)
                migrate_env = {"FAKE_MIGRATE_HOME": str(migrate_home), "FAKE_MIGRATE_BIN": str(migrate_bin)}
            io_env = {} if io_state is None else {"FAKE_IO_STATE": io_state}
            if io_etc is not None:
                # {path under /etc/systemd: content already there}
                etc = Path(tmp) / "etc-systemd"
                for relative, content in io_etc.items():
                    (etc / relative).parent.mkdir(parents=True, exist_ok=True)
                    (etc / relative).write_text(content)
                etc.mkdir(exist_ok=True)
                io_bin = Path(tmp) / "io-bin"
                io_bin.mkdir()
                (io_bin / "sudo").write_text(FAKE_RUNNING_SUDO)
                (io_bin / "sudo").chmod(0o755)
                io_env = {"FAKE_IO_ETC": str(etc), "FAKE_IO_PATH": f"{io_bin}:{os.environ['PATH']}"}
            self.io_etc = Path(tmp) / "etc-systemd"
            self.io_files = {}
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_STATE": tmp,
                   "HOME": str(operator_home),
                   "PYTHONDONTWRITEBYTECODE": "1",
                   "FAKE_SRC": str(snapshot_source()), "FAKE_ACTIVE": active, "FAKE_BEFORE": before,
                   "FAKE_INSTALLED_BEFORE": before if installed_before is None else installed_before,
                   "FAKE_AFTER": after, "FAKE_WORKERS": workers, "FAKE_DIRECT": direct,
                   "FAKE_RACE_GRANT": "yes" if race_grant else "no",
                   "FAKE_BROKER_INVOCATION": broker_invocation,
                   "FAKE_VAPULA_INVOCATION": vapula_invocation,
                   "FAKE_ICC": icc, "FAKE_TIMER": timer,
                   "FAKE_DOCKER_FAIL": "1" if docker_fails else "", "FAKE_SCANNING": scanning,
                   "FAKE_RESTART_RC": str(restart_rc), "FAKE_BD_VERSION": bd_version, "FAKE_HOST_TOOLS": host_tools,
                   "FAKE_PIN_FAIL": "yes" if pin_fails else "no", "FAKE_PORTS": ports,
                   "FAKE_PINNED_FAIL": "yes" if pinned_fails else "no",
                   "FLEET_EYESOL8_REPO": eyesol8_url, "FLEET_EYESOL8_REV": eyesol8_rev or rev,
                   **({} if stamp is None else {"FAKE_STAMP": stamp}),
                   **({} if sysbox_state is None else {"FAKE_SYSBOX_STATE": sysbox_state}),
                   "FAKE_SYSBOX_RC": str(sysbox_rc), "FAKE_INSTALLED": installed,
                   "FAKE_BROKER_RESTART_RC": str(broker_restart_rc),
                   **({} if ui_install is None else {"FAKE_UI_INSTALL": ui_install.replace(
                       "https://gitea.example.net/acme/Eyesol8.git", eyesol8_url)}),
                   **({} if install_config is None else {"FLEET_INSTALL_CONFIG": str(config_path)}),
                   **({} if ownership is None else {"FAKE_OWNERSHIP": ownership}),
                   **({} if tools_home is None else {"FAKE_TOOLS_HOME": str(tools_home),
                                                      "FAKE_TOOLS_PATH": str(tools_path)}),
                   **migrate_env,
                   **({} if workspace_home is None else {"FAKE_WORKSPACE_HOME": str(workspace_home)}),
                   **beads_env, **io_env}
            if install_config is None:
                env.pop("FLEET_INSTALL_CONFIG", None)  # never the developer's own
            result = subprocess.run(["bash", str(script or snapshot_source() / "deploy.sh"), *args], env=env, text=True,
                                    capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
            log_path = Path(tmp) / "log"
            log = log_path.read_text().splitlines() if log_path.exists() else []
            context = Path(tmp) / "build-context.tar"
            self.build_context = (subprocess.run(["tar", "-tf", str(context)], check=True,
                                                 capture_output=True, text=True).stdout.split()
                                  if context.exists() else [])
            if io_etc is not None:
                self.io_files = {str(p.relative_to(self.io_etc)): (p.read_text(), p.stat().st_mode & 0o777)
                                 for p in self.io_etc.rglob("*") if p.is_file()}
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result, log

    @staticmethod
    def index(log, needle):
        return next(i for i, line in enumerate(log) if needle in line)

    def test_a_clean_tree_deploys_from_the_operator_file(self):
        result, log = self.deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any("install.env.tmp" in line for line in log))

    def test_a_missing_required_key_in_the_operator_file_is_refused_by_name(self):
        config = "".join(line + "\n" for line in DEVBOX_INSTALL.splitlines() if not line.startswith("GITEA_URL="))
        result, log = self.deploy(ok=False, operator_config=config)
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, r"GITEA_URL is not set in \S+/\.config/agent-fleet/deploy\.env")
        self.assertIn("refusing to deploy: fix the install configuration", result.stderr)
        self.assertEqual(log, [])  # nothing reached the host

    def test_no_configuration_anywhere_is_refused_naming_the_operator_file(self):
        result, log = self.deploy(ok=False, operator_config=None)
        self.assertIn("deploy.env does not exist; copy install.env.example there", result.stderr)
        self.assertIn("FLEET_HOST is not set", result.stderr)
        self.assertEqual(log, [])

    def test_an_old_bd_on_devbox_stops_the_deploy_before_staging(self):
        result, log = self.deploy(bd_version="bd version 1.2.2 (6c124203e)", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("bd must be 1.3.0 or newer", result.stderr)
        self.assertFalse([line for line in log if "fleet-deploy.tar" in line])

    def test_a_host_missing_a_tool_is_refused_before_anything_changes(self):
        result, log = self.deploy(host_tools="tools: uv jq", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lacks: uv jq; install them first", result.stderr)
        self.assertFalse([line for line in log if "fleet-deploy" in line or "sudo" in line])

    def tool_host(self, tmp, *, uv_on_path, uv_in_home):
        # A host whose non-interactive PATH holds the other tools, and uv
        # only where each case puts it.
        home, path_dir = Path(tmp) / "home", Path(tmp) / "path"
        (home / ".local/bin").mkdir(parents=True)
        path_dir.mkdir()
        tools = ["jq", "docker", "git", "curl", "python3"] + (["uv"] if uv_on_path else [])
        for tool in tools:
            (path_dir / tool).write_text("#!/bin/sh\n")
            (path_dir / tool).chmod(0o755)
        if uv_in_home:
            (home / ".local/bin/uv").write_text("#!/bin/sh\n")
            (home / ".local/bin/uv").chmod(0o755)
        return home, path_dir

    def test_uv_in_local_bin_is_found_without_a_login_shell_and_runs_the_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, path_dir = self.tool_host(tmp, uv_on_path=False, uv_in_home=True)
            _, log = self.deploy(tools_home=home, tools_path=path_dir)
        venv = log[self.index(log, "venv --allow-existing")]
        self.assertTrue(venv.startswith(f"'{home}/.local/bin/uv' venv "), venv)
        self.assertIn(f"&& '{home}/.local/bin/uv' pip install", venv)

    def test_uv_on_path_is_preferred_to_local_bin(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, path_dir = self.tool_host(tmp, uv_on_path=True, uv_in_home=True)
            _, log = self.deploy(tools_home=home, tools_path=path_dir)
        venv = log[self.index(log, "venv --allow-existing")]
        self.assertTrue(venv.startswith(f"'{path_dir}/uv' venv "), venv)

    def test_a_host_with_no_uv_anywhere_is_refused_naming_uv(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, path_dir = self.tool_host(tmp, uv_on_path=False, uv_in_home=False)
            result, log = self.deploy(tools_home=home, tools_path=path_dir, ok=False)
        self.assertIn("lacks: uv; install them first", result.stderr)
        self.assertFalse([line for line in log if "fleet-deploy" in line])

    def test_the_catalog_waits_for_a_gitea_token(self):
        _, log = self.deploy()
        catalog = log[self.index(log, "install -m 0644 /tmp/fleet-catalog.service")]
        gate = catalog.index("if ! [ -s $HOME/.config/agent-fleet/catalog-token ] && ! [ -s $HOME/.config/agent-fleet/gitea-token ]")
        self.assertLess(gate, catalog.index("systemctl --user enable fleet-catalog.service"))
        self.assertIn("disable --now fleet-catalog.service", catalog)

    def test_bd_versions_at_or_above_1_3_deploy(self):
        for version in ("bd version 1.3.0 (x)", "bd version 1.10.2 (x)", "bd version 2.0.0 (x)"):
            with self.subTest(version=version):
                self.deploy(bd_version=version)

    def test_beads_firewall_is_in_place_before_the_server_or_scan_timer_starts(self):
        _, log = self.deploy()
        beads = self.index(log, "/usr/local/sbin/beads-firewall")
        line = log[beads]
        self.assertIn("-o root -g root", line)
        self.assertTrue(line.endswith("&& sudo /usr/local/sbin/beads-firewall"), line)
        self.assertLess(beads, self.index(log, "enable --now beads-dolt.service"))
        self.assertLess(beads, self.index(log, "enable --now agent-fleet-scan.timer"))

    def test_the_beads_server_starts_only_once_set_up(self):
        _, log = self.deploy()
        line = log[self.index(log, "enable --now beads-dolt.service")]
        self.assertLess(line.index("if [ -d $HOME/beads-server ]"),
                        line.index("enable --now beads-dolt.service beads-backup.timer"))

    def test_a_redeploy_restarts_only_running_beads_units_it_changed(self):
        cases = {"unchanged": ({"beads-dolt.service": (True, True), "beads-backup.timer": (True, True)}, []),
                 "server changed": ({"beads-dolt.service": (True, False),
                                     "beads-backup.timer": (True, True)}, ["beads-dolt.service"]),
                 "both changed": ({"beads-dolt.service": (True, False), "beads-backup.timer": (True, False)},
                                  ["beads-dolt.service", "beads-backup.timer"]),
                 "first start": ({"beads-dolt.service": (False, False),
                                  "beads-backup.timer": (False, False)}, [])}
        for name, (beads, restarted) in cases.items():
            with self.subTest(name):
                result, log = self.deploy(beads=beads)
                calls = [line for line in log if line.startswith("EXEC systemctl") and "beads-" in line]
                enable = calls.index("EXEC systemctl --user enable --now beads-dolt.service beads-backup.timer")
                restarts = [line for line in calls if " restart " in line]
                self.assertEqual(restarts, [f"EXEC systemctl --user restart {' '.join(restarted)}"]
                                 if restarted else [])
                if restarts:
                    self.assertGreater(calls.index(restarts[0]), enable)
                    self.assertLess(self.index(log, "EXEC systemctl --user daemon-reload"),
                                    self.index(log, restarts[0]))
                self.assertIn("beads-server: enabled", result.stdout)

    BEADS_ON = {"beads-dolt.service": (True, True), "beads-backup.timer": (True, True)}

    def test_no_beads_server_host_stops_the_server_and_installs_nothing(self):
        config = (DEVBOX_INSTALL.replace("BEADS_SERVER_HOST=192.168.1.154", "BEADS_SERVER_HOST=")
                  .replace("BEADS_BACKUP_GIT_URL=git@gitea.example:acme/beads-backup.git", "BEADS_BACKUP_GIT_URL="))
        result, log = self.deploy(beads=self.BEADS_ON, operator_config=config)
        calls = [line for line in log if line.startswith("EXEC systemctl") and "beads-" in line]
        self.assertIn("EXEC systemctl --user disable --now beads-backup.timer", calls)
        self.assertIn("EXEC systemctl --user disable --now beads-dolt.service", calls)
        self.assertFalse([line for line in calls if "enable --now" in line or " restart " in line])
        self.assertFalse([line for line in log if "beads-firewall" in line or "beads-backup.sh" in line])
        self.assertIn("beads-server: no BEADS_SERVER_HOST; beads-dolt.service stopped", result.stdout)
        self.assertIn("no shared beads server (scanner uses its local queue only)", result.stdout)
        self.assertNotIn("beads-server: enabled", result.stdout)

    def test_no_beads_server_host_leaves_units_never_enabled_alone(self):
        config = (DEVBOX_INSTALL.replace("BEADS_SERVER_HOST=192.168.1.154", "BEADS_SERVER_HOST=")
                  .replace("BEADS_BACKUP_GIT_URL=git@gitea.example:acme/beads-backup.git", "BEADS_BACKUP_GIT_URL="))
        _, log = self.deploy(operator_config=config)
        line = log[self.index(log, "for u in beads-backup.timer beads-dolt.service")]
        self.assertLess(line.index("is-enabled --quiet $u || systemctl --user is-active --quiet $u"),
                        line.index("disable --now $u"))

    def test_no_backup_url_runs_the_server_with_the_backup_timer_off(self):
        config = DEVBOX_INSTALL.replace("BEADS_BACKUP_GIT_URL=git@gitea.example:acme/beads-backup.git",
                                        "BEADS_BACKUP_GIT_URL=")
        result, log = self.deploy(beads=self.BEADS_ON, operator_config=config)
        calls = [line for line in log if line.startswith("EXEC systemctl") and "beads-" in line]
        self.assertIn("EXEC systemctl --user enable --now beads-dolt.service", calls)
        self.assertIn("EXEC systemctl --user disable --now beads-backup.timer", calls)
        self.assertNotIn("EXEC systemctl --user enable --now beads-dolt.service beads-backup.timer", calls)
        self.assertTrue([line for line in log if "sudo /usr/local/sbin/beads-firewall" in line])
        self.assertIn("beads-server: no BEADS_BACKUP_GIT_URL; beads-backup.timer off", result.stdout)
        self.assertIn("beads-server: enabled", result.stdout)

    def test_the_beads_unit_listens_on_the_lan_only_after_the_firewall(self):
        values = self.unit_values("beads-dolt.service")
        self.assertEqual(values["ExecStartPre"], ["/usr/bin/sudo -n /usr/local/sbin/beads-firewall"])
        start = values["ExecStart"][0]
        # Loopback until install.env names the LAN address: never an owner address.
        self.assertEqual(values["Environment"], ["BEADS_SERVER_HOST=127.0.0.1"])
        for part in ("sql-server", "--data-dir %h/beads-server", "--host ${BEADS_SERVER_HOST}",
                     "--port 3307", "--remotesapi-port 50051"):
            self.assertIn(part, start)
        self.assertNotIn("0.0.0.0", start)
        self.assertNotIn("password", (UNITS / "beads-dolt.service").read_text().lower())

    def test_deploy_never_creates_the_owners_fork_token(self):
        # The fork token is the owner's own, minted by hand (docs/runbook.md); a
        # deploy that wrote one would put a token the owner never chose in place.
        from fleet import maintenance_choice
        name = maintenance_choice.FORK_TOKEN_FILE.name
        shipped = [SRC / "deploy.sh", *sorted(SCRIPTS.glob("*")), *sorted(UNITS.glob("*"))]
        for path in shipped:
            if path.is_file():
                self.assertNotIn(name, path.read_text(errors="replace"), path)
        runbook = (SRC.parent / "docs" / "runbook.md").read_text()
        self.assertIn(maintenance_choice.FORK_TOKEN_DISPLAY, runbook)
        self.assertIn("generate-access-token", runbook)

    def test_backups_run_nightly_and_catch_up(self):
        timer = self.unit_values("beads-backup.timer")
        self.assertEqual(timer["OnCalendar"], ["daily"])
        self.assertEqual(timer["Persistent"], ["true"])
        self.assertEqual(self.unit_values("beads-backup.service")["ExecStart"], ["%h/.local/bin/beads-backup"])

    def run_firewall(self, check_rc):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "iptables.log"
            fake = Path(tmp) / "iptables"
            fake.write_text(f'#!/bin/sh\necho "$*" >> {log}\n'
                            f'case "$1" in -C) exit {check_rc} ;; esac\nexit 0\n')
            fake.chmod(0o755)
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}
            subprocess.run(["sh", str(SCRIPTS / "beads-firewall.sh")], env=env, check=True)
            return log.read_text().splitlines()

    NETWORK_ID = "5f7a67ecd1267bf1fdea5cc3e419abfe092e4d0af5301217b6f4bae33d38f6fb"
    BRIDGE = "br-5f7a67ecd126"

    def run_vapula_firewall(self, *args, network_id=NETWORK_ID, bridge_option="", network=True,
                               interfaces=(BRIDGE,), rules=None):
        """vapula-firewall.sh against a stateful fake iptables and a fake docker.

        Returns the result, the rules afterwards as `iptables -S` prints them
        (INPUT first), the mutating iptables calls, and the docker calls."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            state = tmp / "rules.json"
            state.write_text(json.dumps(rules if rules is not None else {"INPUT": []}))
            (tmp / "iptables").write_text(FAKE_IPTABLES)
            (tmp / "docker").write_text(textwrap.dedent(f"""\
                #!/bin/sh
                echo "$*" >> {tmp}/docker.log
                case "$*" in
                  "network inspect fleet-workers") [ -f {tmp}/network ] ;;
                  "network create "*) touch {tmp}/network ;;
                  "network inspect -f "*) [ -f {tmp}/network ] && echo "{network_id} {bridge_option}" ;;
                  *) exit 1 ;;
                esac
            """))
            for name in ("iptables", "docker"):
                (tmp / name).chmod(0o755)
            if network:
                (tmp / "network").touch()
            for name in interfaces:
                (tmp / "net" / name).mkdir(parents=True)
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "FAKE_RULES": str(state),
                   "FAKE_LOG": str(tmp / "iptables.log"), "FLEET_SYS_NET": str(tmp / "net")}
            result = subprocess.run(["sh", str(SCRIPTS / "vapula-firewall.sh"), *args], env=env,
                                    capture_output=True, text=True)
            chains = json.loads(state.read_text())
            log = (tmp / "iptables.log").read_text().splitlines() if (tmp / "iptables.log").exists() else []
            docker = (tmp / "docker.log").read_text().splitlines()
        return result, chains, log, docker

    def expected_chain(self, bridge=BRIDGE):
        return [f"-i {bridge} -p tcp --dport 8800 -j DROP", f"-i {bridge} -p tcp --dport 8801 -j RETURN",
                "-i docker0 -p tcp --dport 8801 -j DROP", "-i br-+ -p tcp --dport 8801 -j DROP"]

    @staticmethod
    def jump(chain, tag="vapula"):
        return f"-p tcp -m multiport --dports 8800,8801 -m comment --comment {tag} -j {chain}"

    def test_vapula_firewall_drops_only_the_worker_bridge_to_8800_and_others_to_8801(self):
        beads = "-i br-+ -p tcp -m multiport --dports 3307,50051 -j DROP"
        result, chains, _, _ = self.run_vapula_firewall(rules={"INPUT": [beads]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(chains, {"INPUT": [self.jump("VAPULA-A"), beads],
                                  "VAPULA-A": self.expected_chain()})

    def test_vapula_firewall_is_idempotent(self):
        _, chains, _, _ = self.run_vapula_firewall()
        result, again, log, _ = self.run_vapula_firewall(rules=chains)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(again, chains)
        self.assertFalse([call for call in log if not call.startswith(("-C ", "-S "))])

    def test_a_recreated_network_moves_the_rules_without_a_gap_and_drops_stale_ones(self):
        _, chains, _, _ = self.run_vapula_firewall()
        stray = "-i br-0123456789ab -p tcp --dport 8800 -m comment --comment vapula -j DROP"
        chains["INPUT"].append(stray)
        new_id = "0123456789ab" + self.NETWORK_ID[12:]
        result, moved, log, _ = self.run_vapula_firewall(network_id=new_id, interfaces=("br-0123456789ab",),
                                                            rules=chains)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(moved, {"INPUT": [self.jump("VAPULA-B")],
                                 "VAPULA-B": self.expected_chain("br-0123456789ab")})
        writes = [call for call in log if not call.startswith(("-C ", "-S "))]
        # The new jump is in before the old one goes, so 8800 is never open.
        self.assertLess(writes.index(f"-I INPUT {self.jump('VAPULA-B')}"),
                        writes.index(f"-D INPUT {self.jump('VAPULA-A')}"))
        self.assertIn(f"-D INPUT {stray}", writes)

    def test_vapula_firewall_replaces_the_rules_from_before_the_rename(self):
        old = {"INPUT": [self.jump("FLEET-MESSENGER-A", tag="fleet-messenger")],
               "FLEET-MESSENGER-A": self.expected_chain()}
        result, chains, log, _ = self.run_vapula_firewall(rules=old)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(chains, {"INPUT": [self.jump("VAPULA-A")], "VAPULA-A": self.expected_chain()})
        writes = [call for call in log if not call.startswith(("-C ", "-S "))]
        # The new jump is in before the old one goes, so 8800 is never open.
        self.assertLess(writes.index(f"-I INPUT {self.jump('VAPULA-A')}"),
                        writes.index(f"-D INPUT {self.jump('FLEET-MESSENGER-A', tag='fleet-messenger')}"))

    def test_vapula_firewall_uses_the_networks_bridge_name_option(self):
        result, chains, _, _ = self.run_vapula_firewall(bridge_option="fleetwk0", interfaces=("fleetwk0",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(chains["VAPULA-A"], self.expected_chain("fleetwk0"))

    def test_vapula_firewall_fails_without_a_usable_bridge(self):
        cases = {"empty id": {"network_id": ""}, "bad id": {"network_id": "not-a-network-id"},
                 "short id": {"network_id": "5f7a67ecd126"}, "no interface": {"interfaces": ()},
                 "odd name": {"bridge_option": "br;x", "interfaces": ("br;x",)}}
        for case, kwargs in cases.items():
            with self.subTest(case):
                result, chains, log, _ = self.run_vapula_firewall(**kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(chains, {"INPUT": []})
                self.assertEqual(log, [])

    def test_vapula_firewall_creates_a_missing_network_as_deploy_did(self):
        result, chains, _, docker = self.run_vapula_firewall(network=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("network create --driver bridge -o com.docker.network.bridge.enable_icc=false fleet-workers",
                      docker)
        self.assertEqual(chains["VAPULA-A"], self.expected_chain())
        self.assertNotIn("network create", (SRC / "deploy.sh").read_text())

    def test_vapula_firewall_network_only_creates_the_network(self):
        result, chains, log, docker = self.run_vapula_firewall("network", network=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((chains, log), ({"INPUT": []}, []))
        self.assertEqual(len([call for call in docker if call.startswith("network create ")]), 1)

    def test_vapula_firewall_creates_the_network_before_the_image_and_rules_wait_for_the_restart(self):
        _, log = self.deploy()
        install = self.index(log, "/usr/local/sbin/vapula-firewall")
        line = log[install]
        self.assertIn("sudo install -m 0755 -o root -g root '/tmp/fleet-deploy.ABCDEFGHIJ/vapula-firewall.sh'", line)
        self.assertTrue(line.endswith("&& sudo /usr/local/sbin/vapula-firewall network"), line)
        self.assertTrue(any(l.startswith("scp ") and "vapula-firewall.sh" in l for l in log[:install]))
        self.assertLess(install, self.index(log, "enable_icc"))
        self.assertLess(install, self.index(log, "docker build"))
        restart = log[self.index(log, "systemctl --user restart vapula.service")]
        self.assertTrue(restart.startswith("sudo /usr/local/sbin/vapula-firewall && systemctl"), restart)
        self.assertEqual(self.firewall_runs(log), [restart])

    @staticmethod
    def firewall_runs(log):
        """Each deploy step that applies the port rules (not only `network`)."""
        return [l for l in log if "sudo /usr/local/sbin/vapula-firewall" in l
                and "vapula-firewall network" not in l]

    def test_a_deferred_messenger_restart_leaves_the_port_rules_alone(self):
        _, log = self.deploy(direct="abc123", ports=self.PORTS_OPEN_8800, ok=False)
        self.assertEqual(self.firewall_runs(log), [])

    def test_the_messenger_unit_runs_the_firewall_first_and_names_the_worker_listener(self):
        values = self.unit_values("vapula.service")
        self.assertEqual(values["ExecStartPre"], ["/usr/bin/sudo -n /usr/local/sbin/vapula-firewall"])
        env = values["Environment"]
        for setting in ("FLEET_TEAM_MCP_HOST=172.17.0.1", "FLEET_TEAM_MCP_PORT=8801",
                        "FLEET_TEAM_MCP_URL=http://172.17.0.1:8801/team-mcp", "VAPULA_PORT=8800"):
            self.assertIn(setting, env)

    def test_scans_wait_for_messenger_and_its_firewall_at_boot(self):
        self.assertIn("vapula.service", " ".join(self.unit_values("agent-fleet-scan.service")["After"]))

    PORTS_OPEN_8800 = "172.17.0.1:8800 blocked\n172.20.0.1:8800 open\n192.168.1.154:8800 blocked\n8801 closed"

    def test_deploy_checks_worker_ports_from_a_container_on_the_worker_network(self):
        result, log = self.deploy()
        check = log[self.index(log, "--network fleet-workers")]
        self.assertIn("docker run --rm --network fleet-workers fleet-worker:latest", check)
        self.assertIn("ip -4 route get 1.1.1.1", check)
        self.assertIn("{{range .IPAM.Config}}{{.Gateway}}{{end}}", check)
        self.assertIn("probe 172.17.0.1 \"$gateway\" \"$lan\"", check)
        for url in ("http://$a:8800/", "http://172.17.0.1:8801/"):
            self.assertIn(url, check)
        self.assertIn("$(seq 30);", check)
        self.assertLess(self.index(log, "systemctl --user restart vapula.service"),
                        self.index(log, "--network fleet-workers"))
        self.assertIn("worker ports: 172.17.0.1:8800 blocked", result.stdout)

    def test_the_port_probe_script_reports_each_address(self):
        # The probe as deploy.sh sends it, with docker run and curl faked on this machine.
        _, log = self.deploy()
        check = log[self.index(log, "--network fleet-workers")].replace("seq 30", "seq 1")
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in (("ip", "#!/bin/sh\necho '1.1.1.1 via 192.168.1.1 dev ens18 src 192.168.1.154 uid 1000'\n"),
                               ("docker", '#!/bin/sh\ncase "$1" in network) echo 172.20.0.1 ;; '
                                          'run) shift 5; exec "$@" ;; esac\n'),
                               ("curl", '#!/bin/sh\nfor u; do :; done\ncase "$u" in *:8801/) exit 0 ;; '
                                        '*172.20.0.1*) exit 0 ;; *) exit 28 ;; esac\n'),
                               ("sleep", "#!/bin/sh\n")):
                (Path(tmp) / name).write_text(body)
                (Path(tmp) / name).chmod(0o755)
            out = subprocess.run(["sh", "-c", check], env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"},
                                 capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.splitlines(), ["172.17.0.1:8800 blocked", "172.20.0.1:8800 open",
                                            "192.168.1.154:8800 blocked", "8801 open"])

    def test_a_worker_that_reaches_8800_fails_the_deploy(self):
        result, _ = self.deploy(ports=self.PORTS_OPEN_8800, ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fleet workers can reach Vapula's port 8800", result.stderr)
        self.assertNotIn("deploy OK", result.stdout)

    def test_a_probe_that_cannot_run_or_misses_an_address_fails_the_deploy(self):
        for ports in ("", "8801 open", "172.17.0.1:8800 blocked\n:8800 error 3\n192.168.1.154:8800 blocked\n8801 open"):
            with self.subTest(ports=ports):
                for direct in ("", "abc123"):
                    result, _ = self.deploy(ports=ports, direct=direct, ok=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("could not check whether fleet workers reach Vapula's port 8800",
                                  result.stderr)

    def test_a_restarted_messenger_without_the_worker_listener_fails_the_deploy(self):
        result, _ = self.deploy(ports=PORTS_BLOCKED.replace("8801 open", "8801 closed"), ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot reach Vapula's worker listener on 172.17.0.1:8801", result.stderr)

    def test_a_pending_messenger_restart_only_reports_the_ports(self):
        result, log = self.deploy(direct="abc123", ports=self.PORTS_OPEN_8800, ok=False)
        self.assertIn("$(seq 1);", log[self.index(log, "--network fleet-workers")])
        self.assertIn("applies at Vapula's next start", result.stderr)
        self.assertIn("8801 is not up yet", result.stderr)
        self.assertIn("deploy PARTIAL: restart pending for vapula.service", result.stderr)
        self.assertNotIn("deploy OK", result.stdout)

    def test_firewall_drops_container_traffic_to_both_ports_on_input(self):
        inserted = [line for line in self.run_firewall(1) if line.startswith("-I ")]
        self.assertEqual(len(inserted), 2)
        for line, iface in zip(inserted, ("docker0", "br-+")):
            self.assertEqual(line, f"-I INPUT -i {iface} -p tcp -m multiport --dports 3307,50051 -j DROP")

    def test_firewall_is_idempotent(self):
        self.assertFalse([line for line in self.run_firewall(0) if line.startswith("-I ")])

    def test_an_existing_network_that_allows_worker_traffic_stops_the_deploy(self):
        result, log = self.deploy(icc="true", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fleet-workers allows inter-container traffic", result.stderr)
        self.assertFalse([line for line in log if "docker build" in line
                          or "enable --now agent-fleet-scan.timer" in line])

    def test_image_and_broker_come_before_the_scan_timer(self):
        _, log = self.deploy()
        pin = self.index(log, "-m fleet.pin_worker_image")
        build = self.index(log, "docker build")
        broker = self.index(log, "enable --now fleet-broker.service")
        timer = self.index(log, "enable --now agent-fleet-scan.timer")
        self.assertLess(pin, build)
        self.assertLess(build, broker)
        self.assertLess(broker, timer)
        self.assertIn("python3 -m fleet.image_smoke", log[build])
        self.assertLess(log[build].index("docker build"),
                        log[build].index("python3 -m fleet.image_smoke"))
        self.assertLess(log[build].index("python3 -m fleet.image_smoke"),
                        log[build].index("worker-image.env"))

    def test_a_published_image_prunes_only_the_fleets_own_images(self):
        _, log = self.deploy()
        build = log[self.index(log, "docker build")]
        self.assertIn("docker build -q -t fleet-worker:latest --label io.vapula.fleet=1", build)
        # The host's Docker may be shared: only dangling images with the fleet
        # label go, and the unlabelled build cache is left alone by default.
        self.assertIn("docker image prune -f --filter label=io.vapula.fleet=1", build)
        self.assertEqual(build.count("docker image prune"), 1)
        self.assertNotIn("docker builder prune", build)
        self.assertLess(build.index("worker-image.env"), build.index("docker image prune -f"))
        self.assertIn("|| echo 'could not prune the fleet images or build cache' >&2", build)

    def test_an_install_that_opts_in_also_trims_the_build_cache(self):
        _, log = self.deploy(operator_config=DEVBOX_INSTALL + "FLEET_DOCKER_PRUNE_BUILD_CACHE=yes\n")
        build = log[self.index(log, "docker build")]
        # An age keeps every record the build that just ran used; a size cap did not.
        self.assertIn("docker builder prune -f --all --filter until=168h", build)
        self.assertNotIn("max-used-space", build)
        self.assertEqual(build.count("docker builder prune"), 3)
        # Dangling images hold the cache records they came from, so they go first.
        self.assertLess(build.index("docker image prune -f --filter label=io.vapula.fleet=1"),
                        build.index("docker builder prune"))

    def test_a_worker_image_without_agy_deploys_and_leaves_antigravity_unavailable(self):
        result, log = self.deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        copy = log[self.index(log, "docker cp")]
        self.assertGreater(self.index(log, "docker cp"), self.index(log, "docker build"))
        for has_agy in (True, False):
            with self.subTest(has_agy=has_agy), tempfile.TemporaryDirectory() as tmp:
                home, fake = Path(tmp) / "home", Path(tmp) / "bin"
                (home / ".config/agent-fleet").mkdir(parents=True)
                (home / ".config/agent-fleet/worker-image.env").write_text("FLEET_AGENT_IMAGE=sha256:abc\n")
                (home / "agent-fleet/bin").mkdir(parents=True)
                (home / "agent-fleet/bin/agy").write_text("old build")
                fake.mkdir()
                (fake / "docker").write_text(textwrap.dedent(f"""\
                    #!/bin/sh
                    case "$1" in
                      create) echo cid1 ;;
                      cp) {'printf new > "$3"' if has_agy else 'exit 1'} ;;
                    esac
                """))
                (fake / "docker").chmod(0o755)
                ran = subprocess.run(["bash", "-c", copy], capture_output=True, text=True,
                                     env={"HOME": str(home), "PATH": f"{fake}:/usr/bin:/bin"})
                self.assertEqual(ran.returncode, 0, ran.stderr)
                agy = home / "agent-fleet/bin/agy"
                if has_agy:
                    self.assertEqual(agy.read_text(), "new")
                    self.assertEqual(agy.stat().st_mode & 0o777, 0o755)
                else:
                    # No stale binary is left to report usage for an image that cannot run agy.
                    self.assertFalse(agy.exists())
                    self.assertIn("Antigravity stays unavailable", ran.stderr)
                self.assertEqual((home / "agent-fleet/antigravity").stat().st_mode & 0o777, 0o700)
        dockerfile = (SRC / "worker-image/Dockerfile").read_text()
        self.assertIn("warning: agy not installed; Antigravity is unavailable in this image", dockerfile)

    def test_pinned_images_are_pulled_back_after_the_prune_and_before_the_scan_timer(self):
        _, log = self.deploy()
        build = self.index(log, "docker build")
        pinned = self.index(log, "-m fleet.pinned_images")
        self.assertIn("docker image prune -f --filter label=io.vapula.fleet=1", log[build])
        self.assertLess(build, pinned)
        self.assertIn("PYTHONPATH=$HOME/agent-fleet/controller python3 -m fleet.pinned_images", log[pinned])
        self.assertLess(pinned, self.index(log, "enable --now agent-fleet-scan.timer"))

    def test_a_failed_pinned_image_pull_fails_the_deploy(self):
        result, log = self.deploy(pinned_fails=True, ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not pull the controller's pinned images", result.stderr)
        self.assertFalse(any("enable --now agent-fleet-scan.timer" in line for line in log))

    def test_missing_active_messenger_image_stops_before_build(self):
        result, log = self.deploy(pin_fails=True, ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any("-m fleet.pin_worker_image" in line for line in log))
        self.assertFalse(any("docker build" in line for line in log))

    def test_the_image_build_context_carries_eyesol8_at_the_pinned_commit(self):
        self.deploy()
        self.assertIn("worker-image/Dockerfile", self.build_context)
        self.assertIn("worker-image/eyesol8/pyproject.toml", self.build_context)
        deploy = (SRC / "deploy.sh").read_text()
        self.assertIn('EYESOL8_REPO="$FLEET_EYESOL8_REPO"', deploy)  # fleet/install_config.py
        self.assertRegex(deploy, r"FLEET_EYESOL8_REV:-[0-9a-f]{40}\}")

    def test_an_unfetchable_eyesol8_stops_the_deploy_before_the_image_build(self):
        result, log = self.deploy(ok=False, eyesol8_rev="0" * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not fetch Eyesol8", result.stderr)
        self.assertFalse(any("docker build" in line for line in log))
        self.assertFalse(any("enable --now agent-fleet-scan.timer" in line for line in log))

    def test_isolated_worker_network_is_created_before_the_image_and_scan_timer(self):
        _, log = self.deploy()
        # messenger-firewall creates it (test_vapula_firewall_creates_a_missing_network_as_deploy_did).
        network = self.index(log, "sudo /usr/local/sbin/vapula-firewall network")
        self.assertLess(network, self.index(log, "docker build"))
        self.assertLess(network, self.index(log, "enable --now agent-fleet-scan.timer"))

    RESTARTED = "EXEC systemctl --user restart fleet-broker.service"

    def test_changed_broker_defers_even_when_no_workers_are_visible(self):
        # A grant can arrive between any activity check and broker activation.
        result, log = self.deploy(before="a", after="b", workers="", race_grant=True, ok=False)
        self.assertIn("EVENT new worker grant registered after broker check", log)
        self.assertNotIn(self.RESTARTED, log)
        self.assertFalse(any("docker ps -q" in line for line in log))
        self.assertIn("quiesce grant producers", result.stderr)
        self.assertIn("deploy PARTIAL: restart pending for fleet-broker.service", result.stderr)
        result, log = self.deploy(before="a", after="b", workers="abc123", ok=False)
        self.assertNotIn(self.RESTARTED, log)
        self.assertIn("restart pending", result.stderr)
        self.assertIn("deploy PARTIAL: restart pending for fleet-broker.service", result.stderr)

    def test_partial_broker_deploy_stays_pending_until_process_restarts(self):
        _, first_log = self.deploy(before="a", after="b", ok=False)
        stamp_line = next(line for line in reversed(first_log) if "DEPLOYED.json.tmp" in line)
        stamp = json.loads(next(part for part in shlex.split(stamp_line) if part.startswith('{"commit"')))
        self.assertEqual(stamp["broker_invocation"], "a" * 32)
        self.assertEqual(stamp["broker_pending_fingerprint"], "b")

        # UI-managed values can keep the old applied config in the "before"
        # fingerprint until the deployment reaches its finalization step.
        same_process, log = self.deploy(before="a", installed_before="b", after="b",
                                        stamp=json.dumps(stamp), ok=False)
        self.assertNotIn(self.RESTARTED, log)
        self.assertIn("restart pending for fleet-broker.service", same_process.stderr)
        self.assertNotIn('"status": "active"', "\n".join(log))

        restarted, log = self.deploy(before="a", installed_before="b", after="b", stamp=json.dumps(stamp),
                                     broker_invocation="b" * 32)
        self.assertNotIn(self.RESTARTED, log)
        self.assertIn("broker restart observed since prior partial deploy", restarted.stdout)
        self.assertIn('"status": "active"', "\n".join(log))

        changed_candidate, log = self.deploy(before="a", installed_before="b", after="c", stamp=json.dumps(stamp),
                                             broker_invocation="b" * 32, ok=False)
        self.assertIn("restart pending for fleet-broker.service", changed_candidate.stderr)
        self.assertNotIn('"status": "active"', "\n".join(log))

    def test_failed_force_retry_preserves_broker_pending_evidence(self):
        _, first_log = self.deploy(before="a", after="b", ok=False)
        stamp_line = next(line for line in reversed(first_log) if "DEPLOYED.json.tmp" in line)
        stamp = json.loads(next(part for part in shlex.split(stamp_line) if part.startswith('{"commit"')))
        failed, log = self.deploy(before="b", after="b", stamp=json.dumps(stamp),
                                  pin_fails=True, ok=False)
        self.assertNotEqual(failed.returncode, 0)
        staged_line = next(line for line in reversed(log) if "DEPLOYED.json.tmp" in line)
        staged = json.loads(next(part for part in shlex.split(staged_line) if part.startswith('{"commit"')))
        self.assertEqual(staged["status"], "staged")
        self.assertIn("fleet-broker.service", staged["pending_restarts"])
        self.assertIsNone(staged["broker_invocation"])
        self.assertIsNone(staged["broker_pending_fingerprint"])
        retried, log = self.deploy(before="b", after="b", stamp=json.dumps(staged), ok=False)
        self.assertIn("restart pending for fleet-broker.service", retried.stderr)
        self.assertNotIn('"status": "active"', "\n".join(log))

    def test_initial_deploy_failure_records_pending_before_live_files_change(self):
        failed, log = self.deploy(before="a", after="b", pin_fails=True, ok=False)
        self.assertNotEqual(failed.returncode, 0)
        stamp_index = self.index(log, "DEPLOYED.json.tmp")
        self.assertLess(stamp_index, self.index(log, "&& tar -C $HOME/agent-fleet/controller -xf"))
        staged = json.loads(next(part for part in shlex.split(log[stamp_index]) if part.startswith('{"commit"')))
        self.assertIn("fleet-broker.service", staged["pending_restarts"])
        self.assertIsNone(staged["broker_invocation"])
        self.assertIsNone(staged["broker_pending_fingerprint"])
        retried, log = self.deploy(before="b", installed_before="b", after="b",
                                   stamp=json.dumps(staged), ok=False)
        self.assertIn("restart pending for fleet-broker.service", retried.stderr)
        self.assertNotIn('"status": "active"', "\n".join(log))

    def test_restart_of_interrupted_candidate_does_not_certify_an_older_candidate(self):
        _, first_log = self.deploy(before="a", after="b", ok=False)
        first_line = next(line for line in reversed(first_log) if "DEPLOYED.json.tmp" in line)
        pending = json.loads(next(part for part in shlex.split(first_line) if part.startswith('{"commit"')))
        _, interrupted_log = self.deploy(before="b", installed_before="b", after="c",
                                         stamp=json.dumps(pending), pin_fails=True, ok=False)
        staged_line = next(line for line in reversed(interrupted_log) if "DEPLOYED.json.tmp" in line)
        staged = json.loads(next(part for part in shlex.split(staged_line) if part.startswith('{"commit"')))
        # The broker restarted into C. A retry restoring B must not certify D
        # as having loaded B just because B was pending before C was staged.
        result, log = self.deploy(before="c", installed_before="c", after="b",
                                  stamp=json.dumps(staged), broker_invocation="b" * 32, ok=False)
        self.assertIn("restart pending for fleet-broker.service", result.stderr)
        self.assertNotIn('"status": "active"', "\n".join(log))

        # If the restoring-B retry itself stops after writing its staged stamp,
        # a further B retry still must not credit C's running process.
        _, failed_log = self.deploy(before="c", installed_before="c", after="b",
                                    stamp=json.dumps(staged), broker_invocation="b" * 32,
                                    pin_fails=True, ok=False)
        failed_line = next(line for line in reversed(failed_log) if "DEPLOYED.json.tmp" in line)
        failed_stage = json.loads(next(part for part in shlex.split(failed_line) if part.startswith('{"commit"')))
        self.assertIsNone(failed_stage["broker_invocation"])
        self.assertIsNone(failed_stage["broker_pending_fingerprint"])
        retried, log = self.deploy(before="b", installed_before="b", after="b",
                                   stamp=json.dumps(failed_stage), broker_invocation="b" * 32, ok=False)
        self.assertIn("restart pending for fleet-broker.service", retried.stderr)
        self.assertNotIn('"status": "active"', "\n".join(log))

    def test_broker_is_not_restarted_when_docker_cannot_be_asked(self):
        result, log = self.deploy(before="a", after="b", docker_fails=True, ok=False)
        self.assertNotIn(self.RESTARTED, log)
        self.assertIn("restart pending", result.stderr)

    def test_broker_is_not_restarted_while_a_scan_runs(self):
        result, log = self.deploy(before="a", after="b", scanning="yes", ok=False)
        self.assertNotIn(self.RESTARTED, log)
        self.assertIn("restart pending", result.stderr)

    def test_deploy_does_not_attempt_a_broker_restart_that_would_fail(self):
        result, log = self.deploy(before="a", after="b", restart_rc=1, ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(self.RESTARTED, log)
        self.assertIn("deploy PARTIAL: restart pending for fleet-broker.service", result.stderr)

    def test_broker_fingerprint_covers_its_code_and_unit_around_the_install(self):
        _, log = self.deploy(before="a", after="b", ok=False)
        prints = [i for i, line in enumerate(log) if "| sha256sum" in line]
        self.assertEqual(len(prints), 3)
        command = log[prints[0]]
        self.assertEqual(command.replace("'before'", "'phase'"),
                         log[prints[2]].replace("'after'", "'phase'"))
        self.assertIn("'installed'", log[prints[1]])
        self.assertIn("{ sha256sum ", command)
        self.assertNotIn("sudo", command)
        for path in ("/controller/broker/service.py", "/controller/fleet/subscription.py",
                     "/controller/fleet/__init__.py", "$HOME/.config/systemd/user/fleet-broker.service"):
            self.assertIn(path, command)
        self.assertNotIn("/controller/vapula/", command)
        self.assertNotIn("/controller/fleet/isolation.py", command)
        # A missing file must change the digest, not vanish from it.
        self.assertIn("2>&1;", command)
        self.assertIn("} | sha256sum", command)
        self.assertLess(prints[0], self.index(log, "/controller.tar"))
        self.assertGreater(prints[2], self.index(log, "enable --now fleet-broker.service"))

    def test_unchanged_broker_is_never_restarted(self):
        result, log = self.deploy(before="same", after="same")
        self.assertNotIn(self.RESTARTED, log)
        self.assertFalse(any("name=^fleet-worker-" in line for line in log))
        self.assertIn("broker unchanged", result.stdout)

    def test_shared_skills_checkout_is_cloned_or_pulled_before_the_scan_timer(self):
        _, log = self.deploy()
        skills = self.index(log, "agent-fleet/skills")
        self.assertIn("pull --ff-only", log[skills])
        self.assertIn("git clone", log[skills])
        self.assertIn("git@gitea.example:acme/fleet-skills.git", log[skills])
        # A missing repository warns rather than failing the deploy.
        self.assertIn("workers start without fleet skills", log[skills])
        self.assertLess(skills, self.index(log, "enable --now agent-fleet-scan.timer"))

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
        self.assertIn("broker started", result.stdout)

    def test_first_install_creates_agent_fleet_as_deploy_user_before_stamp(self):
        _, log = self.deploy(active="no")
        directory = next(line for line in log if line.startswith("mkdir -p $HOME/agent-fleet/controller "))
        self.assertLess(log.index(directory), self.index(log, "DEPLOYED.json.tmp"))
        self.assertLess(self.index(log, "DEPLOYED.json.tmp"), self.index(log, "&& tar -C $HOME/agent-fleet/controller -xf"))
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, "HOME": home}
            subprocess.run(["bash", "-c", directory], check=True, env=env)
            parent = Path(home) / "agent-fleet"
            self.assertEqual(parent.stat().st_uid, os.getuid())
            (parent / "broker").mkdir()

    def test_vapula_modules_ui_and_unit_are_shipped_and_started_only_when_configured(self):
        script = (SRC / "deploy.sh").read_text()
        self.assertIn("'vapula/*.py'", script)
        _, log = self.deploy()
        staged = self.index(log, "/controller.tar")
        self.assertTrue(any(line.startswith("sha256sum ") and
                            line.endswith("/controller/vapula/engine.py") for line in log))
        self.assertTrue(any("py_compile" in line and "/vapula/engine.py" in line for line in log))
        self.assertNotIn("playwright-backend", script)
        self.assertIn("vapula-ui/dist", script)
        ui = self.index(log, "agent-fleet/vapula-ui")
        # The unit file itself: the handoff pilot step reads vapula.service's environment earlier.
        unit = self.index(log, "/tmp/vapula.service")
        deps = self.index(log, "/usr/bin/uv' pip install --python")
        self.assertLess(staged, ui)
        self.assertLess(deps, ui)
        self.assertLess(ui, unit)
        start = next(line for line in log if "enable vapula.service" in line)
        self.assertIn("if [ -f $HOME/.config/vapula/config.json ]", start)
        self.assertIn("not started", start)

    def test_the_handoff_pilot_is_refreshed_only_when_vapula_names_one(self):
        _, log = self.deploy()
        self.assertFalse(any("vapula.handoff_refresh" in line for line in log))
        pilot = {"FAKE_HANDOFF_ENV": "VAPULA_EXPOSURE=local VAPULA_HANDOFF_CONFIG=/home/u/handoff.json"}
        for rc in ("0", "1"):
            with self.subTest(rc=rc), unittest.mock.patch.dict(os.environ, {**pilot, "FAKE_HANDOFF_RC": rc}):
                result, log = self.deploy()
                self.assertEqual(result.returncode, 0, result.stderr)
                refresh = self.index(log, "-m vapula.handoff_refresh '/home/u/handoff.json'")
                self.assertIn("/opencode-vapula/strict-image.Dockerfile", log[refresh])
                self.assertLess(refresh, self.index(log, "/tmp/vapula.service"))
                self.assertEqual("could not refresh the handoff pilot" in result.stderr, rc == "1")

    def test_scan_timer_keeps_its_pre_deploy_state(self):
        cases = {"new": "then systemctl --user enable --now agent-fleet-scan.timer; else echo 'no "
                        "~/.config/agent-fleet/gitea-token; scanner and watchdog left off until "
                        "python3 -m vapula.bootstrap --start'; fi",
                 "enabled active": "systemctl --user enable --now agent-fleet-scan.timer",
                 "enabled inactive": "systemctl --user enable agent-fleet-scan.timer",
                 "disabled active": "systemctl --user start agent-fleet-scan.timer"}
        for state, expected in cases.items():
            with self.subTest(state=state):
                result, log = self.deploy(timer=state)
                install = self.index(log, "install -m 0644 /tmp/agent-fleet-scan.timer")
                self.assertTrue(log[install].endswith(expected), log[install])
                self.assertLess(self.index(log, "is-enabled --quiet $unit"),
                                self.index(log, "/controller.tar"))

    def test_a_new_host_without_a_bot_token_keeps_the_fleet_timers_off(self):
        _, log = self.deploy(timer="new")
        scan = log[self.index(log, "install -m 0644 /tmp/agent-fleet-scan.timer")]
        self.assertIn("if [ -s $HOME/.config/agent-fleet/gitea-token ]; then systemctl --user enable --now "
                      "agent-fleet-scan.timer", scan)
        watchdog = log[self.index(log, "install -m 0644 /tmp/agent-fleet-watchdog.timer")]
        self.assertIn("if [ -s $HOME/.config/agent-fleet/gitea-token ]; then systemctl --user enable --now "
                      "agent-fleet-watchdog.timer", watchdog)

    def test_a_paused_watchdog_stays_paused_on_redeploy_with_a_bot_token(self):
        _, log = self.deploy(timer="disabled inactive")
        install = log[self.index(log, "install -m 0644 /tmp/agent-fleet-watchdog.timer")]
        self.assertTrue(install.endswith("&& true"), install)
        self.assertLess(self.index(log, "unit=agent-fleet-watchdog.timer"),
                        self.index(log, "/controller.tar"))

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
        self.assertTrue(any(line.startswith("sha256sum ") and line.endswith("/controller/fleet/isolation.py")
                            for line in log))

    def test_deploy_outside_a_git_checkout_fails_before_touching_the_host(self):
        with tempfile.TemporaryDirectory() as copy:
            script = Path(copy) / "deploy.sh"
            script.write_text((SRC / "deploy.sh").read_text())
            result, log = self.deploy(ok=False, script=script)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must run from a git checkout", result.stderr)
        self.assertEqual(log, [])

    def test_vapula_restarts_only_with_no_direct_workers_running(self):
        result, log = self.deploy(direct="")
        self.assertLess(self.index(log, "enable vapula.service"),
                        self.index(log, "systemctl --user restart vapula.service"))
        self.assertIn("vapula restarted", result.stdout)
        result, log = self.deploy(direct="abc123", ok=False)
        self.assertFalse([line for line in log if "restart vapula.service" in line])
        self.assertIn("vapula restart pending", result.stderr)

    def test_vapula_restarts_with_a_reattachable_opencode_direct_worker(self):
        from vapula.store import Store
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "vapula.db"
            store = Store(db)
            thread = store.create_direct("local", "lab/repo", "task")
            attempt = store.new_attempt(thread, "main", "/w", "local", runtime="opencode")
            store.update_attempt(attempt, container="fleet-direct-live", endpoint="http://host:4096",
                                 key="secret", conversation="ses-test", opencode_user_id="msg-test")
            with unittest.mock.patch.dict(os.environ, {"VAPULA_DB": str(db)}):
                result, log = self.deploy(direct="fleet-direct-live")
        self.assertIn("vapula restarted", result.stdout)
        self.assertTrue(any("restart vapula.service" in line for line in log))

    def test_vapula_defers_when_one_direct_worker_is_not_reattachable(self):
        from vapula.store import Store
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "vapula.db"
            store = Store(db)
            thread = store.create_direct("local", "lab/repo", "task")
            attempt = store.new_attempt(thread, "main", "/w", "local", runtime="opencode")
            store.update_attempt(attempt, container="fleet-direct-live", endpoint="http://host:4096",
                                 key="secret", conversation="ses-test", opencode_user_id="msg-test")
            with unittest.mock.patch.dict(os.environ, {"VAPULA_DB": str(db)}):
                result, log = self.deploy(direct="fleet-direct-live\nfleet-direct-unknown", ok=False)
        self.assertIn("vapula restart pending", result.stderr)
        self.assertFalse(any("restart vapula.service" in line for line in log))

    def test_pending_messenger_restart_names_blockers_and_unrecorded_ones(self):
        from vapula.store import Store
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "messenger.db"
            store = Store(db)
            thread = store.create_direct("local", "lab/repo", "task")
            attempt = store.new_attempt(thread, "main", "/w", "local")
            store.update_attempt(attempt, container="fleet-direct-live")
            with unittest.mock.patch.dict(os.environ, {"VAPULA_DB": str(db)}):
                result, log = self.deploy(direct="fleet-direct-live\nfleet-direct-legacy", ok=False)
        self.assertFalse([line for line in log if "restart vapula.service" in line])
        self.assertIn("fleet-direct-live\tlive", result.stderr)
        self.assertIn("fleet-direct-legacy\tunrecorded", result.stderr)
        self.assertIn("docker rm --force --volumes NAME", result.stderr)
        report = next(line for line in log if "vapula.direct_containers" in line)
        self.assertIn("fleet-direct-live fleet-direct-legacy", report)
        self.assertFalse([line for line in log if line.startswith("docker rm")])

    def test_pending_messenger_restart_without_a_report_still_lists_blockers(self):
        # A failing report (here: the store path is a directory) falls back to names.
        with tempfile.TemporaryDirectory() as not_a_db, \
                unittest.mock.patch.dict(os.environ, {"VAPULA_DB": not_a_db}):
            result, _ = self.deploy(direct="fleet-direct-a", ok=False)
        self.assertIn("  fleet-direct-a\n", result.stderr)
        self.assertNotIn("unrecorded", result.stderr)
        self.assertIn("vapula restart pending", result.stderr)

    def test_broker_unit_is_sandboxed_without_needing_user_namespaces(self):
        unit = (UNITS / "fleet-broker.service").read_text()
        settings = dict(line.split("=", 1) for line in unit.splitlines()
                        if "=" in line and not line.startswith("#"))
        for key in ("NoNewPrivileges", "LockPersonality", "RestrictRealtime", "RestrictSUIDSGID"):
            self.assertEqual(settings[key], "yes")
        self.assertEqual(settings["SystemCallArchitectures"], "native")
        self.assertEqual(set(settings["RestrictAddressFamilies"].split()),
                         {"AF_UNIX", "AF_INET", "AF_INET6", "AF_NETLINK"})
        self.assertEqual(settings["UMask"], "0077")
        # User-namespace sandboxing, verified on ctrlhost 2026-10-04.
        self.assertEqual(settings["ProtectSystem"], "strict")
        self.assertEqual(settings["PrivateTmp"], "yes")
        # The broker's own state, and the Antigravity home agy may rewrite during its usage poll.
        self.assertEqual(self.unit_values("fleet-broker.service")["ReadWritePaths"],
                         ["%h/agent-fleet/broker", "-%h/agent-fleet/antigravity"])

    @staticmethod
    def unit_values(name):
        values = {}
        for line in (UNITS / name).read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                values.setdefault(key, []).append(value)
        return values

    def test_watchdog_unit_may_write_only_its_state_and_beads(self):
        values = self.unit_values("agent-fleet-watchdog.service")
        self.assertEqual(values["ProtectSystem"], ["strict"])
        self.assertEqual(values["PrivateTmp"], ["yes"])
        writable = " ".join(values["ReadWritePaths"]).split()
        self.assertIn("%h/.local/state/agent-fleet", writable)  # FLEET_STATE_DIR
        self.assertIn("%h/agent-fleet/beads", writable)  # contains FLEET_BEADS_DIR
        self.assertEqual(values["Environment"][0], "FLEET_STATE_DIR=%h/.local/state/agent-fleet")

    def test_watchdog_waits_after_boot_and_does_not_order_on_a_system_target(self):
        # vap-ww40: a user manager has no network-online.target, so only the
        # boot delay (and the script's Gitea retry) keeps the first run off a
        # network that is not up yet.
        timer = self.unit_values("agent-fleet-watchdog.timer")
        self.assertEqual(timer["OnBootSec"], ["3min"])
        self.assertEqual(timer["OnUnitActiveSec"], ["5min"])
        service = self.unit_values("agent-fleet-watchdog.service")
        for key in ("After", "Wants", "Requires"):
            self.assertNotIn("network-online.target", " ".join(service.get(key, [])))

    def test_no_user_unit_orders_on_network_online_target(self):
        # vap-qkda: these are user units, and the ctrlhost user manager has no
        # network-online.target, so After=/Wants= on it would order nothing.
        for unit in sorted(SRC.glob("*.service")):
            settings = [line for line in unit.read_text().splitlines() if not line.startswith("#")]
            self.assertNotIn("network-online.target", "\n".join(settings), unit.name)

    def test_watchdog_reaches_the_scanners_beads_server_stubs(self):
        # vap-ek2: the watchdog heartbeats fleet claims through the same
        # server-mode stubs the scanner made, inside its writable beads tree.
        scan = self.unit_values("agent-fleet-scan.service")["Environment"]
        watchdog = self.unit_values("agent-fleet-watchdog.service")["Environment"]
        stubs = [value for value in scan if value.startswith("BEADS_ROOT=")]
        self.assertEqual(stubs, ["BEADS_ROOT=%h/agent-fleet/beads"])
        self.assertIn(stubs[0], watchdog)

    def test_units_that_need_sudo_and_docker_bind_mounts_stay_unnamespaced(self):
        # PrivateUsers (implied in user units) defeats setuid sudo, and
        # PrivateTmp hides /tmp/fleet-verify-* from the Docker daemon.
        for name in ("agent-fleet-scan.service", "vapula.service"):
            with self.subTest(name):
                values = self.unit_values(name)
                for key in ("ProtectSystem", "PrivateTmp", "PrivateUsers", "ProtectHome",
                            "NoNewPrivileges"):
                    self.assertNotIn(key, values)

    def test_sandboxed_write_paths_exist_before_their_units_start(self):
        _, log = self.deploy()
        broker = self.index(log, "install -m 0644 /tmp/fleet-broker.service")
        self.assertIn("mkdir -p -m 0700 $HOME/agent-fleet/broker", log[broker])
        watchdog = self.index(log, "install -m 0644 /tmp/agent-fleet-watchdog.service")
        self.assertIn("mkdir -p $HOME/.local/state/agent-fleet", log[watchdog])
        self.assertLess(self.index(log, "fleet-beads-seed.sh'"), watchdog)

    def old_home(self, root):
        """A ctrlhost home as it was before vap-oek8.3: Vapula as fleet-messenger."""
        home = Path(root) / "home"
        for relative, text in {".config/agent-fleet/messenger.json": "{}",
                               ".config/agent-fleet/messenger-gitea-token": "gitea",
                               ".config/agent-fleet/fleet-settings.json": "{}",
                               ".config/systemd/user/fleet-messenger.service": "[Unit]",
                               ".local/state/fleet-messenger/messenger.db": "db",
                               ".local/state/fleet-messenger/messenger.db-wal": "wal",
                               "agent-fleet/messenger-token": "token",
                               "agent-fleet/messenger-venv/bin/python": "",
                               "agent-fleet/messenger-ui/index.html": ""}.items():
            (home / relative).parent.mkdir(parents=True, exist_ok=True)
            (home / relative).write_text(text)
        return home

    def test_the_first_deploy_moves_fleet_messenger_to_vapula_before_the_restart(self):
        with tempfile.TemporaryDirectory() as root:
            home = self.old_home(root)
            result, log = self.deploy(migrate_home=home)
            files = sorted(str(p.relative_to(home)) for p in home.rglob("*") if p.is_file())
        self.assertEqual(files, [".config/agent-fleet/fleet-settings.json", ".config/vapula/config.json",
                                 ".config/vapula/gitea-token", ".local/state/vapula/vapula.db",
                                 ".local/state/vapula/vapula.db-wal", "agent-fleet/vapula-token"])
        move = self.index(log, "disable --now fleet-messenger.service")
        self.assertLess(move, self.index(log, "systemctl --user restart vapula.service"))
        self.assertIn("EXEC systemctl --user disable --now fleet-messenger.service", log)
        self.assertIn("EXEC systemctl --user enable vapula.service", log)
        self.assertIn("vapula: moved from fleet-messenger.service", result.stdout)

    def test_the_first_deploy_moves_worker_checkouts_before_the_units_name_the_new_path(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            (home / "openhands/projects/d-abc-1").mkdir(parents=True)
            (home / "openhands/projects/d-abc-1/file").write_text("work")
            result, log = self.deploy(workspace_home=home)
            old = home / "openhands/projects"
            self.assertTrue(old.is_symlink())
            self.assertEqual((old / "d-abc-1/file").read_text(), "work")
            self.assertEqual((home / "vapula/projects/d-abc-1/file").read_text(), "work")
        self.assertIn("workspaces: moved", result.stdout)
        moved = self.index(log, "workspace-migrate.sh'")
        self.assertLess(moved, self.index(log, "install -m 0644 /tmp/agent-fleet-scan.service"))
        self.assertLess(moved, self.index(log, "install -m 0644 /tmp/vapula.service"))
        self.assertLess(self.index(log, "scp " + str(snapshot_source() / "scripts/workspace-migrate.sh")), moved)

    def test_a_failed_checkout_move_stops_the_deploy_before_the_units_change(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            (home / "openhands/projects").mkdir(parents=True)
            (home / ".local/state/agent-fleet").mkdir(parents=True)
            lock = (home / ".local/state/agent-fleet/scanner.lock").open("w")
            self.addCleanup(lock.close)
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)  # a scan in progress
            result, log = self.deploy(workspace_home=home, ok=False)
            self.assertTrue((home / "openhands/projects").is_dir())
            self.assertFalse((home / "openhands/projects").is_symlink())
            self.assertFalse((home / "vapula/projects").exists())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("the worker checkouts were not moved", result.stderr)
        self.assertFalse([line for line in log if "/tmp/agent-fleet-scan.service" in line and "install" in line])
        self.assertFalse([line for line in log if "/tmp/vapula.service" in line and "install" in line])

    def test_vapula_and_the_scanner_use_the_renamed_checkout_root(self):
        for name in ("vapula.service", "agent-fleet-scan.service"):
            with self.subTest(name):
                self.assertIn("FLEET_WORKSPACE_ROOT=%h/vapula/projects",
                              self.unit_values(name)["Environment"])

    def test_a_second_move_never_overwrites_what_the_first_one_moved(self):
        with tempfile.TemporaryDirectory() as root:
            home = self.old_home(root)
            (home / ".config/vapula").mkdir(parents=True)
            (home / ".config/vapula/config.json").write_text("kept")
            self.deploy(migrate_home=home)
            self.assertEqual((home / ".config/vapula/config.json").read_text(), "kept")
            self.assertEqual((home / ".config/agent-fleet/messenger.json").read_text(), "{}")

    def test_the_move_waits_for_running_direct_workers(self):
        with tempfile.TemporaryDirectory() as root:
            home = self.old_home(root)
            result, log = self.deploy(migrate_home=home, direct="fleet-direct-abc", ok=False)
            self.assertTrue((home / ".local/state/fleet-messenger/messenger.db").exists())
        self.assertFalse([line for line in log if "fleet-messenger.service" in line and "disable" in line])
        self.assertFalse([line for line in log if "restart vapula.service" in line])
        self.assertIn("deploy again", result.stderr)

    def test_avatars_directory_exists_before_messenger_is_enabled(self):
        _, log = self.deploy()
        messenger = self.index(log, "install -m 0644 /tmp/vapula.service")
        line = log[messenger]
        self.assertIn("install -d -m 0755 $HOME/agent-fleet/avatars", line)
        self.assertLess(line.index("agent-fleet/avatars"), line.index("enable vapula.service"))

    def test_units_leave_models_endpoint_and_threshold_to_the_settings(self):
        for unit in ("vapula.service", "agent-fleet-scan.service"):
            text = (UNITS / unit).read_text()
            for name in ("FLEET_OPENCODE_MODEL", "FLEET_CLAUDE_MODEL", "FLEET_OPENCODE_BASE_URL",
                         "FLEET_USAGE_THRESHOLD"):
                self.assertNotIn(name, text, f"{unit} sets {name}; fleet-settings.json owns it")

    def test_fleet_settings_modules_are_shipped(self):
        _, log = self.deploy()
        for module in ("fleet/settings.py", "vapula/agents.py", "vapula/models.py",
                       "vapula/avatars.py"):
            with self.subTest(module):
                self.assertTrue(any(line.startswith("sha256sum ") and
                                    line.endswith("/controller/" + module) for line in log))

    def test_web_search_is_started_before_its_url_is_handed_to_workers(self):
        _, log = self.deploy()
        up = self.index(log, "docker compose -p fleet-search")
        self.assertIn("up -d --wait --remove-orphans", log[up])  # drops the old local SearXNG
        self.assertLess(log[up].index("up -d --wait"), log[up].index("FLEET_SEARXNG_MCP_URL"))
        self.assertLess(up, self.index(log, "enable --now agent-fleet-scan.timer"))
        self.assertLess(up, self.index(log, "enable vapula.service"))
        for unit in ("vapula.service", "agent-fleet-scan.service"):
            with self.subTest(unit):
                self.assertIn("EnvironmentFile=-%h/.config/agent-fleet/search.env",
                              (UNITS / unit).read_text())

    def test_the_catalog_answers_before_its_url_is_handed_to_workers(self):
        _, log = self.deploy()
        start = self.index(log, "restart fleet-catalog.service")
        self.assertLess(log[start].index("restart fleet-catalog.service"), log[start].index("/health"))
        self.assertLess(log[start].index("/health"), log[start].index("echo FLEET_CATALOG_URL="))
        self.assertLess(start, self.index(log, "enable --now agent-fleet-scan.timer"))
        self.assertLess(start, self.index(log, "enable vapula.service"))
        self.assertIn("'catalog/*.py'", (SRC / "deploy.sh").read_text())
        for unit in ("vapula.service", "agent-fleet-scan.service"):
            with self.subTest(unit):
                self.assertIn("EnvironmentFile=-%h/.config/agent-fleet/catalog.env",
                              (UNITS / unit).read_text())

    def test_search_uses_the_configured_searxng_and_mcp_listens_only_where_workers_reach_it(self):
        compose = (SRC / "search/compose.yml").read_text()
        self.assertIn("SEARXNG_URL=${FLEET_SEARXNG_URL:?", compose)
        self.assertNotIn("searxng/searxng", compose)  # no local SearXNG (vap-z8ug)
        self.assertIn('"${FLEET_DOCKER_HOST_IP:-172.17.0.1}:8791:8080"', compose)
        self.assertNotIn("0.0.0.0:", compose.replace("MCP_HTTP_HOST=0.0.0.0", ""))

    def test_vapula_unit_is_a_plain_lan_service_without_test_overrides(self):
        unit = (UNITS / "vapula.service").read_text()
        self.assertNotIn("VAPULA_SKIP_WRITE_CHECK", unit)
        self.assertIn("VAPULA_PORT=8800", unit)
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("-m vapula", unit)
        self.assertIn("vapula-venv/bin/python", unit)
        self.assertIn("FLEET_GITEA_TOKEN_FILE=%h/.config/vapula/gitea-token", unit)
        self.assertIn("Environment=VAPULA_BEADS_DIR=%h/agent-fleet/beads/messenger", unit)
        self.assertIn("Environment=BD_BIN=%h/.local/bin/bd", unit)

    IO_DROP_INS = {"system.conf.d/io-accounting.conf": ("system.conf.d/io-accounting.conf",
                                                        "[Manager]", "DefaultIOAccounting=yes"),
                   "user.conf.d/io-accounting.conf": ("user.conf.d/io-accounting.conf",
                                                      "[Manager]", "DefaultIOAccounting=yes"),
                   "system/user@.service.d/delegate-io.conf": ("user@.service.d/delegate-io.conf",
                                                               "[Service]",
                                                               "Delegate=cpu cpuset io memory pids")}

    def test_io_accounting_drop_ins_enable_accounting_and_delegate_io(self):
        for installed, (repo, section, setting) in self.IO_DROP_INS.items():
            with self.subTest(installed):
                lines = [line for line in (SRC / "systemd" / repo).read_text().splitlines()
                         if line and not line.startswith("#")]
                self.assertEqual(lines, [section, setting])

    def test_deploy_installs_missing_io_drop_ins_root_owned_and_asks_for_a_reboot(self):
        result, log = self.deploy(io_etc={})
        self.assertEqual(self.io_files, {
            installed: ((SRC / "systemd" / repo).read_text(), 0o644)
            for installed, (repo, _, _) in self.IO_DROP_INS.items()})
        installs = [line for line in log if line.startswith("sudo install -D ")]
        self.assertEqual(len(installs), 3)
        for line in installs:
            self.assertIn("-m 0644 -o root -g root", line)
        self.assertIn("reboot 192.168.1.154 for them to take effect", result.stdout)
        self.assertIn("dest=/etc/systemd/", log[self.index(log, "io-accounting:")])

    def test_deploy_rewrites_only_io_drop_ins_whose_content_differs(self):
        current = {installed: (SRC / "systemd" / repo).read_text()
                   for installed, (repo, _, _) in self.IO_DROP_INS.items()}
        result, log = self.deploy(io_etc=current)
        self.assertFalse([line for line in log if line.startswith("sudo install -D ")])
        self.assertNotIn("reboot", result.stdout)
        stale = {**current, "user.conf.d/io-accounting.conf": "old\n"}
        result, log = self.deploy(io_etc=stale)
        installs = [line for line in log if line.startswith("sudo install -D ")]
        self.assertEqual(len(installs), 1)
        self.assertIn("user.conf.d/io-accounting.conf", installs[0])
        self.assertEqual(self.io_files["user.conf.d/io-accounting.conf"][0],
                         current["user.conf.d/io-accounting.conf"])
        self.assertIn("reboot 192.168.1.154", result.stdout)

    def test_io_drop_ins_never_reload_or_reboot_and_a_failed_install_stops_the_deploy(self):
        _, log = self.deploy(io_state="io-accounting: /etc/systemd/user.conf.d/io-accounting.conf")
        line = log[self.index(log, "io-accounting:")]
        for word in ("daemon-reexec", "daemon-reload", "reboot", "systemctl"):
            self.assertNotIn(word, line)
        result, _ = self.deploy(io_state="", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not install the IO accounting drop-ins", result.stderr)
        self.assertNotIn("deploy OK", result.stdout)

    def test_sysbox_is_installed_as_root_last_after_the_port_probe(self):
        result, log = self.deploy()
        self.assertIn("sysbox: present", result.stdout)
        shipped = next(i for i, line in enumerate(log) if line.startswith("scp ") and "sysbox-install.sh" in line)
        self.assertIn("/tmp/fleet-deploy.ABCDEFGHIJ/", log[shipped])
        run = self.index(log, "sysbox-install.sh' ")
        self.assertIn("sudo bash '/tmp/fleet-deploy.ABCDEFGHIJ/sysbox-install.sh' "
                      "'/tmp/fleet-deploy.ABCDEFGHIJ'", log[run])
        self.assertLess(shipped, run)
        self.assertGreater(run, self.index(log, "--network fleet-workers"))

    def test_a_skipped_sysbox_install_only_warns(self):
        result, _ = self.deploy(sysbox_state="sysbox: skipped: only 3 GB free under /var/lib/docker, 5 GB needed")
        self.assertIn("only 3 GB free", result.stderr)
        self.assertIn("live checks cannot run until it is installed", result.stderr)
        self.assertIn("deploy OK", result.stdout)

    def test_a_failed_sysbox_install_fails_the_deploy(self):
        for state, rc in (("", 1), ("sysbox-install: docker0 is no longer 172.17.0.1/16", 1), ("garbage", 0)):
            with self.subTest(state=state):
                result, _ = self.deploy(sysbox_state=state, sysbox_rc=rc, ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("could not install the Sysbox runtime", result.stderr)
                self.assertNotIn("deploy OK", result.stdout)


    # The only commands the deploy may run as root: the firewall scripts,
    # the IO-accounting drop-ins, the retired messenger firewall, Sysbox, and
    # the one-time ownership repair of the controller directory.
    ROOT_COMMANDS = ("chown -h -R -P $(id -un): $HOME/agent-fleet/controller",
                     "install -m 0755 -o root -g root '/tmp/fleet-deploy.ABCDEFGHIJ/vapula-firewall.sh' "
                     "/usr/local/sbin/vapula-firewall",
                     "install -m 0755 -o root -g root '/tmp/fleet-deploy.ABCDEFGHIJ/beads-firewall.sh' "
                     "/usr/local/sbin/beads-firewall",
                     "/usr/local/sbin/vapula-firewall", "/usr/local/sbin/beads-firewall",
                     "install -D -m 0644 -o root -g root $src $dest",
                     "rm -f /usr/local/sbin/messenger-firewall",
                     "bash '/tmp/fleet-deploy.ABCDEFGHIJ/sysbox-install.sh'")

    def root_commands(self, log):
        import re
        return [m.group(1).strip() for line in log if not line.startswith(("sudo ", "EXEC ", "scp "))
                for m in re.finditer(r"(?:^|[\s;&|{(])sudo (.+?)(?=$|\s(?:&&|\|\||;|\|)\s?)", line)]

    def test_only_root_level_steps_run_with_sudo(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "migrate-home"
            (home / ".config/agent-fleet").mkdir(parents=True)
            (home / ".config/agent-fleet/messenger.json").write_text("{}")
            _, log = self.deploy(ownership="foreign 3 fleet $HOME/agent-fleet/controller/DEPLOYED.json",
                                 migrate_home=home, ok=False)
        found = self.root_commands(log)
        self.assertTrue(found)
        for command in found:
            with self.subTest(command=command):
                self.assertTrue(command.startswith(self.ROOT_COMMANDS), command)
        for step in ("sha256sum", "tee", "mv ", "tar ", "python3", "mkdir", "chmod", "cmp", "install -d"):
            self.assertFalse([c for c in found if c.startswith(step)], step)

    def test_a_controller_with_foreign_files_is_taken_back_once_before_anything_is_written(self):
        result, log = self.deploy(ownership="foreign 121 fleet $HOME/agent-fleet/controller/DEPLOYED.json")
        chowns = [i for i, line in enumerate(log) if "chown" in line]
        self.assertEqual(len(chowns), 1, [log[i] for i in chowns])
        self.assertEqual(log[chowns[0]], "sudo chown -h -R -P $(id -un): $HOME/agent-fleet/controller")
        self.assertLess(chowns[0], self.index(log, "DEPLOYED.json.tmp"))
        self.assertLess(chowns[0], self.index(log, "mktemp -d /tmp/fleet-deploy"))
        self.assertGreater(chowns[0], self.index(log, "bd --version"))
        self.assertIn("holds 121 path(s) not owned by fleet (first: $HOME/agent-fleet/controller/DEPLOYED.json)",
                      result.stdout)
        self.assertIn("root actions: chown -R fleet: $HOME/agent-fleet/controller (121 paths, once); "
                      "install /usr/local/sbin/vapula-firewall; vapula-firewall network", result.stdout)

    def test_an_owned_controller_needs_no_chown_and_the_root_actions_are_summarised(self):
        result, log = self.deploy()
        self.assertFalse([line for line in log if "chown" in line])
        summary = next(line for line in result.stdout.splitlines() if line.startswith("root actions: "))
        self.assertEqual(summary, "root actions: install /usr/local/sbin/vapula-firewall; vapula-firewall network; "
                                  "install /usr/local/sbin/beads-firewall; beads-firewall; vapula-firewall; "
                                  "sysbox-install.sh (present)")

    def test_an_unreadable_ownership_check_stops_the_deploy(self):
        result, log = self.deploy(ownership="", ok=False)
        self.assertIn("could not check who owns", result.stderr)
        self.assertFalse([line for line in log if "fleet-deploy" in line])


if __name__ == "__main__":
    unittest.main()

# A host that is not ctrlhost: another account, Gitea, model endpoint, beads
# address and Docker bridge, with search and the FetchMcp tunnel off.
NEW_HOST_CONFIG = """\
FLEET_HOST=ops@fleet.example.net
GITEA_URL=https://gitea.example.net
VAPULA_EXPOSURE=local
VAPULA_PUBLIC_ORIGIN=
FLEET_CATALOG_OWNERS=acme
FLEET_OPS_REPO=acme-bot/fleet-ops
FLEET_SKILLS_REPO=
FLEET_EYESOL8_REPO=https://gitea.example.net/acme/Eyesol8.git
BEADS_BACKUP_GIT_URL=git@gitea.example.net:acme/beads-backup.git
FLEET_DOCKER_HOST_IP=172.31.0.1
FLEET_BROKER_UPSTREAM=
FLEET_OPENCODE_BASE_URL=http://10.0.0.20:11434/v1
FLEET_OPENCODE_MODEL=test-coder-model:30b
FLEET_SEARXNG_URL=
BEADS_SERVER_HOST=10.0.0.5
FLEET_MCP_TUNNEL_HOST=
FLEET_MCP_TUNNEL_FORWARD=
FLEET_MCP_TUNNEL_KEY=
FLEET_ANTIGRAVITY_QUOTA_MODELS=
FLEET_DOCKER_PRUNE_BUILD_CACHE=
"""


class DeployInstallConfigTests(unittest.TestCase):
    deploy = DeployTests.deploy

    def test_ui_managed_host_values_survive_a_later_deploy(self):
        ui_values = (NEW_HOST_CONFIG.replace("GITEA_URL=https://gitea.example.net",
                                             "GITEA_URL=https://ui-gitea.example.net")
                     .replace("FLEET_DOCKER_HOST_IP=172.31.0.1", "FLEET_DOCKER_HOST_IP=172.29.0.1"))
        result, log = self.deploy(install_config=NEW_HOST_CONFIG, ui_install=ui_values,
                                  before="a", after="b", ok=False)
        self.assertIn("using UI-managed host install values", result.stdout)
        catalog = next(line for line in log if "restart fleet-catalog.service" in line)
        self.assertIn("172.29.0.1:8792", catalog)
        self.assertNotIn("172.31.0.1", catalog)
        self.assertIn("broker changed; restart pending", result.stderr)
        self.assertFalse(any("-m vapula.operator_install finalize" in line for line in log))

    def test_unchanged_ui_managed_values_leave_broker_running(self):
        result, log = self.deploy(install_config=NEW_HOST_CONFIG, ui_install=NEW_HOST_CONFIG,
                                  before="same", after="same")
        self.assertIn("broker unchanged; not restarted", result.stdout)
        self.assertFalse(any("restart fleet-broker.service" in line and "docker ps" in line for line in log))
        fingerprint = (SRC / "deploy.sh").read_text()
        self.assertIn("      sha256sum \\$env_file 2>&1 | cut -d' ' -f1", fingerprint)

    def test_a_new_host_gets_its_own_values_everywhere(self):
        # The fake Eyesol8 repository stands in for the configured one.
        config = "\n".join(line for line in NEW_HOST_CONFIG.splitlines() if "EYESOL8" not in line)
        result, log = self.deploy(install_config=config)
        shipped = next(line for line in log if "install.env.tmp" in line)
        self.assertIn("cat > $HOME/.config/agent-fleet/install.env.tmp", shipped)
        check = next(line for line in log if "check-host" in line)
        self.assertIn("install.env.tmp", check)  # checked before it replaces the live file
        self.assertTrue(any("-m vapula.operator_install promote" in line for line in log), log)
        catalog = next(line for line in log if "restart fleet-catalog.service" in line)
        self.assertIn("http://172.31.0.1:8792/health", catalog)
        self.assertIn("FLEET_CATALOG_URL=http://172.31.0.1:8792", catalog)
        self.assertNotIn("172.17.0.1", catalog)
        probe = next(line for line in log if "--network fleet-workers" in line)
        self.assertIn("http://172.31.0.1:8801/", probe)
        self.assertIn("probe 172.31.0.1 ", probe)
        search = next(line for line in log if "docker compose -p fleet-search" in line)
        self.assertIn("no FLEET_SEARXNG_URL", search)
        skills = next(line for line in log if "agent-fleet/skills" in line)
        self.assertIn("no FLEET_SKILLS_REPO", skills)
        self.assertFalse(any("gitea.example" in line or "192.168.1." in line for line in log), log)

    def test_the_host_check_runs_before_any_service_restarts(self):
        _, log = self.deploy()
        check = next(i for i, line in enumerate(log) if "fleet.install_config check-host" in line)
        shipped = next(i for i, line in enumerate(log) if "install.env.tmp" in line)
        live = next(i for i, line in enumerate(log) if "-m vapula.operator_install promote" in line)
        self.assertLess(shipped, check)
        self.assertLess(check, live)
        self.assertLess(check, next(i for i, line in enumerate(log) if "docker build" in line))
        self.assertLess(check, next(i for i, line in enumerate(log) if "fleet-broker.service" in line
                                    and "install -m 0644" in line))

    def test_a_named_configuration_must_set_every_key(self):
        result, log = self.deploy(ok=False, install_config="GITEA_URL=https://gitea.example.net\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FLEET_HOST is not set", result.stderr)
        self.assertEqual(log, [])

    def test_a_changed_configuration_restarts_the_broker_and_beads_server(self):
        deploy = (SRC / "deploy.sh").read_text()
        self.assertIn("broker_unit='$HOME/.config/systemd/user/fleet-broker.service'", deploy)
        self.assertIn("install.env.applied", deploy)
        self.assertIn("if [ '${install_changed}' = yes ] && systemctl --user is-active --quiet beads-dolt.service",
                      deploy)

    def test_no_mcp_tunnel_host_stops_the_tunnel(self):
        _, log = self.deploy(install_config=NEW_HOST_CONFIG.replace(
            "FLEET_EYESOL8_REPO=https://gitea.example.net/acme/Eyesol8.git\n", ""))
        self.assertTrue(any("disable --now agent-fleet-mcp-tunnel.service" in line for line in log), log)

    def test_without_a_configuration_devbox_keeps_its_values(self):
        _, log = self.deploy()
        catalog = next(line for line in log if "restart fleet-catalog.service" in line)
        self.assertIn("http://172.17.0.1:8792/health", catalog)
        search = next(line for line in log if "docker compose -p fleet-search" in line)
        self.assertIn("FLEET_SEARXNG_URL=http://192.168.1.112:7070", search)

    def test_every_host_unit_loads_the_install_configuration(self):
        for unit in ("agent-fleet-scan.service", "agent-fleet-watchdog.service", "fleet-broker.service",
                     "fleet-catalog.service", "vapula.service", "beads-dolt.service", "beads-backup.service",
                     "agent-fleet-mcp-tunnel.service"):
            with self.subTest(unit):
                text = (UNITS / unit).read_text()
                self.assertIn("EnvironmentFile=-%h/.config/agent-fleet/install.env", text)
                # Loaded after the unit's own defaults, which it must override.
                environment = [i for i, line in enumerate(text.splitlines()) if line.startswith("Environment=")]
                loaded = text.splitlines().index("EnvironmentFile=-%h/.config/agent-fleet/install.env")
                self.assertTrue(all(i < loaded for i in environment), unit)
        self.assertIn("--host ${BEADS_SERVER_HOST}", (UNITS / "beads-dolt.service").read_text())
        self.assertIn(" ${FLEET_MCP_TUNNEL_HOST}", (UNITS / "agent-fleet-mcp-tunnel.service").read_text())


class DeployGuardTests(unittest.TestCase):
    """deploy.sh must not replace a ctrlhost controller it cannot prove it contains."""

    deploy = DeployTests.deploy

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "checkout"
        (self.repo / "controller").mkdir(parents=True)
        self.git("init", "-q", "-b", "master")
        (self.repo / "controller" / "deploy.sh").write_text((SRC / "deploy.sh").read_text())
        (self.repo / "controller" / "fleet").mkdir()
        for module in ("__init__.py", "install_config.py"):
            (self.repo / "controller" / "fleet" / module).write_text((SRC / "fleet" / module).read_text())
        self.commit("deployed")
        self.deployed = self.rev("HEAD")
        self.git("switch", "-q", "-c", "side")
        self.commit("only on a side branch")
        self.side = self.rev("HEAD")
        self.git("switch", "-q", "master")
        self.commit("newer master")
        self.script = self.repo / "controller" / "deploy.sh"

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t",
                               *args], check=True, capture_output=True, text=True).stdout.strip()

    def rev(self, ref):
        return self.git("rev-parse", ref)

    def commit(self, message):
        (self.repo / "controller" / "marker.txt").write_text(message)
        self.git("add", ".")
        self.git("commit", "-qm", message)

    def guarded(self, stamp, args=()):
        return self.deploy(script=self.script, ok=False, args=args,
                           stamp="" if stamp is None else json.dumps(stamp),
                           install_config=NEW_HOST_CONFIG if "--first-install" in args else None)

    def assert_refused(self, result, log, text):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(text, result.stderr)
        self.assertFalse(any("mktemp -d /tmp/fleet-deploy" in line for line in log), log)

    def test_no_stamp_on_devbox_refuses(self):
        result, log = self.guarded(None)
        self.assert_refused(result, log, "no deploy stamp")
        self.assertIn("--force", result.stderr)

    def test_a_deployed_commit_missing_from_head_refuses_and_names_it(self):
        result, log = self.guarded({"commit": self.side, "branch": "side", "dirty": False})
        self.assert_refused(result, log, "not contained in")
        self.assertIn(self.side[:12], result.stderr)
        self.assertIn("side", result.stderr)

    def test_a_dirty_deploy_on_devbox_refuses(self):
        result, log = self.guarded({"commit": self.deployed, "branch": "master", "dirty": True})
        self.assert_refused(result, log, "uncommitted changes")

    def test_an_unknown_deployed_commit_refuses(self):
        result, log = self.guarded({"commit": "f" * 40, "branch": "elsewhere", "dirty": False})
        self.assert_refused(result, log, "not contained in")

    def test_a_dirty_local_checkout_refuses(self):
        (self.repo / "controller" / "marker.txt").write_text("edited")
        result, log = self.guarded({"commit": self.deployed, "branch": "master", "dirty": False})
        self.assert_refused(result, log, "uncommitted changes in")

    def test_an_ancestor_deploy_passes_the_guard(self):
        result, log = self.guarded({"commit": self.deployed, "branch": "master", "dirty": False})
        self.assertNotIn("refusing", result.stderr)
        self.assertTrue(any("is-active --quiet fleet-broker" in line for line in log), log)

    def partial(self, invocation, *, staged=None, pending=("fleet-broker.service",), stamped="a" * 32):
        stamp = {"commit": self.deployed, "branch": "master", "dirty": False, "status": "partial",
                 "staged": {"commit": staged or self.rev("HEAD")}, "pending_restarts": list(pending),
                 "broker_invocation": stamped, "broker_pending_fingerprint": "b"}
        return self.deploy(script=self.script, ok=False, stamp=json.dumps(stamp), args=(),
                           broker_invocation=invocation)

    def test_a_partial_deploy_whose_broker_restarted_passes_the_guard(self):
        # The operator quiesced and restarted the broker by hand (vap-0i9g): a plain
        # rerun reaches the broker step, which certifies the restart, with no --force.
        result, log = self.partial("b" * 32)
        self.assertNotIn("refusing", result.stderr)
        self.assertNotIn("WARNING: --force", result.stderr)
        self.assertTrue(any("is-active --quiet fleet-broker" in line for line in log), log)

    def test_a_partial_deploy_is_refused_until_the_broker_restarts(self):
        for case in (dict(invocation="a" * 32),                       # same broker process
                     dict(invocation=""),                             # InvocationID unreadable
                     dict(invocation="b" * 32, stamped=None),         # no invocation was stamped
                     dict(invocation="b" * 32, pending=("fleet-broker.service",
                                                                           "vapula.service"))):
            with self.subTest(**{k: v for k, v in case.items() if k != "invocation"}, invocation=case["invocation"][:4]):
                result, log = self.partial(**case)
                self.assert_refused(result, log, "partial deploy pending restart")

    def test_a_partial_deploy_staged_from_another_branch_is_refused_after_a_restart(self):
        result, log = self.partial("b" * 32, staged=self.side)
        self.assert_refused(result, log, "partial deploy pending restart")

    def partial_vapula(self, vapula_inv, *, staged=None, pending=("vapula.service",),
                       stamped_vapula="1" * 32, broker_inv="a" * 32, stamped_broker="a" * 32):
        stamp = {"commit": self.deployed, "branch": "master", "dirty": False, "status": "partial",
                 "staged": {"commit": staged or self.rev("HEAD")}, "pending_restarts": list(pending),
                 "vapula_invocation": stamped_vapula}
        if "fleet-broker.service" in pending:
            stamp["broker_invocation"] = stamped_broker
        return self.deploy(script=self.script, ok=False, stamp=json.dumps(stamp), args=(),
                           broker_invocation=broker_inv, vapula_invocation=vapula_inv)

    def test_a_partial_deploy_whose_vapula_restarted_passes_the_guard(self):
        # vap-rq4m: ctrlhost rebooted or vapula.service restarted; next deploy continues without --force.
        result, log = self.partial_vapula("2" * 32)
        self.assertNotIn("refusing", result.stderr)
        self.assertNotIn("WARNING: --force", result.stderr)
        self.assertTrue(any("is-active --quiet fleet-broker" in line for line in log), log)

    def test_a_partial_deploy_is_refused_until_vapula_restarts(self):
        for case in (dict(vapula_inv="1" * 32),                              # same vapula process
                     dict(vapula_inv=""),                                    # InvocationID unreadable
                     dict(vapula_inv="2" * 32, stamped_vapula=None),         # no invocation stamped
                     dict(vapula_inv="2" * 32, staged=self.side),            # staged commit not ancestor
                     dict(vapula_inv="2" * 32,
                          pending=("fleet-broker.service", "vapula.service"),
                          broker_inv="a" * 32)):                             # broker still un-restarted
            with self.subTest(**{k: v for k, v in case.items() if k != "vapula_inv"},
                              vapula_inv=case["vapula_inv"][:4]):
                result, log = self.partial_vapula(**case)
                self.assert_refused(result, log, "partial deploy pending restart")

    def test_a_partial_deploy_waiting_on_both_services_passes_once_both_restart(self):
        result, log = self.partial_vapula("2" * 32, pending=("fleet-broker.service", "vapula.service"),
                                          broker_inv="b" * 32)
        self.assertNotIn("refusing", result.stderr)
        self.assertNotIn("WARNING: --force", result.stderr)
        self.assertTrue(any("is-active --quiet fleet-broker" in line for line in log), log)

    def test_deferred_vapula_restart_stamps_vapula_invocation(self):
        result, log = self.deploy(direct="fleet-direct-abc123", ok=False, vapula_invocation="9" * 32)
        self.assertEqual(result.returncode, 3)
        stamps = [json.loads(line.split("printf '%s\\n' '", 1)[1].split("' > ", 1)[0])
                  for line in log if "DEPLOYED.json.tmp" in line and "printf" in line]
        self.assertEqual(stamps[-1]["status"], "partial")
        self.assertIn("vapula.service", stamps[-1]["pending_restarts"])
        self.assertEqual(stamps[-1]["vapula_invocation"], "9" * 32)

    def finish(self, invocation="b" * 32, **kwargs):
        stamp = {"commit": self.deployed, "branch": "master", "dirty": False, "status": "partial",
                 "staged": {"commit": self.rev("HEAD")}, "pending_restarts": ["fleet-broker.service"],
                 "broker_invocation": "a" * 32, "broker_pending_fingerprint": "b"}
        stamp.update(kwargs.pop("stamp", {}))
        return self.deploy(script=self.script, ok=False, stamp=json.dumps(stamp),
                           args=("--finish-broker-restart",), broker_invocation=invocation, **kwargs)

    def test_finish_broker_restart_restarts_then_deploys_without_force(self):
        result, log = self.finish()
        self.assertNotIn("refusing", result.stderr)
        restart = self.index_of(log, "bash /tmp/fleet-broker-restart.sh")
        self.assertLess(self.index_of(log, "broker-restart.sh " ), restart)
        # The usual deploy follows, past the guard, from the restarted broker.
        self.assertTrue(any("is-active --quiet fleet-broker" in line for line in log[restart:]), log)

    def test_a_refused_quiesce_stops_the_deploy_before_anything_changes(self):
        result, log = self.finish(broker_restart_rc=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("the broker was not restarted; nothing else changed", result.stderr)
        self.assertFalse(any("mktemp -d /tmp/fleet-deploy" in line for line in log), log)

    def test_finish_broker_restart_needs_a_partial_deploy_waiting_only_on_the_broker(self):
        for name, stamp in (("active", {"status": "active", "pending_restarts": []}),
                            ("vapula too", {"pending_restarts": ["fleet-broker.service", "vapula.service"]}),
                            ("no invocation", {"broker_invocation": None}),
                            ("other branch", {"staged": {"commit": self.side}})):
            with self.subTest(name):
                result, log = self.finish(stamp=stamp)
                self.assert_refused(result, log, "refusing --finish-broker-restart")
                self.assertFalse(any("fleet-broker-restart.sh" in line for line in log), log)

    def test_finish_broker_restart_takes_no_other_flag(self):
        for args in (("--finish-broker-restart", "--force"), ("--first-install", "--finish-broker-restart")):
            with self.subTest(args=args):
                result, log = self.deploy(script=self.script, ok=False, args=args, stamp="")
                self.assertEqual(result.returncode, 2)
                self.assertIn("--finish-broker-restart", result.stderr)

    @staticmethod
    def index_of(log, needle):
        return next(i for i, line in enumerate(log) if needle in line)

    def test_force_skips_the_guard_with_a_warning(self):
        result, log = self.guarded({"commit": self.side, "branch": "side", "dirty": False}, args=("--force",))
        self.assertNotIn("refusing", result.stderr)
        self.assertIn("WARNING", result.stderr)
        self.assertTrue(any("is-active --quiet fleet-broker" in line for line in log), log)

    def test_unknown_arguments_are_refused(self):
        result, log = self.guarded(None, args=("--frce",))
        self.assert_refused(result, log, "usage")

    def test_no_stamp_refusal_names_first_install(self):
        result, _ = self.guarded(None)
        self.assertIn("--first-install", result.stderr)

    def test_first_install_deploys_an_untouched_host_without_force(self):
        result, log = self.deploy(args=("--first-install",), stamp="",
                                  install_config=NEW_HOST_CONFIG)
        self.assertNotIn("refusing", result.stderr)
        self.assertNotIn("WARNING", result.stderr)
        self.assertTrue(any("is-active --quiet fleet-broker" in line for line in log), log)

    def test_first_install_owns_files_as_the_deploying_account(self):
        _, log = self.deploy(args=("--first-install",), stamp="",
                                  install_config=NEW_HOST_CONFIG)
        self.assertFalse(any("acme:acme" in line for line in log), log)
        # The account extracts the controller itself, so nothing needs a chown.
        self.assertFalse(any("chown" in line for line in log), log)
        made = self.index_of(log, "mkdir -p $HOME/agent-fleet/controller $HOME/.config/systemd/user")
        self.assertLess(made, self.index_of(log, "mkdir -p $HOME/agent-fleet/controller/fleet"))

    def test_first_install_seeds_beads_with_the_shipped_script(self):
        _, log = self.deploy(args=("--first-install",), stamp="",
                                  install_config=NEW_HOST_CONFIG)
        self.assertTrue(any("bash '/tmp/fleet-deploy.ABCDEFGHIJ/fleet-beads-seed.sh'" in line
                            for line in log), log)
        self.assertFalse(any(".openhands/beads" in line for line in log), log)

    def test_first_install_refuses_a_stamped_host(self):
        result, log = self.guarded({"commit": self.deployed, "branch": "master", "dirty": False},
                                   args=("--first-install",))
        self.assert_refused(result, log, "not a first install")

    def test_first_install_refuses_an_unstamped_controller(self):
        result, log = self.deploy(script=self.script, ok=False, args=("--first-install",), stamp="",
                                  installed="yes", install_config=NEW_HOST_CONFIG)
        self.assert_refused(result, log, "already has a controller directory")
        self.assertIn("--force", result.stderr)

    def test_first_install_refuses_a_dirty_checkout(self):
        (self.repo / "controller" / "marker.txt").write_text("edited")
        result, log = self.guarded(None, args=("--first-install",))
        self.assert_refused(result, log, "uncommitted changes in")

    def test_first_install_needs_an_install_configuration(self):
        result, log = self.deploy(script=self.script, ok=False, args=("--first-install",), stamp="",
                                  operator_config=None)
        self.assert_refused(result, log, "install.env.example")
        self.assertFalse(any("DEPLOYED.json" in line for line in log), log)

    def test_an_invalid_install_configuration_is_refused_before_the_host_is_touched(self):
        result, log = self.deploy(script=self.script, ok=False, stamp="",
                                  install_config="GITEA_URL=gitea.example\nFLEET_DOCKER_HOST_IP=8.8.8.8\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GITEA_URL=gitea.example: must be an http(s) URL", result.stderr)
        self.assertIn("FLEET_DOCKER_HOST_IP=8.8.8.8", result.stderr)
        self.assertEqual(log, [])

    def test_first_install_and_force_together_are_refused(self):
        result, log = self.guarded(None, args=("--first-install", "--force"))
        self.assert_refused(result, log, "usage")

    @staticmethod
    def index_of(log, needle):
        return next(i for i, line in enumerate(log) if needle in line)


class DeployStampTests(unittest.TestCase):
    deploy = DeployTests.deploy
    index = staticmethod(DeployTests.index)
    def test_a_successful_deploy_writes_ahead_then_stamps_active_after_verification(self):
        _, log = self.deploy()
        head = subprocess.run(["git", "-C", str(snapshot_source()), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()
        stamp = self.index(log, "DEPLOYED.json.tmp")
        self.assertIn(head, log[stamp])
        self.assertLess(stamp, self.index(log, "&& tar -C $HOME/agent-fleet/controller -xf"))
        self.assertLess(stamp, self.index(log, "py_compile"))
        final_index = max(i for i, line in enumerate(log) if "DEPLOYED.json.tmp" in line)
        self.assertGreater(final_index, max(i for i, line in enumerate(log) if line.startswith("sha256sum ")))
        self.assertIn('"status": "active"', log[final_index])

    def test_a_partial_deploy_records_active_and_staged_provenance(self):
        result, log = self.deploy(before="a", after="b", workers="abc123", ok=False,
                                  stamp=json.dumps({"commit": "old123456789", "branch": "master"}))
        self.assertIn("deploy PARTIAL: restart pending for fleet-broker.service", result.stderr)
        final_stamp = [line for line in log if "DEPLOYED.json.tmp" in line][-1]
        self.assertIn('"status": "partial"', final_stamp)
        self.assertIn('"commit": "old123456789"', final_stamp)
        self.assertIn('"fleet-broker.service"', final_stamp)

    def test_a_partial_deploy_refuses_subsequent_deploy_without_force(self):
        partial_stamp = json.dumps({
            "commit": "old123456789",
            "branch": "master",
            "status": "partial",
            "staged": {"commit": "staged123456"},
            "pending_restarts": ["fleet-broker.service"]
        })
        result, _ = self.deploy(stamp=partial_stamp, ok=False, args=())
        self.assertIn("has a partial deploy pending restart for fleet-broker.service", result.stderr)
        self.assertIn("running old12345678", result.stderr)
        self.assertIn("staged staged1234", result.stderr)


BROKER_RESTART_SYSTEMCTL = textwrap.dedent("""\
    #!/bin/sh
    echo "systemctl $*" >> "$FAKE_STATE/log"
    case "$*" in
      "--user is-active --quiet agent-fleet-scan.timer") [ "$FAKE_TIMER_ACTIVE" = yes ] ;;
      "--user is-active --quiet vapula.service") [ "$FAKE_VAPULA_ACTIVE" = yes ] ;;
      "--user is-active agent-fleet-scan.service")
        n=$(cat "$FAKE_STATE/scan" 2>/dev/null || echo "$FAKE_SCAN_POLLS")
        if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$FAKE_STATE/scan"; echo activating; else echo inactive; fi ;;
      *restart*) exit "${FAKE_RESTART_RC:-0}" ;;
    esac
""")
BROKER_RESTART_DOCKER = textwrap.dedent("""\
    #!/bin/sh
    echo "docker $*" >> "$FAKE_STATE/log"
    [ -n "$FAKE_DOCKER_FAIL" ] && exit 1
    n=$(cat "$FAKE_STATE/ps" 2>/dev/null || echo 0); echo $((n + 1)) > "$FAKE_STATE/ps"
    [ "$n" = 0 ] && printf '%s' "$FAKE_PS_FIRST" || printf '%s' "$FAKE_PS_LATER"
""")


class BrokerRestartScriptTests(unittest.TestCase):
    """scripts/broker-restart.sh: restart the broker only with the fleet quiesced (vap-c37e)."""

    def run_script(self, *, timer="yes", vapula="yes", scan_polls=0, ps_first="fleet-search-mcp-1\nportainer_agent\n",
                   ps_later=None, docker_fails=False, restart_rc=0, wait=60):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            for name, body in (("systemctl", BROKER_RESTART_SYSTEMCTL), ("docker", BROKER_RESTART_DOCKER),
                               ("sleep", "#!/bin/sh\n")):
                (bin_dir / name).write_text(body)
                (bin_dir / name).chmod(0o755)
            env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_STATE": tmp, "FAKE_TIMER_ACTIVE": timer,
                   "FAKE_VAPULA_ACTIVE": vapula, "FAKE_SCAN_POLLS": str(scan_polls),
                   "FAKE_PS_FIRST": ps_first, "FAKE_PS_LATER": ps_first if ps_later is None else ps_later,
                   "FAKE_DOCKER_FAIL": "1" if docker_fails else "", "FAKE_RESTART_RC": str(restart_rc),
                   "BROKER_RESTART_SCAN_WAIT": str(wait), "BROKER_RESTART_POLL": "10"}
            result = subprocess.run(["bash", str(SCRIPTS / "broker-restart.sh")], env=env,
                                    capture_output=True, text=True, timeout=30)
            log = (Path(tmp) / "log").read_text().splitlines()
        return result, log

    RESTART = "systemctl --user restart fleet-broker.service"

    def test_quiesces_restarts_and_starts_what_was_running(self):
        result, log = self.run_script(scan_polls=2)
        self.assertEqual(result.returncode, 0, result.stderr)
        order = [log.index(line) for line in (
            "systemctl --user stop agent-fleet-scan.timer", "systemctl --user stop vapula.service",
            self.RESTART, "systemctl --user start vapula.service", "systemctl --user start agent-fleet-scan.timer")]
        self.assertEqual(order, sorted(order))
        # The running scan was waited for before Vapula stopped.
        polls = [i for i, line in enumerate(log) if line == "systemctl --user is-active agent-fleet-scan.service"]
        self.assertEqual(len(polls), 3)
        self.assertLess(polls[-1], log.index("systemctl --user stop vapula.service"))
        # Helper containers never block, and the watchdog is left alone.
        self.assertFalse(any("watchdog" in line for line in log))

    def test_leaves_stopped_units_stopped(self):
        result, log = self.run_script(timer="no", vapula="no")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(self.RESTART, log)
        self.assertFalse(any(line.startswith("systemctl --user start") for line in log), log)
        self.assertNotIn("systemctl --user stop vapula.service", log)

    def test_running_agents_block_the_restart(self):
        for name, first, later in (("before", "fleet-worker-0123456789abcdef\n", ""),
                                   ("after the quiesce", "", "fleet-direct-0123456789abcdef\n"),
                                   ("eval", "fleet-eval-0123456789abcdef\n", "")):
            with self.subTest(name):
                result, log = self.run_script(ps_first=first, ps_later=later)
                self.assertEqual(result.returncode, 1)
                self.assertIn("agents are still running", result.stderr)
                self.assertNotIn(self.RESTART, log)
                if name != "after the quiesce":
                    self.assertNotIn("systemctl --user stop agent-fleet-scan.timer", log)
                else:
                    self.assertIn("systemctl --user start vapula.service", log)
                    self.assertIn("systemctl --user start agent-fleet-scan.timer", log)

    def test_docker_that_cannot_be_asked_counts_as_agents_running(self):
        result, log = self.run_script(docker_fails=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not ask Docker", result.stderr)
        self.assertNotIn(self.RESTART, log)

    def test_a_scan_that_outlasts_the_wait_restarts_nothing(self):
        result, log = self.run_script(scan_polls=100, wait=30)
        self.assertEqual(result.returncode, 1)
        self.assertIn("a scan is still running after", result.stderr)
        self.assertNotIn(self.RESTART, log)
        self.assertNotIn("systemctl --user stop vapula.service", log)
        self.assertIn("systemctl --user start agent-fleet-scan.timer", log)

    def test_a_failed_restart_is_reported_and_the_fleet_restored(self):
        result, log = self.run_script(restart_rc=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("fleet-broker.service did not restart", result.stderr)
        self.assertIn("systemctl --user start vapula.service", log)
        self.assertIn("systemctl --user start agent-fleet-scan.timer", log)


SYSBOX_FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, sys
    state = json.load(open(os.environ["FAKE_DOCKER_STATE"]))
    fmt = sys.argv[sys.argv.index("--format") + 1]
    if "Runtimes" in fmt:
        print(json.dumps({name: {"path": name} for name in state["runtimes"]}))
    else:
        print(state["default"])
""")
# Mirrors the sysbox-ce 0.7.1 package: its config script refuses while
# containers exist unless daemon.json already sets bip and
# default-address-pools; otherwise its postinst only adds the runtime.
SYSBOX_FAKE_APT = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write("apt-get " + " ".join(sys.argv[1:]) + "\\n")
    if os.environ.get("FAKE_APT_FAIL"):
        sys.exit(100)
    assert os.path.isfile(sys.argv[-1]), sys.argv[-1]
    config = json.load(open(os.environ["FAKE_DAEMON_JSON"]))
    if not config.get("bip") or not config.get("default-address-pools"):
        print("cannot proceed due to existing Docker containers")
        sys.exit(1)
    path = os.environ["FAKE_DOCKER_STATE"]
    state = json.load(open(path))
    if not os.environ.get("FAKE_NOT_REGISTERED"):
        state["runtimes"].append("sysbox-runc")
    state["default"] = os.environ.get("FAKE_NEW_DEFAULT", state["default"])
    json.dump(state, open(path, "w"))
""")
SYSBOX_FAKE_CURL = textwrap.dedent("""\
    #!/usr/bin/env python3
    import os, sys
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write("curl " + " ".join(sys.argv[1:]) + "\\n")
    if os.environ.get("FAKE_CURL_FAIL"):
        sys.exit(22)
    open(sys.argv[sys.argv.index("-o") + 1], "w").write("sysbox package\\n")
""")
SYSBOX_PAYLOAD_SHA = "62d5ade7d30c3d5c7219533f16d793268017a8c53d497f6043579e98b10e206d"  # of "sysbox package\n"
DOCKER_DEFAULT_POOLS = [{"base": "172.17.0.0/16", "size": 16}, {"base": "172.18.0.0/16", "size": 16},
                        {"base": "172.19.0.0/16", "size": 16}, {"base": "172.20.0.0/14", "size": 16},
                        {"base": "172.24.0.0/14", "size": 16}, {"base": "172.28.0.0/14", "size": 16},
                        {"base": "192.168.0.0/16", "size": 20}]


class SysboxInstallTests(unittest.TestCase):
    """scripts/sysbox-install.sh against fake docker, apt-get, curl, ip and df."""

    DNS = {"dns": ["192.168.1.78", "1.1.1.1"]}

    def install(self, *, daemon=DNS, runtimes=("io.containerd.runc.v2", "runc"), free_gb=18,
                sha=None, **fake):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bin_dir, stage, docker_root = tmp / "bin", tmp / "stage", tmp / "docker"
            for d in (bin_dir, stage, docker_root):
                d.mkdir()
            free_kb = free_gb * 1024 * 1024
            fakes = {"docker": SYSBOX_FAKE_DOCKER, "apt-get": SYSBOX_FAKE_APT, "curl": SYSBOX_FAKE_CURL,
                     "ip": "#!/bin/sh\necho '4: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global'\n",
                     "df": f"#!/bin/sh\necho '  Avail'\necho ' {free_kb}'\n",
                     "sleep": "#!/bin/sh\n"}
            for name, body in fakes.items():
                (bin_dir / name).write_text(body)
                (bin_dir / name).chmod(0o755)
            daemon_json = tmp / "etc-docker" / "daemon.json"
            if daemon is not None:
                daemon_json.parent.mkdir()
                daemon_json.write_text(json.dumps(daemon, indent=2) + "\n")
            docker_state = tmp / "docker-state.json"
            docker_state.write_text(json.dumps({"runtimes": list(runtimes), "default": "runc"}))
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                   "FAKE_LOG": str(tmp / "log"), "FAKE_DOCKER_STATE": str(docker_state),
                   "FAKE_DAEMON_JSON": str(daemon_json),
                   "SYSBOX_DAEMON_JSON": str(daemon_json), "SYSBOX_DOCKER_ROOT": str(docker_root),
                   "SYSBOX_SHA256": sha or SYSBOX_PAYLOAD_SHA,
                   **{f"FAKE_{key.upper()}": value for key, value in fake.items()}}
            result = subprocess.run(["bash", str(SCRIPTS / "sysbox-install.sh"), str(stage)], env=env,
                                    text=True, capture_output=True, timeout=60)
            log_path = tmp / "log"
            self.log = log_path.read_text().splitlines() if log_path.exists() else []
            self.daemon = json.loads(daemon_json.read_text()) if daemon_json.exists() else None
            backup = daemon_json.with_name("daemon.json.pre-sysbox")
            self.backup = json.loads(backup.read_text()) if backup.exists() else None
            self.runtimes = json.loads(docker_state.read_text())["runtimes"]
        return result

    def test_pins_the_released_sysbox_ce_package(self):
        script = (SCRIPTS / "sysbox-install.sh").read_text()
        self.assertIn("VERSION=0.7.1\n", script)
        self.assertIn("releases/download/v${VERSION}/sysbox-ce_${VERSION}.linux_amd64.deb", script)
        self.assertIn("9d6d5484f980d0a17f86c492c1262015c2afb66280bdb97215b79fde6a0261c5", script)

    def test_a_registered_runtime_is_left_alone(self):
        result = self.install(runtimes=("runc", "sysbox-runc"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "sysbox: present\n")
        self.assertEqual(self.log, [])
        self.assertEqual(self.daemon, self.DNS)
        self.assertIsNone(self.backup)

    def test_low_disk_skips_before_downloading_or_touching_docker(self):
        result = self.install(free_gb=4)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"^sysbox: skipped: only 4 GB free under \S+, 5 GB needed\n$")
        self.assertEqual(self.log, [])
        self.assertEqual(self.daemon, self.DNS)

    def test_a_failed_download_skips_without_touching_docker(self):
        result = self.install(curl_fail="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("sysbox: skipped: could not download https://github.com/"))
        self.assertFalse([line for line in self.log if line.startswith("apt-get")])
        self.assertEqual(self.daemon, self.DNS)
        self.assertIsNone(self.backup)

    def test_a_package_with_another_hash_is_never_installed(self):
        result = self.install(sha="0" * 64)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match the pinned sha256", result.stderr)
        self.assertFalse([line for line in self.log if line.startswith("apt-get")])
        self.assertEqual(self.daemon, self.DNS)

    def test_install_keeps_dockers_current_network_so_docker_is_not_restarted(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "sysbox: installed 0.7.1\n")
        self.assertEqual(self.daemon, {**self.DNS, "bip": "172.17.0.1/16",
                                       "default-address-pools": DOCKER_DEFAULT_POOLS})
        self.assertEqual(self.backup, self.DNS)
        apt = [line for line in self.log if line.startswith("apt-get")]
        self.assertEqual(len(apt), 1)
        self.assertTrue(apt[0].endswith("/sysbox-ce_0.7.1.linux_amd64.deb"), apt[0])
        self.assertIn("sysbox-runc", self.runtimes)

    def test_a_bip_or_pools_already_set_are_kept(self):
        mine = {"bip": "10.9.0.1/24", "default-address-pools": [{"base": "10.10.0.0/16", "size": 24}]}
        result = self.install(daemon=mine)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.daemon, mine)

    def test_a_missing_daemon_json_is_created(self):
        result = self.install(daemon=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.daemon, {"bip": "172.17.0.1/16", "default-address-pools": DOCKER_DEFAULT_POOLS})

    def test_a_failed_or_unverified_install_fails(self):
        cases = ({"apt_fail": "1"}, {"not_registered": "1"}, {"new_default": "sysbox-runc"})
        for fake, message in zip(cases, ("apt-get could not install", "does not list sysbox-runc",
                                         "default runtime is no longer runc")):
            with self.subTest(**fake):
                result = self.install(**fake)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertNotIn("sysbox: installed", result.stdout)
