package runner

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestLoadRunConfigParsesFixturesFromTOMLAndFleetJSON(t *testing.T) {
	// 1. Parse [[fixtures]] from .vapula/run.toml
	dir1 := t.TempDir()
	_ = os.MkdirAll(filepath.Join(dir1, ".vapula"), 0o755)
	tomlBody := `
image = "python:3.12-slim"
[[fixtures]]
alias = "fake-waygate"
image = "python:3.12-slim"
command = ["python3", "-m", "http.server", "8900"]
mount_workspace = true
ready_command = ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8900')"]
`
	_ = os.WriteFile(filepath.Join(dir1, ".vapula", "run.toml"), []byte(tomlBody), 0o644)
	cfg, err := LoadRunConfig(dir1, "")
	if err != nil {
		t.Fatalf("LoadRunConfig toml: %v", err)
	}
	if len(cfg.Fixtures) != 1 || cfg.Fixtures[0].Alias != "fake-waygate" || !cfg.Fixtures[0].MountWork {
		t.Fatalf("unexpected toml fixtures: %+v", cfg.Fixtures)
	}

	// 2. Fallback to .fleet.json fixtures when .vapula/run.toml is absent
	dir2 := t.TempDir()
	fleetJSON := `{"verify_command":"pytest -q","fixtures":[{"alias":"mock-forgejo","image":"python:3.12-slim","command":["python3","-m","http.server","3000"]}]}`
	_ = os.WriteFile(filepath.Join(dir2, ".fleet.json"), []byte(fleetJSON), 0o644)
	cfg2, err := LoadRunConfig(dir2, "python")
	if err != nil {
		t.Fatalf("LoadRunConfig fleet.json: %v", err)
	}
	if len(cfg2.Fixtures) != 1 || cfg2.Fixtures[0].Alias != "mock-forgejo" {
		t.Fatalf("unexpected fleet.json fixtures: %+v", cfg2.Fixtures)
	}

	// 3. Reject invalid alias and duplicate alias
	if err := validateFixtures([]FixtureSpec{{Alias: "BAD_ALIAS", Image: "alpine"}}); err == nil {
		t.Fatalf("expected invalid alias error")
	}
	if err := validateFixtures([]FixtureSpec{
		{Alias: "db", Image: "alpine"},
		{Alias: "db", Image: "alpine"},
	}); err == nil {
		t.Fatalf("expected duplicate alias error")
	}
}

func TestBuildFixtureDockerArgsHardeningAndReadonlyMount(t *testing.T) {
	args := BuildFixtureDockerArgs("r-123", "vapula-net-r-123", "/tmp/ws", FixtureSpec{
		Alias:     "fake-waygate",
		Image:     "fleet-worker:latest",
		Command:   []string{"python3", "-m", "http.server", "8900"},
		Env:       map[string]string{"PORT": "8900"},
		MountWork: true,
	})
	joined := strings.Join(args, " ")
	for _, want := range []string{
		"--detach",
		"--rm",
		"--name vapula-fix-r-123-fake-waygate",
		"--cap-drop=ALL",
		"--security-opt=no-new-privileges",
		"--network vapula-net-r-123",
		"--network-alias fake-waygate",
		"type=bind,src=/tmp/ws,dst=/workspace,readonly",
		"--env PORT=8900",
	} {
		if !strings.Contains(joined, want) {
			t.Fatalf("missing %q in fixture args: %s", want, joined)
		}
	}
}

func TestBuildDockerArgsInjectsWritableHomeDefaults(t *testing.T) {
	args, err := BuildDockerArgs(ExecSpec{
		RunID:        "r-env",
		WorkspaceDir: "/tmp/ws",
		Config:       RunConfig{Image: "python:3.12-slim", Network: "none"},
		Command:      []string{"pytest"},
	})
	if err != nil {
		t.Fatalf("BuildDockerArgs: %v", err)
	}
	joined := strings.Join(args, " ")
	for _, want := range []string{
		"--env HOME=/tmp",
		"--env XDG_CACHE_HOME=/tmp/.cache",
		"--env PYTHONDONTWRITEBYTECODE=1",
	} {
		if !strings.Contains(joined, want) {
			t.Fatalf("missing %q in docker args: %s", want, joined)
		}
	}
}

func TestLoadRunConfigHonorsTimeoutAlias(t *testing.T) {
	tmp := t.TempDir()
	_ = os.MkdirAll(filepath.Join(tmp, ".vapula"), 0o755)
	_ = os.WriteFile(filepath.Join(tmp, ".vapula", "run.toml"), []byte("timeout = 1800\n"), 0o644)
	cfg, err := LoadRunConfig(tmp, "python")
	if err != nil {
		t.Fatalf("LoadRunConfig: %v", err)
	}
	if cfg.TimeoutSeconds != 1800 || cfg.ExplicitTimeout != 1800 {
		t.Fatalf("got timeout=%d explicit=%d, want 1800", cfg.TimeoutSeconds, cfg.ExplicitTimeout)
	}
}
