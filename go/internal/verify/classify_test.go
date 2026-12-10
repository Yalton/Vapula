package verify

import (
	"context"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/runner"
)

// testdata/map-62ii-verify-output.txt is the real output of yalt/map's
// `scripts/run-tests.sh -q` at d9df00b in Vapula's read-only verify
// container (map-62ii, 2026-12-09): pytest's PytestCacheWarning lines about
// the read-only workspace, then the real cause, 3 failed tests.
func TestReadOnlyCacheWarningIsNotAnEnvFault(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("testdata", "map-62ii-verify-output.txt"))
	if err != nil {
		t.Fatal(err)
	}
	got, detail := ClassifyFailure(1, "exited", string(raw), false)
	if got != OutcomeCodeFail {
		t.Fatalf("outcome = %q (%s), want code_fail", got, detail)
	}
	for _, want := range []string{"3 failed, 251 passed", "FAILED tests/test_discovery_rules.py::test_findings_html_shows_human_readable_node_labels", "FAILED tests/test_next_moves.py::test_excludes_built_recurring_routines_and_badges_research_only_repos"} {
		if !strings.Contains(detail, want) {
			t.Fatalf("detail %q is missing %q", detail, want)
		}
	}
	if strings.Contains(detail, "....F") {
		t.Fatalf("detail shows the progress line instead of the cause: %q", detail)
	}
}

func TestClassifierDetailNamesTheMatchingLine(t *testing.T) {
	out := "collected 4 items\nrunning setup\nmkdir: cannot create directory '/home/worker/.cache': Permission denied\n"
	got, detail := ClassifyFailure(1, "exited", out, false)
	if got != OutcomeEnvError || !strings.Contains(detail, "mkdir: cannot create directory") {
		t.Fatalf("got %q %q, want env_error naming the mkdir line", got, detail)
	}
}

func TestRunnerSummariesClassifyAsCodeFailure(t *testing.T) {
	cases := map[string]string{
		"go":     "--- FAIL: TestParse (0.00s)\n    parse_test.go:12: want 2\nFAIL\nFAIL\tvapula.dev/x\t0.01s\n",
		"jest":   "Tests:       2 failed, 10 passed, 12 total\n",
		"vitest": " Test Files  1 failed | 3 passed (4)\n      Tests  2 failed | 8 passed (10)\n",
		"dotnet": "  Failed Game.Tests.Combat.Hit [12 ms]\nFailed!  - Failed:     1, Passed:    40, Skipped:     0, Total:    41\n",
		"cargo":  "test result: FAILED. 3 passed; 1 failed; 0 ignored\n",
	}
	for name, out := range cases {
		// Each also carries a read-only warning that used to win.
		out = "warning: could not write cache: Read-only file system\n" + out
		if got, detail := ClassifyFailure(1, "exited", out, false); got != OutcomeCodeFail {
			t.Errorf("%s: got %q (%s), want code_fail", name, got, detail)
		}
	}
}

func TestVerifySetsPythonCacheEnv(t *testing.T) {
	repoDir := t.TempDir()
	sr := &stubRunner{res: runner.ExecResult{ExitCode: 0, Outcome: "exited"}}
	(Verifier{Executor: sr}).Verify(context.Background(), Candidate{RunID: "env", Repo: "org/x", WorkspaceDir: repoDir, VerifyCommand: []string{"pytest", "-q"}, Requires: "worker"})
	env := sr.lastSpec.Config.Env
	if env["PYTHONDONTWRITEBYTECODE"] != "1" || !strings.Contains(env["PYTEST_ADDOPTS"], "-p no:cacheprovider") {
		t.Fatalf("verify env = %v, want PYTHONDONTWRITEBYTECODE=1 and -p no:cacheprovider", env)
	}
}

// seqRunner returns one canned output per verify run, in order.
type seqRunner struct {
	outputs []string
	runs    int
}

func (s *seqRunner) Execute(_ context.Context, _ runner.ExecSpec, stdout, _ io.Writer) runner.ExecResult {
	i := s.runs
	s.runs++
	if i >= len(s.outputs) {
		i = len(s.outputs) - 1
	}
	_, _ = io.WriteString(stdout, s.outputs[i])
	if strings.Contains(s.outputs[i], "failed") {
		return runner.ExecResult{ExitCode: 1, Outcome: "exited"}
	}
	return runner.ExecResult{ExitCode: 0, Outcome: "exited"}
}

// gitRepoWithBase makes a repo whose branch "base" is the parent of HEAD.
func gitRepoWithBase(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	run := func(args ...string) {
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
	run("init", "-q", "-b", "main")
	_ = os.WriteFile(filepath.Join(dir, "a.txt"), []byte("base\n"), 0o644)
	run("add", ".")
	run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
	run("branch", "base")
	_ = os.WriteFile(filepath.Join(dir, "a.txt"), []byte("candidate\n"), 0o644)
	run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "candidate")
	return dir
}

const (
	failA = "FAILED tests/test_a.py::test_one - AssertionError: 1 == 2"
	failB = "FAILED tests/test_b.py::test_two - KeyError: 'due'"
	failC = "FAILED tests/test_c.py::test_three - assert 0 == 1"
)

func pytestOut(lines ...string) string {
	return fmt.Sprintf("..F.F\n=== short test summary info ===\n%s\n%d failed, 251 passed in 1s\n", strings.Join(lines, "\n"), len(lines))
}

func TestFailuresThatAlsoFailOnBaseDoNotBlock(t *testing.T) {
	repo := gitRepoWithBase(t)
	sr := &seqRunner{outputs: []string{pytestOut(failA, failB, failC), pytestOut(failA, failB, failC)}}
	v := Verifier{Executor: sr}
	cand := Candidate{RunID: "c1", Repo: "org/base-only", WorkspaceDir: repo, VerifyCommand: []string{"pytest", "-q"}, Requires: "worker", BaseRef: "base"}
	res := v.Verify(context.Background(), cand)
	if res.Outcome != OutcomePass || !strings.Contains(res.Detail, "already fail on the base branch") || !strings.Contains(res.Detail, "tests/test_b.py::test_two") {
		t.Fatalf("result = %+v, want pass noting the base-branch failures", res)
	}
	// The base result is cached per base commit: a second candidate runs verify once.
	res2 := v.Verify(context.Background(), cand)
	if res2.Outcome != OutcomePass || sr.runs != 3 {
		t.Fatalf("second verify = %+v after %d runs, want pass with the base result reused (3 runs)", res2, sr.runs)
	}
}

func TestNewFailuresStillBlockAndNamePreexistingOnes(t *testing.T) {
	repo := gitRepoWithBase(t)
	sr := &seqRunner{outputs: []string{pytestOut(failA, failB, failC), pytestOut(failA, failB)}}
	res := (Verifier{Executor: sr}).Verify(context.Background(), Candidate{RunID: "c2", Repo: "org/new-fail", WorkspaceDir: repo, VerifyCommand: []string{"pytest", "-q"}, Requires: "worker", BaseRef: "base"})
	if res.Outcome != OutcomeCodeFail {
		t.Fatalf("outcome = %q, want code_fail", res.Outcome)
	}
	if !strings.Contains(res.Detail, "new failures: "+failC) || strings.Contains(res.Detail, "new failures: "+failA) {
		t.Fatalf("detail = %q, want only test_three as new", res.Detail)
	}
	if !strings.HasPrefix(res.Output, "These tests already fail on the base branch") {
		t.Fatalf("repair output must start with the base-branch note, got %q", res.Output[:80])
	}
}

func TestGreenBaseKeepsCandidateFailure(t *testing.T) {
	repo := gitRepoWithBase(t)
	sr := &seqRunner{outputs: []string{pytestOut(failA, failB, failC), "254 passed in 1s\n"}}
	res := (Verifier{Executor: sr}).Verify(context.Background(), Candidate{RunID: "c3", Repo: "org/green-base", WorkspaceDir: repo, VerifyCommand: []string{"pytest", "-q"}, Requires: "worker", BaseRef: "base"})
	if res.Outcome != OutcomeCodeFail || strings.Contains(res.Detail, "base") {
		t.Fatalf("result = %+v, want the candidate's own code_fail", res)
	}
}
