"""Test-only: write the scratch config for the Playwright run, then exec the backend."""
import json, os, sys
from pathlib import Path

root = Path("/tmp/claude-1000/fm-task12")
root.mkdir(parents=True, exist_ok=True)
here = Path(__file__).resolve().parent.parent          # messenger-ui
devhost = here.parent
sys.path.insert(0, str(devhost))
from messenger import config  # noqa: E402

(root / "messenger.json").write_text(json.dumps({
    "contacts": [{"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]}],
    "repos": ["yalt/agent-integration-lab"],
    "max_direct_workers": 1,
    "password_scrypt": config.hash_password("pw"),
}))
(root / "token").write_text("dummy-token\n")
(root / "messenger.db").unlink(missing_ok=True)
(root / "ws").mkdir(exist_ok=True)
os.environ.update({
    "FLEET_MESSENGER_CONFIG": str(root / "messenger.json"),
    "FLEET_MESSENGER_DB": str(root / "messenger.db"),
    "FLEET_GITEA_TOKEN_FILE": str(root / "token"),
    "FLEET_WORKSPACE_ROOT": str(root / "ws"),
    "FLEET_MESSENGER_UI": str(here / "dist"),
    "FLEET_MESSENGER_HOST": "127.0.0.1",
    "FLEET_MESSENGER_PORT": "8899",
    "FLEET_MESSENGER_SKIP_WRITE_CHECK": "1",   # test only: dummy token cannot reach Gitea
    "GITEA_URL": "http://127.0.0.1:1",
})
os.chdir(devhost)
os.execvp(sys.executable, [sys.executable, "-m", "messenger"])
