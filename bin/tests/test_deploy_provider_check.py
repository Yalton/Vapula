"""controller/deploy.sh provider-check mark tests (vap-l06bc points 1 and 3)."""

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SSH = r"""#!/usr/bin/env bash
shift
echo "ssh $*" >> "$CALLS"
case "$*" in
  *"cat \$HOME/.config/agent-fleet/provider-check.commit"*)
    [ -f "$MARK_FILE" ] && cat "$MARK_FILE"
    exit 0 ;;
  *"cat \$HOME/.config/agent-fleet/worker-image.sha256"*)
    [ -f "$IMAGE_FILE" ] && cat "$IMAGE_FILE"
    exit 0 ;;
  *"bash -s --"*"-changed"*)
    cat >/dev/null
    echo "pcheck $*" >> "$PCHECKS"
    exit "${PCHECK_EXIT:-0}" ;;
  *"bash -s"*)
    cat >/dev/null
    exit 0 ;;
  *"provider-check.commit"*)
    sha="$(printf '%s' "$*" | sed -n "s/.*'\([0-9a-f]\{40\}\)'.*/\1/p")"
    [ -n "$sha" ] && printf '%s\n' "$sha" > "$MARK_FILE"
    exit 0 ;;
  *"worker-image.sha256"*)
    img="$(printf '%s' "$*" | sed -n "s/.*'\([0-9a-f]\{12\}\)'.*worker-image\.sha256.*/\1/p")"
    [ -n "$img" ] && printf '%s\n' "$img" > "$IMAGE_FILE"
    exit 0 ;;
  *"tar -C"*) cat >/dev/null ;;
  *"curl "*) echo 200 ;;
esac
exit 0
"""


def make_repo(tmp_path: Path) -> tuple[Path, list[str], dict[str, str]]:
    repo = tmp_path / "repo"
    for path in (
        "controller/worker-image/Dockerfile",
        "bin/vapula",
        "go/go.mod",
        "go/cmd/vapula-broker/x",
        "go/internal/broker/x",
        "go/internal/config/x",
        "go/internal/harnesses/routing.go",
        "controller/vapula-ui/x",
    ):
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("x\n")
    shutil.copy(ROOT / "controller/deploy.sh", repo / "controller/deploy.sh")
    for folder in ("controller/scripts", "controller/systemd", "runner"):
        shutil.copytree(ROOT / folder, repo / folder)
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
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "initial"]):
        subprocess.run(git + args, check=True)
    env = {
        "PATH": f"{tmp_path / 'path'}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "CALLS": str(tmp_path / "calls"),
        "PCHECKS": str(tmp_path / "pchecks"),
        "MARK_FILE": str(tmp_path / "provider-check.commit"),
        "IMAGE_FILE": str(tmp_path / "worker-image.sha256"),
        "FLEET_HOST": "user@host.example",
        "FLEET_EYESOL8_REPO": str(repo),
        "FLEET_EYESOL8_REV": "HEAD",
    }
    return repo, git, env


def head_sha(git: list[str]) -> str:
    return subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


def run_deploy(repo: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    for key in ("CALLS", "PCHECKS"):
        Path(env[key]).write_text("")
    return subprocess.run(["bash", str(repo / "controller/deploy.sh")], env=env,
                          capture_output=True, text=True, timeout=120)


def test_exit_11_keeps_mark_and_next_deploy_retries_worker_image(tmp_path: Path) -> None:
    repo, git, env = make_repo(tmp_path)
    base = head_sha(git)
    Path(env["MARK_FILE"]).write_text(base + "\n")

    # Commit 1 changes only the worker image; checker exits 11 (e.g. out of usage / credits).
    (repo / "controller/worker-image/Dockerfile").write_text("FROM alpine\n")
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "image change"], check=True)
    res1 = run_deploy(repo, {**env, "PCHECK_EXIT": "11"})
    assert res1.returncode == 0, res1.stderr
    assert Path(env["MARK_FILE"]).read_text().strip() == base

    # Commit 2 is docs-only; deploy must retry the worker-image change!
    (repo / "docs.md").write_text("note\n")
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "docs"], check=True)
    res2 = run_deploy(repo, {**env, "PCHECK_EXIT": "0"})
    assert res2.returncode == 0, res2.stderr
    pchecks2 = Path(env["PCHECKS"]).read_text()
    assert "controller/worker-image/Dockerfile" in pchecks2
    assert Path(env["MARK_FILE"]).read_text().strip() == head_sha(git)


def test_skip_on_request_counts_as_settled(tmp_path: Path) -> None:
    repo, git, env = make_repo(tmp_path)
    base = head_sha(git)
    Path(env["MARK_FILE"]).write_text(base + "\n")

    (repo / "go/internal/harnesses/routing.go").write_text("changed\n")
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "urgent fix [skip provider check]"], check=True)
    res1 = run_deploy(repo, env)
    assert res1.returncode == 0, res1.stderr
    assert Path(env["PCHECKS"]).read_text() == ""
    assert Path(env["MARK_FILE"]).read_text().strip() == head_sha(git)
