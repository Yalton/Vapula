package scheduler

import (
	"context"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// shaForge records the commits CI was asked about, and can report a stale PR
// head with a green check on that older commit only (vap-7au5e).
type shaForge struct {
	*fakePublishForge
	stale  string
	polled []string
}

func (f *shaForge) OpenOrUpdatePR(ctx context.Context, owner, repo, head, base, title, body string) (adapters.PullRequest, error) {
	pr, err := f.fakePublishForge.OpenOrUpdatePR(ctx, owner, repo, head, base, title, body)
	pr.HeadSHA = f.stale
	return pr, err
}

func (f *shaForge) CommitStatuses(ctx context.Context, owner, repo, sha string) ([]adapters.CommitStatus, error) {
	f.polled = append(f.polled, sha)
	if f.stale != "" {
		if sha == f.stale {
			return checksIn(adapters.CISuccess), nil
		}
		return nil, nil
	}
	return f.fakePublishForge.CommitStatuses(ctx, owner, repo, sha)
}

// noGroovy is a verify command the worker cannot run, as in vap-v7mf.
const noGroovy = "vapula-test-no-groovy tests.groovy"

const toolNote = "lacks the tool `vapula-test-no-groovy`"

func runNoTool(t *testing.T, verifyCmd, merge string, forge *shaForge) (ExecutionOutcome, string) {
	t.Helper()
	root := newForgeWithFleet(t, `{"verify_command": "`+verifyCmd+`", "git_authority": {"merge": "`+merge+`", "default_branch": "main"}}`)
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: &turnDriver{turns: []map[string]string{{"work.txt": "x\n"}}},
		MaxRepairs: 2, Containers: newHostContainers(), CIPollInterval: time.Millisecond, CIWaitTimeout: 100 * time.Millisecond,
		// A frontier writer: a local model's PR waits for a review anyway.
		ResolveAgent: func(string) harnesses.AgentEngine {
			return harnesses.AgentEngine{AgentID: "nova", Name: "nova", Runtime: "opencode", Provider: "frontier-test", Model: "m"}
		}}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Do the thing","description":"x"}`, AgentID: "nova",
	})
	head, _ := exec.Command("git", "-C", filepath.Join(root, "org", "r.git"), "rev-parse", "vapula/r-1").Output()
	return out, strings.TrimSpace(string(head))
}

func green() *shaForge { return &shaForge{fakePublishForge: &fakePublishForge{hasCI: true}} }

// dockerFallback is how vap-v7mf itself read: with no groovy, a test of the
// verify command reached for Docker.
const dockerFallback = "echo 'failed to connect to the docker API at unix:///var/run/docker.sock; check if the path is correct'; exit 1"

func TestMissingToolThatReachesForDockerIsMergedOnGreenCI(t *testing.T) {
	forge := green()
	out, _ := runNoTool(t, dockerFallback, "agent", forge)
	if out.FinalState != store.WorkStateDone || out.Phase != "merged" || len(forge.mergeReqs) != 1 ||
		strings.HasPrefix(forge.prTitles[0], "WIP:") || !strings.Contains(out.ErrorDetail, "lacks a Docker daemon") ||
		!strings.Contains(out.ErrorDetail, "same exit code") {
		t.Fatalf("outcome = %+v titles=%q merges=%d, want done/merged", out, forge.prTitles, len(forge.mergeReqs))
	}
}

// A missing tool opens a normal PR, and green checks of the repository on the
// pushed commit merge it (vap-7au5e).
func TestMissingToolIsMergedOnGreenCI(t *testing.T) {
	forge := green()
	out, head := runNoTool(t, noGroovy, "agent", forge)
	if out.FinalState != store.WorkStateDone || out.Phase != "merged" || len(forge.mergeReqs) != 1 {
		t.Fatalf("outcome = %+v merges=%d, want done/merged", out, len(forge.mergeReqs))
	}
	if forge.mergeReqs[0].HeadSHA != head || len(forge.polled) == 0 || forge.polled[0] != head {
		t.Fatalf("merged %s, polled %v, want the pushed %s", forge.mergeReqs[0].HeadSHA, forge.polled, head)
	}
	if strings.HasPrefix(forge.prTitles[0], "WIP:") {
		t.Fatalf("title = %q, want a normal PR", forge.prTitles)
	}
	for _, text := range []string{forge.prBodies[0], out.ErrorDetail} {
		if !strings.Contains(text, toolNote) || !strings.Contains(text, "`"+noGroovy+"`") {
			t.Fatalf("text = %q, want the command that could not run", text)
		}
	}
}

// A repository whose owner merges gets the normal green PR.
func TestMissingToolLeavesAGreenPRToTheOwner(t *testing.T) {
	forge := green()
	out, _ := runNoTool(t, noGroovy, "owner", forge)
	if out.FinalState != store.WorkStateDone || out.Phase != store.PhasePROpened || len(forge.mergeReqs) != 0 ||
		strings.HasPrefix(forge.prTitles[0], "WIP:") || !strings.Contains(out.ErrorDetail, toolNote) {
		t.Fatalf("outcome = %+v titles=%q", out, forge.prTitles)
	}
}

// With no green check of this commit nothing is merged, the job ends as
// before, and the PR goes back to WIP so no one takes it for a checked one.
func TestMissingToolWithoutACheckOfThisCommit(t *testing.T) {
	cases := map[string]func(*shaForge){
		"no check on the commit": func(f *shaForge) { f.ciStates = []adapters.CIState{adapters.CINone} },
		"checks still running":   func(f *shaForge) { f.ciStates = []adapters.CIState{adapters.CIPending} },
		"only an older commit":   func(f *shaForge) { f.stale = "0123456789012345678901234567890123456789" },
	}
	for name, set := range cases {
		for _, merge := range []string{"agent", "owner"} {
			t.Run(name+"/"+merge, func(t *testing.T) {
				forge := green()
				set(forge)
				out, head := runNoTool(t, noGroovy, merge, forge)
				if out.FinalState != store.WorkStateNeedsOwner || out.Phase != "verify_failed_pr_open" || len(forge.mergeReqs) != 0 {
					t.Fatalf("outcome = %+v merges=%d, want needs_owner/verify_failed_pr_open", out, len(forge.mergeReqs))
				}
				if name == "checks still running" && !strings.Contains(out.ErrorDetail, "CI did not finish") {
					t.Fatalf("detail = %q, want why there is no result", out.ErrorDetail)
				}
				if !strings.Contains(out.ErrorDetail, "needs the tool `vapula-test-no-groovy`") {
					t.Fatalf("detail = %q", out.ErrorDetail)
				}
				last := len(forge.prTitles) - 1
				if last != 1 || strings.HasPrefix(forge.prTitles[0], "WIP:") || !strings.HasPrefix(forge.prTitles[last], "WIP: Do the thing (r-1)") {
					t.Fatalf("titles = %q, want a normal PR set back to WIP", forge.prTitles)
				}
				if len(forge.polled) == 0 || forge.polled[0] != head {
					t.Fatalf("polled %v, want the pushed %s", forge.polled, head)
				}
			})
		}
	}
}

func TestMissingToolWithARedCheckIsNotMerged(t *testing.T) {
	forge := green()
	forge.ciStates = []adapters.CIState{adapters.CIFailure}
	out, _ := runNoTool(t, noGroovy, "agent", forge)
	if out.Phase != "ci_failed" || len(forge.mergeReqs) != 0 || strings.Count(out.ErrorDetail, toolNote) != 1 {
		t.Fatalf("outcome = %+v merges=%d, want ci_failed naming the tool once", out, len(forge.mergeReqs))
	}
}

// Without CI, or when the change fails for a real reason beside the missing
// tool, the job ends as before: one WIP PR, nothing merged.
func TestMissingToolKeepsTheWIPEnding(t *testing.T) {
	cases := map[string]struct {
		cmd   string
		hasCI bool
	}{
		"no CI":                                  {noGroovy, false},
		"no network":                             {"echo Could not resolve host: example.invalid; exit 6", true},
		"a real failure beside the missing tool": {noGroovy + "; if test -s work.txt; then echo 1 test failed; exit 1; fi; exit 127", true},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			forge := green()
			forge.hasCI = c.hasCI
			out, _ := runNoTool(t, c.cmd, "agent", forge)
			if out.FinalState != store.WorkStateNeedsOwner || out.Phase != "verify_failed_pr_open" || len(forge.mergeReqs) != 0 ||
				len(forge.prTitles) != 1 || !strings.HasPrefix(forge.prTitles[0], "WIP: ") {
				t.Fatalf("outcome = %+v titles=%q merges=%d", out, forge.prTitles, len(forge.mergeReqs))
			}
		})
	}
}

// A rebase after a merge conflict fails verify for the same tool: the checks
// of the new head judge it.
func TestMissingToolSurvivesARebase(t *testing.T) {
	forge := green()
	forge.mergeErrors = []error{&adapters.StatusError{Code: 409}}
	out, _ := runNoTool(t, noGroovy, "agent", forge)
	if out.FinalState != store.WorkStateDone || out.Phase != "merged" || len(forge.mergeReqs) != 2 {
		t.Fatalf("outcome = %+v merges=%d, want merged after a rebase", out, len(forge.mergeReqs))
	}
}
