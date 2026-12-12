package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/bench"
	"vapula.dev/vapula/internal/store"
)

// benchForge is a forge repo with a base commit and a reference commit that
// fixes "value" and adds the test that proves it.
func benchForge(t *testing.T) (root, base, ref string) {
	t.Helper()
	root = newForgeWithFleet(t, `{"verify_command": "true"}`)
	seed, bare := filepath.Join(root, "seed"), filepath.Join(root, "org", "r.git")
	git := func(args ...string) string {
		out, err := exec.Command("git", append([]string{"-C", seed, "-c", "user.name=t", "-c", "user.email=t@t"}, args...)...).CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	write := func(name, body string) {
		if err := os.WriteFile(filepath.Join(seed, name), []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	write("value", "1\n")
	write("test_other.sh", "true\n")
	git("add", "-A")
	git("commit", "-q", "-m", "base")
	base = git("rev-parse", "HEAD")
	write("value", "2\n")
	write("test_value.sh", "test \"$(cat value)\" = 2\n")
	git("add", "-A")
	git("commit", "-q", "-m", "fix")
	ref = git("rev-parse", "HEAD")
	git("push", "-q", bare, "main")
	return root, base, ref
}

func runBench(t *testing.T, turns []map[string]string) (ExecutionOutcome, store.BenchResult, *fakePublishForge, string) {
	t.Helper()
	ctx := context.Background()
	root, base, ref := benchForge(t)
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	job := BenchJob{RunID: "run1", Suite: "s", Configuration: "c", Task: bench.Task{
		ID: "t1", Repo: "org/r", BaseSHA: base, ReferenceSHA: ref, Prompt: "make value 2",
		TestFiles: []string{"test_value.sh"}, TestCommand: "for t in {tests}; do sh $t || exit 1; done",
		FailToPass: []string{"test_value.sh"}, PassToPass: []string{"test_other.sh"},
	}}
	payload, err := BenchPayload(job)
	if err != nil {
		t.Fatal(err)
	}
	if err := st.AddBenchResults(ctx, []store.BenchResult{{RunID: "run1", TaskID: "t1", Suite: "s", Configuration: "c", Agent: "local"}}, time.Now()); err != nil {
		t.Fatal(err)
	}
	forge := &fakePublishForge{}
	d := &turnDriver{turns: turns}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, MaxRepairs: 1, Containers: newHostContainers(), JobsDir: t.TempDir(), Store: st}
	out := g.ExecuteWorkItem(ctx, &store.WorkItem{ID: "bench:run1:t1", SourceKind: SourceKindBench, ExternalID: "bench-run1-t1",
		Repo: "org/r", AgentID: "local", PayloadJSON: payload})
	rows, err := st.BenchResults(ctx, "run1", 0)
	if err != nil || len(rows) != 1 {
		t.Fatalf("results %v %v", rows, err)
	}
	branches, _ := exec.Command("git", "-C", filepath.Join(root, "org", "r.git"), "branch", "--list", "vapula/*").CombinedOutput()
	return out, rows[0], forge, string(branches)
}

func TestBenchJobPassesWithTheAcceptedFix(t *testing.T) {
	out, res, forge, branches := runBench(t, []map[string]string{{"value": "2\n"}})
	if out.FinalState != store.WorkStateDone || out.Phase != "bench_passed" {
		t.Fatalf("outcome %s/%s (%s)", out.FinalState, out.Phase, out.ErrorDetail)
	}
	if res.Outcome != store.BenchPassed || res.FailToPassOK == nil || !*res.FailToPassOK || !*res.PassToPassOK || res.VerifyState != "passed" {
		t.Fatalf("result %+v", res)
	}
	if res.StartedAt == 0 || res.EndedAt < res.StartedAt {
		t.Fatalf("times %d..%d", res.StartedAt, res.EndedAt)
	}
	if len(forge.prTitles) != 0 || branches != "" {
		t.Fatalf("a benchmark published: PRs %v, branches %q", forge.prTitles, branches)
	}
}

// The accepted test replaces the agent's own: an agent that "fixes" the test
// instead of the code fails.
func TestBenchJobJudgesByTheAcceptedTests(t *testing.T) {
	out, res, _, _ := runBench(t, []map[string]string{{"value": "3\n", "test_value.sh": "true\n"}})
	if out.Phase != "bench_failed" || res.Outcome != store.BenchFailed || *res.FailToPassOK || !strings.Contains(res.Detail, "fail_to_pass still fails") {
		t.Fatalf("outcome %s, result %+v", out.Phase, res)
	}
}

func TestBenchJobWithNoChangesFails(t *testing.T) {
	_, res, forge, _ := runBench(t, []map[string]string{{}})
	if res.Outcome != store.BenchFailed || !strings.Contains(res.Detail, "no_changes") {
		t.Fatalf("result %+v", res)
	}
	if len(forge.prTitles) != 0 {
		t.Fatalf("PRs %v", forge.prTitles)
	}
}

// The agent's checkout holds the base commit only: no remote to fetch the
// fix from, and not the fix itself.
func TestBenchCheckoutHidesTheFix(t *testing.T) {
	root, base, ref := benchForge(t)
	repo := filepath.Join(t.TempDir(), "repo")
	askpass := filepath.Join(t.TempDir(), "askpass")
	g := GitPipelineExecutor{}
	if err := g.clonePinned(context.Background(), askpass, filepath.Join(root, "org", "r.git"), base, repo); err != nil {
		t.Fatal(err)
	}
	if out, _ := exec.Command("git", "-C", repo, "remote").Output(); strings.TrimSpace(string(out)) != "" {
		t.Fatalf("remotes: %s", out)
	}
	if exec.Command("git", "-C", repo, "cat-file", "-e", ref).Run() == nil {
		t.Fatal("the checkout holds the reference commit")
	}
	out, _ := exec.Command("git", "-C", repo, "rev-parse", "origin/"+benchBaseBranch, "HEAD").Output()
	if got := strings.Fields(string(out)); len(got) != 2 || got[0] != base || got[1] != base {
		t.Fatalf("origin/%s and HEAD = %v, want %s", benchBaseBranch, got, base)
	}
}
