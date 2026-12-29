"""controller/scripts/retire-legacy-settings.sh, run against a fake home (vap-mozx)."""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "controller" / "scripts" / "retire-legacy-settings.sh"


def run(home: Path, **env: str) -> subprocess.CompletedProcess:
    full = {"PATH": os.environ["PATH"], "HOME": str(home), **env}
    return subprocess.run(["bash", str(SCRIPT), "2026-12-28"], env=full, capture_output=True, text=True, check=True)


def fake_home(tmp_path: Path, with_state: bool = True) -> Path:
    legacy = tmp_path / ".config" / "agent-fleet"
    legacy.mkdir(parents=True)
    (legacy / "fleet-settings.json").write_text('{"old": true}\n')
    (legacy / "fleet-settings.json.last-good").write_text('{"old": "good"}\n')
    (legacy / "fleet-settings.json.bak").write_text('{"old": "bak"}\n')
    if with_state:
        state = tmp_path / "agent-fleet" / "go-state"
        state.mkdir(parents=True)
        (state / "settings.json").write_text('{"live": true}\n')
    return tmp_path


def names(home: Path) -> set[str]:
    return {p.name for p in (home / ".config" / "agent-fleet").iterdir()}


def test_the_legacy_file_is_renamed_once_and_the_live_one_is_left_alone(tmp_path):
    home = fake_home(tmp_path)
    first = run(home)
    assert names(home) == {
        "fleet-settings.json.retired-2026-12-28",
        "fleet-settings.json.last-good.retired-2026-12-28",
        "fleet-settings.json.bak",
    }
    assert (home / ".config/agent-fleet/fleet-settings.json.retired-2026-12-28").read_text() == '{"old": true}\n'
    assert (home / "agent-fleet/go-state/settings.json").read_text() == '{"live": true}\n'
    assert first.stdout.count("legacy settings: renamed") == 2

    second = run(home)
    assert second.stdout == "" and second.stderr == ""
    assert names(home) == {
        "fleet-settings.json.retired-2026-12-28",
        "fleet-settings.json.last-good.retired-2026-12-28",
        "fleet-settings.json.bak",
    }


def test_nothing_is_renamed_while_vapulad_has_no_settings_of_its_own(tmp_path):
    home = fake_home(tmp_path, with_state=False)
    assert run(home).stdout == ""
    assert "fleet-settings.json" in names(home)


def test_the_state_directory_comes_from_the_vapulad_env_file(tmp_path):
    home = fake_home(tmp_path, with_state=False)
    state = tmp_path / "elsewhere"
    state.mkdir()
    (state / "settings.json").write_text("{}\n")
    (home / ".config/agent-fleet/vapulad-go.env").write_text(f'VAPULA_STATE_DIR="{state}"\n')
    run(home)
    assert "fleet-settings.json.retired-2026-12-28" in names(home)


def test_an_existing_retired_copy_is_never_overwritten(tmp_path):
    home = fake_home(tmp_path)
    taken = home / ".config/agent-fleet/fleet-settings.json.retired-2026-12-28"
    taken.write_text("earlier\n")
    result = run(home)
    assert taken.read_text() == "earlier\n"
    assert (home / ".config/agent-fleet/fleet-settings.json").exists()
    assert "already exists" in result.stderr
