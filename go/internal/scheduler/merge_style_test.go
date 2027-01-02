package scheduler

import (
	"context"
	"os/exec"
	"path/filepath"
	"runtime"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

type ffForge struct{ *commentForge }

func (ffForge) MergeStyle(context.Context, string, string) (string, error) {
	return adapters.FastForwardOnly, nil
}

// landOnMain puts another pull request's commit on the fixture's main.
func landOnMain(t *testing.T, f *restartFixture) {
	dir := t.TempDir()
	git(t, dir, "clone", "-q", filepath.Join(f.forgeRoot, "org", "r.git"), ".")
	write(t, dir, "other.txt", "x\n")
	git(t, dir, "add", "-A")
	git(t, dir, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "other")
	git(t, dir, "push", "-q", "origin", "main")
}

// An approval stands after a rebase without conflicts onto a newer base: the
// rebased head is checked by CI again and merged without a second review
// (merge_style.go).
func TestAnApprovalStandsAfterAFastForwardRebase(t *testing.T) {
	d := &reviewDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}, verdicts: map[string]string{"review1": approve}}
	f, rf := newReviewFixture(t, "agent", d)
	f.g.Forge = ffForge{rf}
	rf.onPoll = func(string) {
		if len(rf.polled) != 1 {
			return
		}
		landOnMain(t, f)
	}
	f.restart(t)

	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want done/merged", got.State, got.Phase, got.ErrorDetail)
	}
	if d.runNames() != "work,review1" {
		t.Fatalf("runs = %s; want the work and one review", d.runNames())
	}
	head, err := exec.Command("git", "-C", filepath.Join(f.forgeRoot, "org", "r.git"), "rev-parse", "vapula/r-1").Output()
	if err != nil {
		t.Fatal(err)
	}
	req := f.forge.mergeReqs[len(f.forge.mergeReqs)-1]
	last := rf.polled[len(rf.polled)-1]
	if req.HeadSHA != last || last == rf.polled[0] || len(f.forge.mergeReqs) != 1 ||
		req.HeadSHA+"\n" != string(head) || req.Method != adapters.FastForwardOnly {
		t.Fatalf("polled %v, merge %+v, branch %s; want CI on the rebased head and that head fast-forwarded", rf.polled, req, head)
	}
}

// A merge conflict on a repository with merge commits rebases and pushes from
// the job's one-branch clone, which keeps no record of the branch on the
// forge: the push names the head it replaces (vap-7p0v3).
func TestARebaseAfterAMergeConflictPushes(t *testing.T) {
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}
	f, cf := newCIFixture(t, d, adapters.CISuccess)
	f.forge.mergeErrors = []error{&adapters.StatusError{Code: 409, Body: "merge conflict"}}
	cf.onPoll = func(string) {
		if len(cf.polled) == 1 {
			landOnMain(t, f)
		}
	}
	f.restart(t)

	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want done/merged", got.State, got.Phase, got.ErrorDetail)
	}
	if reqs := f.forge.mergeReqs; len(reqs) != 2 || reqs[0].HeadSHA == reqs[1].HeadSHA || reqs[1].Method != adapters.MergeCommit {
		t.Fatalf("merge calls %+v; want a second one with the rebased head", reqs)
	}
}

// Every deploy restarts vapulad: one killed between the rebase's push and the
// merge carries on from the rebased head, with the approval it had.
func TestARestartAfterAFastForwardRebaseKeepsTheApproval(t *testing.T) {
	d := &reviewDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}, verdicts: map[string]string{"review1": approve, "review2": approve}}
	f, rf := newReviewFixture(t, "agent", d)
	f.g.Forge = ffForge{rf}
	killed := false
	rf.onPoll = func(sha string) {
		switch {
		case len(rf.polled) == 1:
			landOnMain(t, f)
		case !killed && sha != rf.polled[0]:
			killed = true
			runtime.Goexit()
		}
	}
	f.restart(t) // ends at the first CI poll of the rebased head
	if got := f.state(t); got.State == store.WorkStateDone || !killed {
		t.Fatalf("item = %s/%s; want a job stopped after its rebase", got.State, got.Phase)
	}
	f.restart(t)

	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want done/merged", got.State, got.Phase, got.ErrorDetail)
	}
	if d.runNames() != "work,review1" {
		t.Fatalf("runs = %s; want no second review", d.runNames())
	}
	if reqs := f.forge.mergeReqs; len(reqs) != 1 || reqs[0].HeadSHA != rf.polled[len(rf.polled)-1] || reqs[0].HeadSHA == rf.polled[0] {
		t.Fatalf("polled %v, merge calls %+v; want the rebased head merged", rf.polled, reqs)
	}
}

// A vapulad killed during a rebase leaves files its verify command changed, or
// one killed after the push never saved the head it pushed. The next rebase
// gets past both, and still refuses to replace a commit the job did not make.
func TestARebaseAfterAKilledOneCarriesOn(t *testing.T) {
	ctx := context.Background()
	dir := archConflictRepo(t, "notes\n")
	stale := git(t, dir, "rev-parse", "HEAD")
	rebase := func() error {
		_, err := GitPipelineExecutor{}.rebaseAndReverify(ctx, dir, "", "job", "main", stale, &fakeArcChecks{repoDir: dir})
		return err
	}
	onMain := func(name string) {
		other := t.TempDir()
		git(t, other, "clone", "-q", git(t, dir, "remote", "get-url", "origin"), ".")
		write(t, other, name, "x\n")
		git(t, other, "add", "-A")
		git(t, other, "commit", "-q", "-m", name)
		git(t, other, "push", "-q", "origin", "HEAD:main")
	}
	write(t, dir, "src/job.go", "package changed_by_verify\n")
	if err := rebase(); err != nil {
		t.Fatalf("over a changed file: %v", err)
	}
	onMain("second.txt")
	if err := rebase(); err != nil { // stale is no longer what the forge has
		t.Fatalf("with an unsaved pushed head: %v", err)
	}

	other := t.TempDir()
	git(t, other, "clone", "-q", "--branch", "job", git(t, dir, "remote", "get-url", "origin"), ".")
	write(t, other, "theirs.txt", "x\n")
	git(t, other, "add", "-A")
	git(t, other, "commit", "-q", "-m", "somebody else")
	git(t, other, "push", "-q", "origin", "job")
	onMain("third.txt")
	if err := rebase(); err == nil || git(t, other, "ls-remote", "origin", "refs/heads/job")[:40] != git(t, other, "rev-parse", "HEAD") {
		t.Fatalf("err = %v; want the push refused and their commit kept", err)
	}
}
