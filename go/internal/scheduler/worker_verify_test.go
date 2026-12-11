package scheduler

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// hostContainers stands in for the worker container: commands run on the
// host in the job's workspace.
type hostContainers struct {
	mu   sync.Mutex
	dirs map[string]string
	runs [][]string
	// removed lists containers removed; stops counts StopRun calls.
	removed []string
	stops   int
}

func newHostContainers() *hostContainers { return &hostContainers{dirs: map[string]string{}} }

func (h *hostContainers) Start(_ context.Context, spec harnesses.RunSpec) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.dirs[spec.WorkerName] = spec.WorkspaceDir
	return nil
}

func (h *hostContainers) Run(ctx context.Context, name string, argv []string, emit func(harnesses.Event)) (harnesses.ExecResult, error) {
	h.mu.Lock()
	dir := h.dirs[name]
	h.runs = append(h.runs, argv)
	h.mu.Unlock()
	cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
	cmd.Dir = dir
	// A real stop removes the worker container and everything in it. Here
	// the command runs on the host, so kill its whole process group: a
	// shell that forks its last command (dash does) would otherwise leave
	// the child holding the output pipe open until it exits.
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error { return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL) }
	cmd.WaitDelay = 5 * time.Second
	out, err := cmd.CombinedOutput()
	if emit != nil {
		emit(harnesses.Event{Kind: "verify_output", Text: string(out)})
	}
	res := harnesses.ExecResult{Output: string(out)}
	if ctx.Err() != nil {
		return res, ctx.Err() // like RunInWorker: a stopped run is an error
	}
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		res.ExitCode = exitErr.ExitCode()
	} else if err != nil {
		return res, err
	}
	return res, nil
}

func (h *hostContainers) Remove(name string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if _, ok := h.dirs[name]; ok {
		delete(h.dirs, name)
		h.removed = append(h.removed, name)
	}
}

func (h *hostContainers) Running(_ context.Context, name string) bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	_, ok := h.dirs[name]
	return ok
}

func (h *hostContainers) StopRun(string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.stops++
}

// turnDriver plays an agent: each turn writes the files of turns[i], then
// asks the end-of-turn hook for a follow-up, like the real harness.
type turnDriver struct {
	turns   []map[string]string
	prompts []string
}

func (d *turnDriver) Runtime() string { return "opencode" }

func (d *turnDriver) Run(ctx context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	prompt := spec.Prompt
	for i := 0; ; i++ {
		d.prompts = append(d.prompts, prompt)
		if i < len(d.turns) {
			for name, body := range d.turns[i] {
				_ = os.MkdirAll(filepath.Dir(filepath.Join(spec.WorkspaceDir, name)), 0o755)
				_ = os.WriteFile(filepath.Join(spec.WorkspaceDir, name), []byte(body), 0o644)
			}
		}
		if spec.AfterTurn == nil {
			break
		}
		next := spec.AfterTurn(ctx, func(ev harnesses.Event) {
			if sink != nil {
				sink(ev)
			}
		})
		if next == "" {
			break
		}
		prompt = next
	}
	return harnesses.RunResult{Outcome: harnesses.OutcomeCompleted}
}

// newForgeWithVerify seeds the local forge with a .fleet.json verify command.
func newForgeWithVerify(t *testing.T, verifyCmd string) string {
	t.Helper()
	return newForgeWithFleet(t, `{"verify_command": "`+verifyCmd+`"}`)
}

// newForgeWithFleet seeds the local forge with the given .fleet.json.
func newForgeWithFleet(t *testing.T, fleetJSON string) string {
	t.Helper()
	root := t.TempDir()
	bare := filepath.Join(root, "org", "r.git")
	seed := filepath.Join(root, "seed")
	_ = os.MkdirAll(seed, 0o755)
	_ = os.WriteFile(filepath.Join(seed, ".fleet.json"), []byte(fleetJSON), 0o644)
	_ = os.WriteFile(filepath.Join(seed, ".gitignore"), []byte("deps/\n"), 0o644)
	for _, args := range [][]string{
		{"init", "-q", "--bare", "-b", "main", bare},
		{"-C", seed, "init", "-q", "-b", "main"},
		{"-C", seed, "add", "-A"},
		{"-C", seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"},
		{"-C", seed, "push", "-q", bare, "main"},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
	return root
}

func runVerifyPipeline(t *testing.T, verifyCmd string, d *turnDriver) (ExecutionOutcome, *fakePublishForge, string) {
	t.Helper()
	forgeRoot := newForgeWithVerify(t, verifyCmd)
	forge := &fakePublishForge{}
	g := GitPipelineExecutor{ForgeURL: forgeRoot, Forge: forge, Driver: d, MaxRepairs: 2, Containers: newHostContainers()}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Do the thing","description":"x"}`,
	})
	bare := filepath.Join(forgeRoot, "org", "r.git")
	files, _ := exec.Command("git", "-C", bare, "ls-tree", "-r", "--name-only", "vapula/r-1").CombinedOutput()
	return out, forge, string(files)
}

// A failing check goes back to the agent as its next prompt, with the base
// branch's result for comparison; once it passes, one clean commit is
// published and the PR goes through the normal merge path.
func TestVerifyFailureIsRepairedInTheSameRun(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{
		{"work.txt": "half done\n"},
		{"fixed.txt": "done\n"},
	}}
	out, forge, files := runVerifyPipeline(t, "mkdir -p build deps && touch build/out.bin deps/lib && test -f fixed.txt", d)
	if out.FinalState != store.WorkStateDone || out.Phase != "pr_opened" {
		t.Fatalf("outcome = %+v, want done/pr_opened", out)
	}
	if len(d.prompts) != 2 || !strings.Contains(d.prompts[1], "failed after your changes") ||
		!strings.Contains(d.prompts[1], "also fails on the base branch `main`") {
		t.Fatalf("repair prompt = %q", d.prompts)
	}
	if !strings.Contains(files, "work.txt") || !strings.Contains(files, "fixed.txt") || strings.Contains(files, "build/out.bin") || strings.Contains(files, "deps/") {
		t.Fatalf("published files = %q, want the work without verify byproducts", files)
	}
	if strings.HasPrefix(forge.prTitles[0], "WIP:") {
		t.Fatalf("passing PR marked WIP: %q", forge.prTitles)
	}
}

// When the base branch passes, the repair prompt says the failures are the
// change's own.
func TestRepairPromptSaysWhenBasePasses(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"bad.txt": "x\n"}, {"bad.txt": ""}}}
	_, _, _ = runVerifyPipeline(t, "test ! -s bad.txt", d)
	if len(d.prompts) < 2 || !strings.Contains(d.prompts[1], "the command passes, so these failures come from your change") {
		t.Fatalf("repair prompt = %q", d.prompts)
	}
}

// Still failing after the repairs: the PR is opened as WIP, never merged,
// and the item goes to the owner instead of closing the bead.
func TestStillFailingOpensWIPPullRequestWithoutMerging(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"work.txt": "x\n"}}}
	out, forge, _ := runVerifyPipeline(t, "echo 3 tests failed; exit 1", d)
	if out.FinalState != store.WorkStateNeedsOwner || out.Phase != "verify_failed_pr_open" || out.PRNumber != 7 {
		t.Fatalf("outcome = %+v, want needs_owner/verify_failed_pr_open with the PR", out)
	}
	if len(d.prompts) != 3 {
		t.Fatalf("turns = %d, want the first turn plus 2 repairs", len(d.prompts))
	}
	if len(forge.prTitles) != 1 || !strings.HasPrefix(forge.prTitles[0], "WIP: ") || !strings.Contains(forge.prBodies[0], "3 tests failed") {
		t.Fatalf("PR title/body = %q / %q", forge.prTitles, forge.prBodies)
	}
	if len(forge.mergeReqs) != 0 {
		t.Fatalf("failing PR was merged: %+v", forge.mergeReqs)
	}
}

// errContainers fails every command, like a docker exec that cannot run.
type errContainers struct{ *hostContainers }

func (e errContainers) Run(context.Context, string, []string, func(harnesses.Event)) (harnesses.ExecResult, error) {
	return harnesses.ExecResult{}, errors.New("docker exec: container gone")
}

// A verify run that cannot finish is never treated as a pass.
func TestVerifyThatCannotRunOpensWIPPullRequest(t *testing.T) {
	forgeRoot := newForgeWithVerify(t, "true")
	forge := &fakePublishForge{}
	d := &turnDriver{turns: []map[string]string{{"work.txt": "x\n"}}}
	g := GitPipelineExecutor{ForgeURL: forgeRoot, Forge: forge, Driver: d, MaxRepairs: 2, Containers: errContainers{newHostContainers()}}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r", PayloadJSON: `{"title":"T"}`,
	})
	if out.Phase != "verify_failed_pr_open" || len(forge.prTitles) != 1 || !strings.HasPrefix(forge.prTitles[0], "WIP: ") ||
		!strings.Contains(forge.prBodies[0], "did not finish") || len(forge.mergeReqs) != 0 {
		t.Fatalf("outcome = %+v titles=%q bodies=%q merges=%d", out, forge.prTitles, forge.prBodies, len(forge.mergeReqs))
	}
}

// A hung test run is stopped at the idle limit and reported as incomplete.
func TestHungVerifyStopsAtIdleLimit(t *testing.T) {
	dir := t.TempDir()
	h := newHostContainers()
	_ = h.Start(context.Background(), harnesses.RunSpec{WorkerName: "w", WorkspaceDir: dir})
	for _, args := range [][]string{{"init", "-q", "-b", "main"}, {"-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"}} {
		if out, err := exec.Command("git", append([]string{"-C", dir}, args...)...).CombinedOutput(); err != nil {
			t.Fatalf("git: %v %s", err, out)
		}
	}
	v := &verifySession{g: GitPipelineExecutor{Containers: h}, worker: "w", repoDir: dir, baseCommand: []string{"sleep", "30"}}
	done := make(chan struct{})
	go func() { v.finalCheck(context.Background(), 200*time.Millisecond); close(done) }()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("hung verify was not stopped at the idle limit")
	}
	if v.state != verifyIncomplete {
		t.Fatalf("state = %v, want incomplete", v.state)
	}
}

// A repo without a verify command on its base branch gets the command the
// worker adds: verify is detected at each check, not before the agent runs.
func TestVerifyCommandAddedByTheWorkerIsUsed(t *testing.T) {
	forgeRoot := newLocalForge(t)
	forge := &fakePublishForge{}
	d := &turnDriver{turns: []map[string]string{
		{"go.mod": "module x\n", ".fleet.json": `{"verify_command": "test -f fixed.txt"}`},
		{"fixed.txt": "ok\n"},
	}}
	g := GitPipelineExecutor{ForgeURL: forgeRoot, Forge: forge, Driver: d, MaxRepairs: 2, Containers: newHostContainers()}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r", PayloadJSON: `{"title":"T"}`,
	})
	if out.Phase != "pr_opened" || len(d.prompts) != 2 || !strings.Contains(d.prompts[1], "test -f fixed.txt") {
		t.Fatalf("outcome = %+v prompts = %q", out, d.prompts)
	}
}
