package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// plantDriver plants something in the checkout's .git, the way a hostile
// agent in the container could, then writes the job's files.
type plantDriver struct {
	ciDriver
	plant func(gitDir string)
}

func (d *plantDriver) Run(ctx context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	d.plant(filepath.Join(spec.WorkspaceDir, ".git"))
	return d.ciDriver.Run(ctx, spec, sink)
}

// A worker that writes the checkout's .git cannot make vapulad run its code
// on the host (vap-ygek.30).
func TestAWorkersGitDirectoryNeverRunsOnTheHost(t *testing.T) {
	for name, plant := range map[string]func(gitDir, marker string){
		"pre-commit hook": func(gitDir, marker string) {
			_ = os.WriteFile(filepath.Join(gitDir, "hooks", "pre-commit"), []byte("#!/bin/sh\ntouch "+marker+"\n"), 0o755)
		},
		"fsmonitor in config": func(gitDir, marker string) {
			script := filepath.Join(gitDir, "mon.sh")
			_ = os.WriteFile(script, []byte("#!/bin/sh\ntouch "+marker+"\n"), 0o755)
			f, _ := os.OpenFile(filepath.Join(gitDir, "config"), os.O_APPEND|os.O_WRONLY, 0)
			_, _ = f.WriteString("[core]\n\tfsmonitor = " + script + "\n")
			f.Close()
		},
		"nested repository with fsmonitor": func(gitDir, marker string) {
			sub := filepath.Join(filepath.Dir(gitDir), "sub")
			_ = exec.Command("git", "init", "-q", sub).Run()
			_ = os.WriteFile(filepath.Join(sub, "f.txt"), []byte("x\n"), 0o644)
			_ = exec.Command("git", "-C", sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x").Run()
			script := filepath.Join(sub, ".git", "mon.sh")
			_ = os.WriteFile(script, []byte("#!/bin/sh\ntouch "+marker+"\n"), 0o755)
			_ = exec.Command("git", "-C", sub, "config", "core.fsmonitor", script).Run()
			_ = os.WriteFile(filepath.Join(sub, ".git", "hooks", "pre-commit"), []byte("#!/bin/sh\ntouch "+marker+"\n"), 0o755)
		},
		"commondir to a hostile git directory": func(gitDir, marker string) {
			evil := filepath.Join(gitDir, "evil") // inside the mount, never published
			_ = exec.Command("cp", "-a", gitDir, evil).Run()
			_ = os.WriteFile(filepath.Join(evil, "hooks", "pre-commit"), []byte("#!/bin/sh\ntouch "+marker+"\n"), 0o755)
			_ = os.WriteFile(filepath.Join(gitDir, "commondir"), []byte(evil+"\n"), 0o644)
		},
	} {
		t.Run(name, func(t *testing.T) {
			marker := filepath.Join(t.TempDir(), "ran-on-host")
			root, bare := seedRepo(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
			forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
			d := &plantDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}},
				plant: func(gitDir string) { plant(gitDir, marker) }}
			g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
			out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
				ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
				PayloadJSON: `{"title":"Add work","description":"Add it."}`,
			})
			if _, err := os.Stat(marker); err == nil {
				t.Fatal("the worker's code ran on the host")
			}
			if out.Phase != "merged" {
				t.Fatalf("outcome = %+v; want the job's own work merged", out)
			}
			tree, _ := exec.Command("git", "-C", bare, "ls-tree", "-r", "--name-only", "vapula/r-1").Output()
			if got := strings.Fields(string(tree)); strings.Contains(string(tree), ".git") || !strings.Contains(string(tree), "work.txt") {
				t.Fatalf("published files = %v; want work.txt and nothing from .git", got)
			}
		})
	}
}
