package scheduler

import (
	"context"
	"os/exec"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

func tryItJob(t *testing.T, fleet string, files map[string]string) (ExecutionOutcome, *ciDriver, *fakePublishForge, string) {
	t.Helper()
	root, bare := seedRepo(t, fleet)
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	d := &ciDriver{files: map[string]map[string]string{"": files}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add a summary command","description":"Add it."}`,
	})
	tree, _ := exec.Command("git", "-C", bare, "ls-tree", "-r", "--name-only", "vapula/r-1").Output()
	return out, d, forge.fakePublishForge, string(tree)
}

// The worker is told to try its change; its record goes on the PR, and the
// evidence directory is never committed (vap-ygek.5.4).
func TestTheWorkersTriedItRecordGoesOnThePRAndIsNotCommitted(t *testing.T) {
	out, d, forge, tree := tryItJob(t,
		`{"verify_command": "true", "try_command": "python -m tally summary examples/sample.csv", "git_authority": {"merge": "agent", "default_branch": "main"}}`,
		map[string]string{
			"work.txt":                    "x\n",
			".fleet-evidence/tried-it.md": "## Tried it\n1. Ran summary on sample.csv: printed 3 rows. Ping @owner <b>\n",
			".fleet-evidence/shot.png":    "png",
		})
	if out.Phase != "merged" {
		t.Fatalf("outcome = %+v; want merged", out)
	}
	prompt := d.runs[0].Prompt
	for _, want := range []string{"Try what you built before you finish", "This repository starts its program with: python -m tally summary examples/sample.csv", ".fleet-evidence/tried-it.md"} {
		if !strings.Contains(prompt, want) {
			t.Fatalf("prompt lacks %q:\n%s", want, prompt)
		}
	}
	if len(forge.prBodies) != 1 || !strings.Contains(forge.prBodies[0], "**Tried it**") ||
		!strings.Contains(forge.prBodies[0], "    1. Ran summary on sample.csv: printed 3 rows. Ping @\u200bowner &lt;b>") {
		t.Fatalf("PR body = %q; want the inert Tried it record", forge.prBodies)
	}
	if strings.Contains(tree, ".fleet-evidence") || !strings.Contains(tree, "work.txt") {
		t.Fatalf("published files = %q; want work.txt and no evidence", tree)
	}
}

// Without try_command the worker is told to find how the program starts; a
// record alone is no change.
func TestAChangeThatIsOnlyATriedItRecordIsNoChange(t *testing.T) {
	out, d, _, _ := tryItJob(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`,
		map[string]string{".fleet-evidence/tried-it.md": "## Tried it\nnothing\n"})
	if !strings.Contains(d.runs[0].Prompt, "Find how to start the program in README.md") {
		t.Fatalf("prompt = %q; want the find-it line", d.runs[0].Prompt)
	}
	if out.FinalState != store.WorkStateFailed || out.ErrorKind != "no_changes" {
		t.Fatalf("outcome = %+v; want failed no_changes", out)
	}
}

// A direct question the agent answers without changing anything still ends
// blocked with its answer when it also writes a record (CIT-215).
func TestARecordAloneLeavesADirectJobsAnswerStanding(t *testing.T) {
	root, _ := seedRepo(t, `{"verify_command": "false"}`)
	d := &ciDriver{files: map[string]map[string]string{"": {".fleet-evidence/tried-it.md": "Not user-reachable: a question\n"}}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: &fakePublishForge{}, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "direct:d-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		PayloadJSON: `{"instruction":"Is the cache warm?"}`,
	})
	if out.FinalState != store.WorkStateBlocked || out.Phase != PhaseNoChangeNeeded {
		t.Fatalf("outcome = %+v; want blocked %s", out, PhaseNoChangeNeeded)
	}
}
