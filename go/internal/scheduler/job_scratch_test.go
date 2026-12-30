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

// seedScratchRepo is seedRepo with an extra committed file, for a repository
// whose .gitignore takes a stance on the job's scratch (CIT-694).
func seedScratchRepo(t *testing.T, fleetJSON, gitignore string) (root, bare string) {
	t.Helper()
	root = t.TempDir()
	bare = filepath.Join(root, "org", "r.git")
	seed := filepath.Join(root, "seed")
	if err := os.MkdirAll(seed, 0o755); err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(filepath.Join(seed, ".fleet.json"), []byte(fleetJSON), 0o644)
	if gitignore != "" {
		_ = os.WriteFile(filepath.Join(seed, ".gitignore"), []byte(gitignore), 0o644)
	}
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

// scratchJob runs a bead job whose agent writes the given files and does
// nothing else to the checkout. It returns the outcome, what the forge was
// asked for, every ref the forge holds and the tree of the job's branch.
func scratchJob(t *testing.T, fleet, gitignore string, files map[string]string) (ExecutionOutcome, *fakePublishForge, string, string) {
	t.Helper()
	root, bare := seedScratchRepo(t, fleet, gitignore)
	pub := &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}
	d := &ciDriver{files: map[string]map[string]string{"": files}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: pub, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add a summary command","description":"Add it."}`,
	})
	refs, _ := exec.Command("git", "-C", bare, "for-each-ref", "--format=%(refname)").Output()
	tree, _ := exec.Command("git", "-C", bare, "ls-tree", "-r", "--name-only", "vapula/r-1").Output()
	return out, pub, string(refs), string(tree)
}

// stageJobChanges stages a checkout's changes except the paths under a job
// scratch root, whatever the repository's .gitignore says, and takes out what
// an earlier attempt left staged (CIT-694).
func TestStageJobChangesNeverStagesTheScratchRoots(t *testing.T) {
	dir := t.TempDir()
	gitIn(t, dir, "init", "-q", "-b", "main")
	if err := os.WriteFile(filepath.Join(dir, "base.txt"), []byte("base\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	gitIn(t, dir, "add", ".")
	gitIn(t, dir, "commit", "-q", "-m", "init")
	// The job start writes the excludes, and the repository's .gitignore
	// re-includes both roots with negations, which outrank info/exclude.
	if err := excludeJobScratch(dir); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, ".gitignore"), []byte("!.scratch\n!.fleet-evidence\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	for name, body := range map[string]string{
		"work.txt":                    "x\n",
		"sub/work2.txt":               "y\n",
		".scratch/x":                  "run config\n",
		".fleet-evidence/tried-it.md": "## Tried it\nnothing\n",
	} {
		if err := os.MkdirAll(filepath.Dir(filepath.Join(dir, name)), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, name), []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	// A bare add -A stages the scratch: this is how the leak happened.
	gitIn(t, dir, "add", "-A")
	if staged := gitIn(t, dir, "diff", "--cached", "--name-only"); !strings.Contains(staged, ".scratch/x") {
		t.Fatalf("setup: a bare add staged %q; want .scratch/x too", staged)
	}
	if out, err := stageJobChanges(context.Background(), dir, ""); err != nil {
		t.Fatalf("stageJobChanges: %v %s", err, out)
	}
	staged := gitIn(t, dir, "diff", "--cached", "--name-only")
	for _, want := range []string{"work.txt", "sub/work2.txt"} {
		if !strings.Contains(staged, want) {
			t.Fatalf("staged = %q; want %s too", staged, want)
		}
	}
	for _, no := range []string{".scratch", ".fleet-evidence"} {
		if strings.Contains(staged, no) {
			t.Fatalf("staged = %q; want nothing under %s/", staged, no)
		}
	}
	// The files stay on disk for the agent.
	for _, name := range []string{".scratch/x", ".fleet-evidence/tried-it.md"} {
		if _, err := os.Stat(filepath.Join(dir, filepath.FromSlash(name))); err != nil {
			t.Fatalf("%s left the checkout: %v", name, err)
		}
	}
}

// collectChangedFiles reads status through the scratch pathspecs, so a
// negation in the repository's .gitignore cannot make a scratch-only write
// look like dirty work: raw git status reports it (info/exclude loses to
// .gitignore), which would run verify and cleanTree — deleting the agent's
// notes — on a turn that changed nothing publishable (CIT-694).
func TestCollectChangedFilesIgnoresScratchWhateverTheGitignoreSays(t *testing.T) {
	dir := t.TempDir()
	gitIn(t, dir, "init", "-q", "-b", "main")
	for name, body := range map[string]string{
		"base.txt":   "base\n",
		".gitignore": "!.scratch\n",
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	gitIn(t, dir, "add", ".")
	gitIn(t, dir, "commit", "-q", "-m", "init")
	// The job's checkout tracks origin/main; collectChangedFiles counts the
	// branch against it.
	gitIn(t, dir, "update-ref", "refs/remotes/origin/main", "HEAD")
	// The job start writes the excludes; the committed negation above
	// outranks them, so .scratch is untracked and not ignored.
	if err := excludeJobScratch(dir); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dir, ".scratch"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, ".scratch", "x"), []byte("run config\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	hasDirty, hasCommits, changed, err := collectChangedFiles(context.Background(), dir, "", "main")
	if err != nil {
		t.Fatalf("collectChangedFiles: %v", err)
	}
	if hasDirty || hasCommits || len(changed) != 0 {
		t.Fatalf("a scratch-only write read as work: hasDirty=%v hasCommits=%v changed=%v", hasDirty, hasCommits, changed)
	}
}

// A job whose only change is its own scratch opens no PR and commits nothing
// (CIT-694 / CIT-695: the hands-on job for orchestrator-370 opened
// yalt/orchestrator PR 166 whose only change was 269 files under .scratch/,
// and the branch was push-mirrored to GitHub before it was deleted).
func TestAJobThatOnlyWroteScratchOpensNoPRAndCommitsNothing(t *testing.T) {
	out, forge, refs, tree := scratchJob(t,
		`{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`, "",
		map[string]string{".scratch/x": "run config\n", ".scratch/runs/seed.json": "{}\n"})
	if out.FinalState != store.WorkStateFailed || out.ErrorKind != "no_changes" || out.PRNumber != 0 {
		t.Fatalf("outcome = %+v; want failed no_changes with no PR", out)
	}
	if !strings.Contains(out.ErrorDetail, "its own scratch (.scratch/)") {
		t.Fatalf("outcome detail = %q; want it to name the job scratch", out.ErrorDetail)
	}
	if len(forge.prTitles) != 0 || len(forge.prBodies) != 0 {
		t.Fatalf("PRs opened = %v; want none", forge.prTitles)
	}
	if strings.Contains(refs, "vapula/r-1") || strings.Contains(tree, ".scratch") {
		t.Fatalf("forge refs = %q, branch tree = %q; want nothing but main", refs, tree)
	}
}

// A .gitignore that re-includes the scratch with a negation outranks the
// job's info/exclude entry, so the commit step's own staging is what keeps
// it out — and a run that ends in scratch still commits nothing (CIT-694).
func TestScratchOnlyWithVerifyCommitsNothingWhateverTheGitignoreSays(t *testing.T) {
	out, forge, refs, tree := scratchJob(t,
		`{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`,
		"!.scratch\n",
		map[string]string{".scratch/x": "run config\n"})
	if out.FinalState != store.WorkStateFailed || out.ErrorKind != "no_changes" || out.PRNumber != 0 {
		t.Fatalf("outcome = %+v; want failed no_changes with no PR", out)
	}
	if len(forge.prTitles) != 0 || len(forge.prBodies) != 0 {
		t.Fatalf("PRs opened = %v; want none", forge.prTitles)
	}
	if strings.Contains(refs, "vapula/r-1") || strings.Contains(tree, ".scratch") {
		t.Fatalf("forge refs = %q, branch tree = %q; want nothing but main", refs, tree)
	}
}

// Real work still publishes when the repository's .gitignore re-includes the
// scratch: the PR carries the work and not one file under the roots.
func TestRealWorkPublishesAndScratchStaysOutWhateverTheGitignoreSays(t *testing.T) {
	out, forge, refs, tree := scratchJob(t,
		`{"git_authority": {"merge": "agent", "default_branch": "main"}}`,
		"!.scratch\n",
		map[string]string{"work.txt": "x\n", ".scratch/x": "run config\n", ".scratch/deep/y": "z\n"})
	if out.FinalState != store.WorkStateDone || out.Phase != "pr_opened" {
		t.Fatalf("outcome = %+v; want done pr_opened (no verify command: left for the owner)", out)
	}
	if len(forge.prTitles) != 1 {
		t.Fatalf("PRs opened = %v; want one", forge.prTitles)
	}
	if !strings.Contains(refs, "refs/heads/vapula/r-1") {
		t.Fatalf("forge refs = %q; want the job's branch pushed", refs)
	}
	if !strings.Contains(tree, "work.txt") || strings.Contains(tree, ".scratch") {
		t.Fatalf("published files = %q; want work.txt without the scratch", tree)
	}
}
