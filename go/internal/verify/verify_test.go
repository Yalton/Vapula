package verify

import (
	"context"
	"io"
	"os"
	"path/filepath"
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
