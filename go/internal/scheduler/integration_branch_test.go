package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// baseForge records the base branch each PR is opened against.
type baseForge struct {
	*fakePublishForge
	bases []string
}

func (f *baseForge) OpenOrUpdatePR(ctx context.Context, owner, repo, head, base, title, body string) (adapters.PullRequest, error) {
	f.bases = append(f.bases, base)
	return f.fakePublishForge.OpenOrUpdatePR(ctx, owner, repo, head, base, title, body)
}

// seedRepo makes a bare forge repository org/r whose main holds fleetJSON.
func seedRepo(t *testing.T, fleetJSON string) (root, bare string) {
	t.Helper()
	root = t.TempDir()
	bare = filepath.Join(root, "org", "r.git")
	seed := filepath.Join(root, "seed")
	if err := os.MkdirAll(seed, 0o755); err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(filepath.Join(seed, ".fleet.json"), []byte(fleetJSON), 0o644)
	for _, args := range [][]string{
		{"init", "-q", "--bare", "-b", "main", bare},
		{"-C", seed, "init", "-q", "-b", "main"},
		{"-C", seed, "add", "."},
		{"-C", seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"},
		{"-C", seed, "push", "-q", bare, "main"},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
	return root, bare
}

// A repo whose .fleet.json names an integration branch has its jobs start
// from that branch and their PRs target it; the branch is made from the
// default branch when missing, and Vapula merges into it (vap-ygek.6).
func TestJobsInARepoWithAnIntegrationBranchStartFromItAndMergeIntoIt(t *testing.T) {
	root, bare := seedRepo(t, `{"verify_command": "true", "integration_branch": "integration"}`)
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}

	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add work.txt","description":"Add it."}`,
	})
	if out.FinalState != store.WorkStateDone || out.Phase != "merged" {
		t.Fatalf("outcome = %+v; want done/merged", out)
	}
	if ref, err := exec.Command("git", "-C", bare, "rev-parse", "--verify", "refs/heads/integration").CombinedOutput(); err != nil {
		t.Fatalf("integration branch not made: %s", ref)
	}
	if len(forge.bases) != 1 || forge.bases[0] != "integration" {
		t.Fatalf("PR bases = %v; want [integration]", forge.bases)
	}
	if len(forge.mergeReqs) != 1 || forge.mergeReqs[0].TargetBranch != "integration" {
		t.Fatalf("merges = %+v; want one into integration", forge.mergeReqs)
	}
}

// The sender is the default branch's, also for a job that starts from another
// branch (vap-j96is).
func TestAnIntegrationBranchJobTakesTheSenderOfTheDefaultBranch(t *testing.T) {
	root, bare := seedRepo(t, `{"verify_command": "true", "integration_branch": "integration", "commit_author": {"email": "main@example.invalid"}}`)
	seed := filepath.Join(root, "seed")
	_ = os.WriteFile(filepath.Join(seed, ".fleet.json"), []byte(`{"verify_command": "true", "integration_branch": "integration", "commit_author": {"email": "other@example.invalid"}}`), 0o644)
	gitIn(t, seed, "-c", "commit.gpgsign=false", "commit", "-q", "-a", "-m", "on integration only")
	gitIn(t, seed, "push", "-q", bare, "HEAD:integration")

	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	if out := runIntegrationJob(t, root, forge); out.Phase != "merged" {
		t.Fatalf("outcome = %+v; want merged", out)
	}
	if got := gitIn(t, bare, "log", "-1", "--format=%ae %ce", "vapula/r-1"); got != "main@example.invalid main@example.invalid" {
		t.Fatalf("job commit is from %s; want the default branch's address", got)
	}
}

// git_authority.merge still decides: "pr" leaves the integration PR for the
// owner.
func TestAnIntegrationBranchKeepsAnExplicitMergeMode(t *testing.T) {
	root, _ := seedRepo(t, `{"verify_command": "true", "integration_branch": "integration", "git_authority": {"merge": "owner", "push_main": "owner"}}`)
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add work.txt","description":"Add it."}`,
	})
	if out.Phase != store.PhasePROpened || len(forge.mergeReqs) != 0 || len(forge.bases) != 1 || forge.bases[0] != "integration" {
		t.Fatalf("outcome = %+v, merges %d, bases %v; want pr_opened into integration, not merged", out, len(forge.mergeReqs), forge.bases)
	}
}

// Naming the default branch as the integration branch would let Vapula merge
// into it past the owner: the job goes to the owner and nothing is pushed.
func TestAnIntegrationBranchThatIsTheDefaultBranchGoesToTheOwner(t *testing.T) {
	root, _ := seedRepo(t, `{"verify_command": "true", "integration_branch": "main"}`)
	forge := &baseForge{fakePublishForge: &fakePublishForge{}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: &ciDriver{}, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add work.txt","description":"Add it."}`,
	})
	if out.FinalState != store.WorkStateNeedsOwner || out.ErrorKind != "integration_branch" || !strings.Contains(out.ErrorDetail, "default branch") {
		t.Fatalf("outcome = %+v; want needs_owner integration_branch", out)
	}
}

// gitIn runs git in dir and fails the test on error.
func gitIn(t *testing.T, dir string, args ...string) string {
	t.Helper()
	out, err := exec.Command("git", append([]string{"-C", dir, "-c", "user.name=t", "-c", "user.email=t@t"}, args...)...).CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v %s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

func runIntegrationJob(t *testing.T, root string, forge *baseForge) ExecutionOutcome {
	t.Helper()
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	return g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add work.txt","description":"Add it."}`,
	})
}

// An integration branch left behind the default branch (Go jobs went to the
// default branch until vap-ygek.6) is brought up to date before the job
// starts from it.
func TestAnIntegrationBranchBehindTheDefaultBranchIsBroughtUpToDate(t *testing.T) {
	root, bare := seedRepo(t, `{"verify_command": "true", "integration_branch": "integration"}`)
	seed := filepath.Join(root, "seed")
	gitIn(t, seed, "push", "-q", bare, "main:integration")
	_ = os.WriteFile(filepath.Join(seed, "later.txt"), []byte("on main only\n"), 0o644)
	gitIn(t, seed, "add", ".")
	gitIn(t, seed, "commit", "-q", "-m", "later")
	gitIn(t, seed, "push", "-q", bare, "main")
	mainTip := gitIn(t, bare, "rev-parse", "main")

	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	if out := runIntegrationJob(t, root, forge); out.Phase != "merged" {
		t.Fatalf("outcome = %+v; want merged", out)
	}
	gitIn(t, bare, "merge-base", "--is-ancestor", mainTip, "integration")
	if tree := gitIn(t, bare, "ls-tree", "--name-only", "vapula/r-1"); !strings.Contains(tree, "later.txt") {
		t.Fatalf("job branch files = %q; want it cut from the up-to-date integration branch", tree)
	}
}

// An integration branch with work the default branch lacks is left as it is,
// and the job starts from it. Its own .fleet.json, without the key, does not
// stop the merge: the default branch's file chose the branch.
func TestAnIntegrationBranchAheadOfTheDefaultBranchIsKept(t *testing.T) {
	root, bare := seedRepo(t, `{"verify_command": "true", "integration_branch": "integration"}`)
	other := filepath.Join(root, "other")
	gitIn(t, root, "clone", "-q", bare, other)
	gitIn(t, other, "checkout", "-q", "-b", "integration")
	_ = os.WriteFile(filepath.Join(other, ".fleet.json"), []byte(`{"verify_command": "true"}`), 0o644)
	_ = os.WriteFile(filepath.Join(other, "wip.txt"), []byte("integration only\n"), 0o644)
	gitIn(t, other, "add", ".")
	gitIn(t, other, "commit", "-q", "-m", "integration work")
	gitIn(t, other, "push", "-q", "origin", "integration")
	before := gitIn(t, bare, "rev-parse", "integration")

	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	if out := runIntegrationJob(t, root, forge); out.Phase != "merged" || len(forge.bases) != 1 || forge.bases[0] != "integration" {
		t.Fatalf("outcome = %+v, bases %v; want merged into integration", out, forge.bases)
	}
	if got := gitIn(t, bare, "rev-parse", "integration"); got != before {
		t.Fatalf("integration moved from %s to %s; want it kept", before, got)
	}
	if tree := gitIn(t, bare, "ls-tree", "--name-only", "vapula/r-1"); !strings.Contains(tree, "wip.txt") {
		t.Fatalf("job branch files = %q; want it cut from integration", tree)
	}
}

// A job's own commit cannot give it merge rights: naming the default branch
// as integration_branch in its change does not get its PR merged.
func TestAJobCannotNameItsOwnIntegrationBranch(t *testing.T) {
	root, _ := seedRepo(t, `{"verify_command": "true"}`)
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	d := &ciDriver{files: map[string]map[string]string{"": {".fleet.json": `{"verify_command": "true", "integration_branch": "main"}`}}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Edit .fleet.json","description":"Edit it."}`,
	})
	if out.Phase != store.PhasePROpened || len(forge.mergeReqs) != 0 {
		t.Fatalf("outcome = %+v, merges %d; want the PR left for the owner", out, len(forge.mergeReqs))
	}
}

// A direct job whose submitter chose base_branch (the job API, vap-ygek.10)
// starts from that branch and its PR targets it, even in a repository with
// an integration branch.
func TestADirectJobStartsFromTheBaseBranchItsSubmitterChose(t *testing.T) {
	root, bare := seedRepo(t, `{"verify_command": "true", "integration_branch": "integration"}`)
	for _, args := range [][]string{
		{"-C", bare, "branch", "release", "main"},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}

	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "direct:d-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		PayloadJSON: `{"thread_id":"d-1","instruction":"Add work.txt","base_branch":"release"}`,
	})
	if len(forge.bases) != 1 || forge.bases[0] != "release" {
		t.Fatalf("PR bases = %v; want [release]", forge.bases)
	}
	// release's .fleet.json names no merge mode: the PR is the owner's.
	if out.Phase != store.PhasePROpened || len(forge.mergeReqs) != 0 {
		t.Fatalf("outcome = %+v, merges = %+v; want the PR left for the owner", out, forge.mergeReqs)
	}
	if out, err := exec.Command("git", "-C", bare, "rev-parse", "--verify", "refs/heads/integration").CombinedOutput(); err == nil {
		t.Fatalf("integration branch was made for a job that chose its base: %s", out)
	}
}

// Naming the default branch as base_branch is no choice: the job goes to the
// integration branch as any other would.
func TestABaseBranchThatIsTheDefaultBranchStillUsesTheIntegrationBranch(t *testing.T) {
	root, _ := seedRepo(t, `{"verify_command": "true", "integration_branch": "integration"}`)
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}

	g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "direct:d-2", SourceKind: "direct", ExternalID: "d-2", Repo: "org/r",
		PayloadJSON: `{"thread_id":"d-2","instruction":"Add work.txt","base_branch":"main"}`,
	})
	if len(forge.bases) != 1 || forge.bases[0] != "integration" {
		t.Fatalf("PR bases = %v; want [integration]", forge.bases)
	}
}
