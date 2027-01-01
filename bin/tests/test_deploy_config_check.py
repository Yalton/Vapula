"""controller/deploy.sh switches to a release only after it has read the
host's config.json (vap-b9dfp). The script runs for real, against a fake
ssh and a deploy-go.sh that only records how it was called."""

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SSH = """#!/usr/bin/env bash
shift
echo "ssh $*" >> "$CALLS"
case "$*" in
  *"vapula config check"*) exit "$CHECK_EXIT" ;;
  *"tar -C"*) cat >/dev/null ;;
  *"curl "*) echo 200 ;;
esac
exit 0
"""


def deploy(tmp_path: Path, check_exit: int) -> tuple[int, list[str]]:
    repo = tmp_path / "repo"
    for path in ("controller/worker-image/Dockerfile", "bin/vapula", "go/go.mod", 
                 "go/cmd/vapula-broker/x", "go/internal/broker/x", "go/internal/config/x", "controller/vapula-ui/x"):
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("x\n")
    shutil.copy(ROOT / "controller/deploy.sh", repo / "controller/deploy.sh")
    for folder in ("controller/scripts", "controller/systemd", "runner"):
        shutil.copytree(ROOT / folder, repo / folder)
    calls = tmp_path / "calls"
    stubs = {
        repo / "scripts/deploy-go.sh": '#!/usr/bin/env bash\necho "deploy-go ${*:3}" >> "$CALLS"\n',
        tmp_path / "path/ssh": SSH,
        tmp_path / "path/scp": "#!/usr/bin/env bash\n",
    }
    for file, text in stubs.items():
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        file.chmod(0o755)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "x"]):
        subprocess.run(git + args, check=True)
    env = {
        "PATH": f"{tmp_path / 'path'}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "CALLS": str(calls),
        "CHECK_EXIT": str(check_exit),
        "FLEET_HOST": "user@host.example",
        "FLEET_SKIP_PROVIDER_CHECK": "yes",
        "FLEET_EYESOL8_REPO": str(repo),
        "FLEET_EYESOL8_REV": "HEAD",
    }
    run = subprocess.run(["bash", str(repo / "controller/deploy.sh")], env=env,
                         capture_output=True, text=True, timeout=120)
    return run.returncode, calls.read_text().splitlines()


def steps(calls: list[str]) -> list[str]:
    return [line if line.startswith("deploy-go") else "check"
            for line in calls if line.startswith("deploy-go") or "config check" in line]


def test_a_release_that_reads_the_config_goes_live(tmp_path: Path) -> None:
    code, calls = deploy(tmp_path, 0)
    assert code == 0
    assert steps(calls) == ["deploy-go --stage-only", "check", "deploy-go --switch-only"]


def test_a_release_that_refuses_the_config_is_not_switched_to(tmp_path: Path) -> None:
    code, calls = deploy(tmp_path, 1)
    assert code == 1
    assert steps(calls) == ["deploy-go --stage-only", "check"]
    assert not any("restart vapula.service" in line for line in calls)
