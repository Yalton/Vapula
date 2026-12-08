package verify

import (
	"context"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/store"
)

type stubRunner struct {
	lastSpec runner.ExecSpec
	res      runner.ExecResult
	output   string
}

func (s *stubRunner) Execute(_ context.Context, spec runner.ExecSpec, stdout, _ io.Writer) runner.ExecResult {
	s.lastSpec = spec
	_, _ = io.WriteString(stdout, s.output)
	return s.res
}

func TestVerifyInfraVsCodeClassification(t *testing.T) {
	cases := []struct {
		name        string
		exitCode    int
		execOutcome string
		output      string
		want        Outcome
	}{
		{"pass", 0, "exited", "12 passed", OutcomePass},
		{"missing_module", 2, "exited", "ModuleNotFoundError: No module named 'fastapi'", OutcomeEnvError},
		{"network_fault", 1, "exited", "npm ERR! code EAI_AGAIN", OutcomeEnvError},
		{"missing_binary", 127, "exited", "sh: 1: dotnet: not found", OutcomeEnvError},
		{"curl_dns_fail", 6, "exited", "curl: (6) Could not resolve host: nodejs.org", OutcomeEnvError},
		{"container_cache_perm", 1, "exited", "mkdir: cannot create directory '//.cache': Permission denied", OutcomeEnvError},
		{"missing_syslib", 101, "exited", "The system library `alsa` required by crate `alsa-sys` was not found.", OutcomeEnvError},
		{"timeout", 124, "timeout", "", OutcomeTimeout},
		{"assertion_fail", 1, "exited", "FAILED tests/test_foo.py::test_bar - AssertionError: 1 == 2", OutcomeCodeFail},
	}
	for _, tc := range cases {
		got, _ := ClassifyFailure(tc.exitCode, tc.execOutcome, tc.output, false)
		if got != tc.want {
			t.Errorf("%s: got %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestVerifierLearnsTimeoutAndUsesStaticArcFastPath(t *testing.T) {
	tmp := t.TempDir()
	st, err := store.Open(filepath.Join(tmp, "v.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()

	repoDir := filepath.Join(tmp, "repo")
	_ = os.MkdirAll(repoDir, 0o755)
	_ = os.WriteFile(filepath.Join(repoDir, "pyproject.toml"), []byte("[project]\nname='x'\n"), 0o644)

	sr := &stubRunner{res: runner.ExecResult{ExitCode: 124, Outcome: "timeout"}}
	v := Verifier{Executor: sr, Store: st}

	res := v.Verify(context.Background(), Candidate{
		RunID:                  "v-1",
		Repo:                   "org/sample",
		WorkspaceDir:           repoDir,
		VerifyCommand:          []string{"pytest", "-q"},
		Requires:               "python",
		ChangedFiles:           []string{".arch/registry.yaml"},
		AllowStaticArcFastPath: true,
	})
	if res.Outcome != OutcomeTimeout || res.LearnedTimeout != 600 {
		t.Fatalf("timeout result = %+v, want timeout & learned=600", res)
	}
	if len(sr.lastSpec.Command) != 3 || sr.lastSpec.Command[2] != "arc validate && arc gate" {
		t.Fatalf("expected static arc fast-path command, got %v", sr.lastSpec.Command)
	}
	if sr.lastSpec.Config.Network != "none" || !sr.lastSpec.ReadOnlyWork {
		t.Fatalf("expected offline readonly verify, got %+v", sr.lastSpec)
	}
}

type recordingRunner struct {
	specs   []runner.ExecSpec
	results []runner.ExecResult
}

func (r *recordingRunner) Execute(_ context.Context, spec runner.ExecSpec, _, _ io.Writer) runner.ExecResult {
	idx := len(r.specs)
	r.specs = append(r.specs, spec)
	if idx < len(r.results) {
		return r.results[idx]
	}
	return runner.ExecResult{ExitCode: 0, Outcome: "exited"}
}

func TestVerifierPreparesAndCachesVerifyEnv(t *testing.T) {
	tmp := t.TempDir()
	repoDir := filepath.Join(tmp, "repo")
	envRoot := filepath.Join(tmp, "verify-envs")
	_ = os.MkdirAll(repoDir, 0o755)
	_ = os.WriteFile(filepath.Join(repoDir, "pyproject.toml"), []byte("[project]\nname='demo'\ndependencies=['fastapi']\n"), 0o644)

	rr := &recordingRunner{}
	v := Verifier{Executor: rr, EnvCacheRoot: envRoot}

	// 1. First verify prepares the cached Python venv (bridge + RW mount), then verifies offline (none + RO mount).
	res1 := v.Verify(context.Background(), Candidate{
		RunID: "v-prep-1", Repo: "org/demo", WorkspaceDir: repoDir,
		VerifyCommand: []string{"pytest", "-q"}, Requires: "python",
	})
	if res1.Outcome != OutcomePass {
		t.Fatalf("first verify outcome = %+v, want pass", res1)
	}
	if len(rr.specs) != 2 {
		t.Fatalf("expected 2 container runs (prepare + verify), got %d", len(rr.specs))
	}
	if rr.specs[0].Config.Network != "bridge" || len(rr.specs[0].ExtraMounts) != 1 || rr.specs[0].ExtraMounts[0].ReadOnly {
		t.Fatalf("prepare spec mismatch: %+v", rr.specs[0])
	}
	if !strings.Contains(rr.specs[0].Command[2], "--system-site-packages") {
		t.Fatalf("expected --system-site-packages in python venv prepare script, got: %s", rr.specs[0].Command[2])
	}
	if rr.specs[1].Config.Network != "none" || len(rr.specs[1].ExtraMounts) != 1 || !rr.specs[1].ExtraMounts[0].ReadOnly {
		t.Fatalf("verify spec mismatch: %+v", rr.specs[1])
	}
	if rr.specs[1].Config.Env["VIRTUAL_ENV"] != "/verify-env/venv" {
		t.Fatalf("expected VIRTUAL_ENV=/verify-env/venv, got %+v", rr.specs[1].Config.Env)
	}

	// 2. Second verify with unchanged pyproject.toml hits cache -> only 1 offline container run.
	res2 := v.Verify(context.Background(), Candidate{
		RunID: "v-prep-2", Repo: "org/demo", WorkspaceDir: repoDir,
		VerifyCommand: []string{"pytest", "-q"}, Requires: "python",
	})
	if res2.Outcome != OutcomePass || len(rr.specs) != 3 {
		t.Fatalf("expected cache hit (3 total runs) and pass, got runs=%d res=%+v", len(rr.specs), res2)
	}

	// 3. Prepare failure cleans up partial env dir and returns OutcomeEnvError.
	_ = os.WriteFile(filepath.Join(repoDir, "pyproject.toml"), []byte("[project]\nname='broken'\n"), 0o644)
	failRR := &recordingRunner{results: []runner.ExecResult{{ExitCode: 1, Outcome: "exited", ErrorText: "pip failed"}}}
	vFail := Verifier{Executor: failRR, EnvCacheRoot: envRoot}
	res3 := vFail.Verify(context.Background(), Candidate{
		RunID: "v-prep-3", Repo: "org/demo", WorkspaceDir: repoDir,
		VerifyCommand: []string{"pytest", "-q"}, Requires: "python",
	})
	if res3.Outcome != OutcomeEnvError {
		t.Fatalf("expected OutcomeEnvError on prepare failure, got %+v", res3)
	}
}

func TestVerifierRunsRunTomlSetupIntoVerifyEnv(t *testing.T) {
	tmp := t.TempDir()
	repoDir := filepath.Join(tmp, "repo")
	envRoot := filepath.Join(tmp, "verify-envs")
	_ = os.MkdirAll(filepath.Join(repoDir, ".vapula"), 0o755)
	_ = os.WriteFile(filepath.Join(repoDir, ".vapula", "run.toml"), []byte("setup = [\"echo setup-ok > /verify-env/bin/custom\"]\n"), 0o644)

	rr := &recordingRunner{}
	v := Verifier{Executor: rr, EnvCacheRoot: envRoot}
	res := v.Verify(context.Background(), Candidate{
		RunID: "v-setup", Repo: "org/setup", WorkspaceDir: repoDir,
		VerifyCommand: []string{"custom"}, Requires: "worker",
	})
	if res.Outcome != OutcomePass || len(rr.specs) != 2 {
		t.Fatalf("expected setup prepare + offline verify pass, got runs=%d res=%+v", len(rr.specs), res)
	}
	if rr.specs[0].Config.Image != "fleet-worker:latest" {
		t.Fatalf("expected fleet-worker:latest for worker preset, got %q", rr.specs[0].Config.Image)
	}
	if got := rr.specs[0].Command[2]; got == "" || rr.specs[0].Config.Env["VERIFY_ENV"] != "/verify-env" {
		t.Fatalf("expected setup command with VERIFY_ENV=/verify-env, got cmd=%v env=%v", rr.specs[0].Command, rr.specs[0].Config.Env)
	}
}

func TestVerifierPreparesDotnetNugetCache(t *testing.T) {
	tmp := t.TempDir()
	repoDir := filepath.Join(tmp, "game")
	envRoot := filepath.Join(tmp, "verify-envs")
	_ = os.MkdirAll(repoDir, 0o755)
	_ = os.WriteFile(filepath.Join(repoDir, "Game.csproj"), []byte("<Project Sdk=\"Microsoft.NET.Sdk\"></Project>\n"), 0o644)

	rr := &recordingRunner{}
	v := Verifier{Executor: rr, EnvCacheRoot: envRoot}
	res := v.Verify(context.Background(), Candidate{
		RunID: "v-dotnet", Repo: "games/BrutalArena", WorkspaceDir: repoDir,
		VerifyCommand: []string{"dotnet", "build", "--no-restore"}, Requires: "worker",
	})
	if res.Outcome != OutcomePass || len(rr.specs) != 2 {
		t.Fatalf("expected dotnet prepare + offline verify pass, got runs=%d res=%+v", len(rr.specs), res)
	}
	if !strings.Contains(rr.specs[0].Command[2], "dotnet restore") ||
		!strings.Contains(rr.specs[0].Command[2], "--packages /verify-env/nuget") ||
		!strings.Contains(rr.specs[0].Command[2], "/tmp/dotnet-prep") ||
		!strings.Contains(rr.specs[0].Command[2], "MSBuildEnableWorkloadResolver=false") {
		t.Fatalf("expected writable-tmp dotnet restore with workload resolver disabled, got: %s", rr.specs[0].Command[2])
	}
	if rr.specs[1].Config.Env["NUGET_PACKAGES"] != "/verify-env/nuget" ||
		rr.specs[1].Config.Env["RestoreSources"] != "/verify-env/nuget" ||
		rr.specs[1].Config.Env["RestoreIgnoreFailedSources"] != "true" ||
		rr.specs[1].Config.Env["GodotProjectDir"] != "/tmp/dotnet-out/" ||
		rr.specs[1].Config.Env["BaseIntermediateOutputPath"] != "/tmp/dotnet-out/obj/" ||
		rr.specs[1].Config.Env["DOTNET_CLI_TELEMETRY_OPTOUT"] != "1" ||
		rr.specs[1].Config.Env["MSBuildEnableWorkloadResolver"] != "false" {
		t.Fatalf("expected offline NuGet RestoreSources, /tmp/dotnet-out build paths, and opt-outs in verify env, got %+v", rr.specs[1].Config.Env)
	}
}

func TestVerifierPreparesRustCargoCache(t *testing.T) {
	tmp := t.TempDir()
	repoDir := filepath.Join(tmp, "sim")
	envRoot := filepath.Join(tmp, "verify-envs")
	_ = os.MkdirAll(repoDir, 0o755)
	_ = os.WriteFile(filepath.Join(repoDir, "Cargo.toml"), []byte("[package]\nname=\"sim\"\nversion=\"0.1.0\"\n"), 0o644)
	_ = os.WriteFile(filepath.Join(repoDir, "Cargo.lock"), []byte("version = 3\n"), 0o644)

	rr := &recordingRunner{}
	v := Verifier{Executor: rr, EnvCacheRoot: envRoot}
	res := v.Verify(context.Background(), Candidate{
		RunID: "v-rust", Repo: "games/UntitledSim", WorkspaceDir: repoDir,
		VerifyCommand: []string{"cargo", "test"}, Requires: "worker",
	})
	if res.Outcome != OutcomePass || len(rr.specs) != 2 {
		t.Fatalf("expected rust prepare + offline verify pass, got runs=%d res=%+v", len(rr.specs), res)
	}
	if !strings.Contains(rr.specs[0].Command[2], "cargo fetch --locked") {
		t.Fatalf("expected cargo fetch --locked in prepare command, got: %s", rr.specs[0].Command[2])
	}
	if rr.specs[1].Config.Env["CARGO_HOME"] != "/verify-env/cargo" ||
		rr.specs[1].Config.Env["CARGO_NET_OFFLINE"] != "true" ||
		rr.specs[1].Config.Env["CARGO_TARGET_DIR"] != "/tmp/cargo-target" {
		t.Fatalf("expected rust offline cargo env vars, got %+v", rr.specs[1].Config.Env)
	}
}
