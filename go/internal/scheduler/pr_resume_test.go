package scheduler

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// restartAfterPROpened saves a job that had opened PR #5 when vapulad stopped.
func restartAfterPROpened(t *testing.T, forgePR adapters.PullRequest) (*restartFixture, *turnDriver) {
	t.Helper()
	d := &turnDriver{}
	f := newRestartFixture(t, "true", d)
	_ = os.WriteFile(filepath.Join(f.repo(), "work.txt"), []byte("x\n"), 0o644)
	f.forge.prs = map[int]adapters.PullRequest{5: forgePR}
	f.js.Stage = stagePublish
	f.js.Verify.State = verifyPassed
	f.js.Verify.PR = &adapters.PullRequest{Number: 5, URL: "https://forge/pulls/5"}
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}
	f.restart(t)
	return f, d
}

// The PR was merged before vapulad stopped: the job ends merged, with no
// second PR, no push and no second merge.
func TestRestartAfterTheMergeOpensNoSecondPR(t *testing.T) {
	f, d := restartAfterPROpened(t, adapters.PullRequest{State: "closed", Merged: true})
	if len(d.prompts) != 0 || len(f.forge.prTitles) != 0 || len(f.forge.mergeReqs) != 0 {
		t.Fatalf("prompts %q, PRs opened %v, merges %v; want none", d.prompts, f.forge.prTitles, f.forge.mergeReqs)
	}
	if strings.Contains(f.publishedFiles(), "work.txt") {
		t.Fatalf("branch pushed again: %q", f.publishedFiles())
	}
	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s; want done/merged", got.State, got.Phase)
	}
}

// The PR is still open: the job carries on with that PR (here the repo
// leaves merging to the owner) and opens no other.
func TestRestartWithThePROpenCarriesOnWithThatPR(t *testing.T) {
	f, _ := restartAfterPROpened(t, adapters.PullRequest{State: "open", HeadSHA: "abc"})
	if len(f.forge.prTitles) != 0 {
		t.Fatalf("PRs opened %v; want none", f.forge.prTitles)
	}
	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != store.PhasePROpened {
		t.Fatalf("item = %s/%s; want done/pr_opened", got.State, got.Phase)
	}
}

// The owner closed the PR while vapulad was down: the job goes to the owner.
func TestRestartWithThePRClosedGoesToTheOwner(t *testing.T) {
	f, _ := restartAfterPROpened(t, adapters.PullRequest{State: "closed"})
	if got := f.state(t); got.State != store.WorkStateNeedsOwner || got.Phase != "pr_closed" {
		t.Fatalf("item = %s/%s; want needs_owner/pr_closed", got.State, got.Phase)
	}
}

// A merge whose reply was lost (timeout, proxy error) but which went through
// counts as merged.
func TestMergeWithALostReplyCountsWhenThePRIsMerged(t *testing.T) {
	repoDir := t.TempDir()
	_ = os.WriteFile(filepath.Join(repoDir, ".fleet.json"), []byte(`{"git_authority":{"merge":"agent","default_branch":"main"}}`), 0o644)
	forge := &fakePublishForge{
		mergeErrors: []error{context.DeadlineExceeded},
		prs:         map[int]adapters.PullRequest{7: {State: "closed", Merged: true}},
	}
	g := GitPipelineExecutor{Forge: forge, CIPollInterval: time.Millisecond, CIWaitTimeout: time.Second}
	out := g.publishAndMergePR(context.Background(), &store.WorkItem{ExternalID: "b-1", Repo: "o/r"},
		repoDir, "", "o", "r", "vapula/b-1", "main", loadGitAuthority(repoDir), adapters.PullRequest{Number: 7, URL: "u", HeadSHA: "abc"}, nil, nil, nil, nil, "")
	if out.FinalState != store.WorkStateDone || out.Phase != "merged" || len(forge.mergeReqs) != 1 {
		t.Fatalf("outcome = %+v after %d merge calls; want merged after one", out, len(forge.mergeReqs))
	}
}
