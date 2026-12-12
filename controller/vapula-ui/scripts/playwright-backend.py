"""Test-only: build vapulad, write a scratch install for it, seed it, then exec it.

The Playwright webServer runs the real Go server (go/cmd/vapulad) serving ./dist. Everything
it reads or writes lives under one scratch root (VAPULA_UI_TEST_ROOT, default
/tmp/claude-<uid>/fm-<port>-<checkout hash>; see scratch_root.py), with HOME pointed there too,
so it never sees the developer's install. Stand-in `docker` and `bd` come first on PATH, so a
run never touches the host's containers or beads, and no forge is configured. It listens on
VAPULA_UI_TEST_PORT (default 8899); its broker and runner take free ports of their own.

Standard library only: the Python controller this used to import is gone (vap-hkuw).
"""
import hashlib, json, os, shutil, socket, subprocess, sys
from pathlib import Path

here = Path(__file__).resolve().parent.parent          # controller/vapula-ui
repo = here.parent.parent
sys.path.insert(0, str(here / "scripts"))
from scratch_root import resolve  # noqa: E402

root, port = resolve(os.environ, here)
shutil.rmtree(root, ignore_errors=True)                 # every run starts from the seed alone
home, state, bin_dir = root / "home", root / "state", root / "bin"
for d in (home / ".config" / "vapula", state / "avatars", bin_dir):
    d.mkdir(parents=True, exist_ok=True)


def scrypt_hash(password):
    """The "<salt hex>:<digest hex>" form vapulad's login checks (n=16384, r=8, p=1, 32 bytes)."""
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    return salt.hex() + ":" + digest.hex()


(home / ".config" / "vapula" / "config.json").write_text(json.dumps({"password_scrypt": scrypt_hash("pw")}))

# The four agents the specs name, each with its portrait stored the way an upload stores it.
FIXTURE = json.loads((here / "tests" / "fixtures" / "playwright-backend.json").read_text())
AGENTS = [(a["id"], a["name"], a["handle"], a["engine"], a["modes"]) for a in FIXTURE["agents"]]
agents = []
for agent_id, name, handle, engine, modes in AGENTS:
    picture = (here / "public" / "avatars" / f"{handle}.webp").read_bytes()
    avatar = f"{agent_id}-{hashlib.sha256(picture).hexdigest()[:12]}.webp"
    (state / "avatars" / avatar).write_bytes(picture)
    agents.append({"id": agent_id, "name": name, "handle": handle, "avatar": avatar, "engine": engine,
                   "modes": modes, "archived": False})
(state / "settings.json").write_text(json.dumps({
    "version": 1, "agents": agents,
    "fleet": {"usage_threshold": 80, "local_endpoint": "http://model-host.test:8080/v1"}, "team": {}}))

# Stand-ins: no container exists and bd knows no beads; every other command succeeds quietly.
(bin_dir / "docker").write_text("""#!/bin/sh
case "$1" in
  inspect) echo "Error: No such object: $2" >&2; exit 1 ;;
  ps|images) exit 0 ;;
esac
exit 0
""")
(bin_dir / "bd").write_text("""#!/bin/sh
for a in "$@"; do [ "$a" = "--json" ] && { echo "[]"; exit 0; }; done
exit 0
""")
for tool in ("docker", "bd"):
    (bin_dir / tool).chmod(0o755)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


vapulad = root / "vapulad"
subprocess.run(["go", "build", "-o", str(vapulad), "./cmd/vapulad"], cwd=repo / "go", check=True)
seed = subprocess.run(["go", "run", "./cmd/vapula-uiseed", str(state / "vapula.db")], cwd=repo / "go")
if seed.returncode != 0:
    sys.exit("playwright-backend: seeding the store failed")

env = {k: v for k, v in os.environ.items() if not k.startswith(("VAPULA_", "FLEET_", "GITHUB_"))}
env.update({
    "HOME": str(home),
    "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
    "VAPULA_STATE_DIR": str(state),
    "VAPULA_LISTEN_ADDR": f"127.0.0.1:{port}",
    "VAPULA_BROKER_LISTEN": f"127.0.0.1:{free_port()}",
    "VAPULA_RUNNER_LISTEN": f"127.0.0.1:{free_port()}",
    "VAPULA_BROKER_UPSTREAM": "http://127.0.0.1:1",
    # Nothing listens on port 1, so forge calls fail at once; job pages
    # still build repository links from it.
    "VAPULA_FORGE_URL": "http://127.0.0.1:1",
    # The install's local model server; .test never resolves, so nothing is reached.
    "VAPULA_MODEL_BASE_URL": "http://model-host.test:8080/v1",
    "VAPULA_MODEL_ID": FIXTURE["local_model"],
    "VAPULA_DEFAULT_MODELS": ",".join(f"{k}={v}" for k, v in FIXTURE["default_models"].items()),
    "VAPULA_UI_DIR": str(here / "dist"),
    "VAPULA_REQUIRE_AUTH": "1",
    "VAPULA_OWNER_FORGE_TOKEN_FILE": str(root / "no-owner-token"),
})
os.chdir(root)
# A stand-in for the credential broker's admin socket, which vapulad dials at
# $HOME/agent-fleet/broker/admin.sock. It answers the read-only 'models' and
# 'usage' ops the UI shows, until vapulad (our exec'd self) exits.
LIVE_WORKER = "fleet-worker-live"
broker_socket = home / "agent-fleet" / "broker" / "admin.sock"
broker_socket.parent.mkdir(parents=True, exist_ok=True)
listener = socket.socket(socket.AF_UNIX)
listener.bind(str(broker_socket))
listener.listen()
parent = os.getpid()
if os.fork() == 0:
    listener.settimeout(1)
    calls = 0
    while os.getppid() == parent:
        try:
            client, _ = listener.accept()
        except socket.timeout:
            continue
        with client:
            request = json.loads(client.makefile().readline() or "null") or {}
            op, provider = request.get("op"), request.get("provider")
            if op == "usage":
                calls += 1
                reply = {"ok": True, "grants": {LIVE_WORKER: {
                    "worker": LIVE_WORKER, "provider": "claude", "input_tokens": 12000 * calls,
                    "output_tokens": 3400, "requests": 9, "denied": 0, "budget": 500000, "active": 1}}}
            elif op == "models" and provider in FIXTURE["broker_models"]:
                reply = {"ok": True, "models": FIXTURE["broker_models"][provider]}
            else:
                reply = {"ok": False, "error": "unknown op"}
            client.sendall(json.dumps(reply).encode() + b"\n")
    os._exit(0)
listener.close()

os.execve(str(vapulad), [str(vapulad)], env)
