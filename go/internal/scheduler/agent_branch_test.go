package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// defaultBranchCommitter plays an agent that follows a repository's own
// instructions to commit on the default branch: its first turn writes a file,
// checks out main and commits it there with its own git (vap-rhbw, job
// d-b7182413fbd2). Later turns change nothing.
type defaultBranchCommitter struct {
	prompts []string
	gitErr  string
}

func (d *defaultBranchCommitter) Run(ctx context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	prompt := spec.Prompt
	for i := 0; ; i++ {
		d.prompts = append(d.prompts, prompt)
		if i == 0 {
			ws := spec.WorkspaceDir
			_ = os.WriteFile(filepath.Join(ws, "health.txt"), []byte("ok\n"), 0o644)
			cmd := exec.Command("sh", "-c", "git checkout -q main && git add health.txt && git -c user.name=a -c user.email=a@a commit -q -m 'add health'")
			cmd.Dir = ws
			for _, kv := range os.Environ() {
				if !strings.HasPrefix(kv, "GIT_") {
					cmd.Env = append(cmd.Env, kv)
				}
			}
			if out, err := cmd.CombinedOutput(); err != nil {
				d.gitErr = err.Error() + ": " + string(out)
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

// The agent's commit on the default branch is still published on the job's
// branch, through a failed verify, its base comparison and a repair turn.
func TestWorkCommittedOnTheDefaultBranchIsPublished(t *testing.T) {
	d := &defaultBranchCommitter{}
	forgeRoot := newForgeWithVerify(t, "test -f never-there")
	forge := &fakePublishForge{}
	g := GitPipelineExecutor{ForgeURL: forgeRoot, Forge: forge, Driver: d, MaxRepairs: 1, Containers: newHostContainers()}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "direct:d-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add health","description":"x"}`,
	})
	if d.gitErr != "" {
		t.Fatalf("the agent's git failed: %s", d.gitErr)
	}
	if len(d.prompts) != 2 {
		t.Fatalf("prompts = %q, want the task and one repair prompt", d.prompts)
	}
	if out.Phase == PhaseNoChangeNeeded || len(forge.prTitles) == 0 {
		t.Fatalf("outcome = %+v, prompts = %q: the agent's commit was dropped", out, d.prompts)
	}
	bare := filepath.Join(forgeRoot, "org", "r.git")
	branches, _ := exec.Command("git", "-C", bare, "branch", "--list").CombinedOutput()
	main, _ := exec.Command("git", "-C", bare, "ls-tree", "-r", "--name-only", "main").CombinedOutput()
	if strings.Contains(string(main), "health.txt") {
		t.Fatalf("the agent's commit reached main on the forge")
	}
	for _, b := range strings.Fields(string(branches)) {
		if strings.HasPrefix(b, "vapula/") {
			files, _ := exec.Command("git", "-C", bare, "ls-tree", "-r", "--name-only", b).CombinedOutput()
			if !strings.Contains(string(files), "health.txt") {
				t.Fatalf("published branch %s lacks health.txt: %q", b, files)
			}
			return
		}
	}
	t.Fatalf("no job branch on the forge: %q", branches)
}
