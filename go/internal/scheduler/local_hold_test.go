package scheduler

import (
	"context"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// frontierAuthor resolves every agent to a frontier provider that needs no
// broker grant, so a test job is a frontier job and its PR may merge without
// a frontier review (local_hold.go).
func frontierAuthor(id string) harnesses.AgentEngine {
	return harnesses.AgentEngine{AgentID: id, Name: id, Runtime: "opencode", Provider: "antigravity", Model: "gemini-test"}
}

// localJob makes the fixture's job one the local model runs.
func (f *restartFixture) localJob(t *testing.T) {
	t.Helper()
	f.js.Provider, f.js.Runtime = "local", "opencode"
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}
}

// labelForge records the labels put on PRs.
type labelForge struct {
	*commentForge
	labels []string
}

func (f *labelForge) LabelPR(_ context.Context, owner, repo string, number int, label string) error {
	f.labels = append(f.labels, label)
	return nil
}

func newHoldFixture(t *testing.T, d *reviewDriver) (*restartFixture, *labelForge) {
	t.Helper()
	f, cf := newReviewFixture(t, "agent", d)
	lf := &labelForge{commentForge: cf}
	f.g.Forge = lf
	f.localJob(t)
	return f, lf
}

// A local-model job in a repo whose git authority lets Vapula merge opens a
// PR that stays open with the review label; its own local review does not
// unlock the merge (vap-vvgh).
func TestALocalModelsPRIsHeldForReview(t *testing.T) {
	d := &reviewDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}, verdicts: map[string]string{"review1": approve}}
	f, lf := newHoldFixture(t, d)
	f.restart(t)
	got := f.state(t)
	if got.State != store.WorkStateDone || got.Phase != store.PhasePROpened || got.ErrorKind != store.ErrorKindHeldForReview {
		t.Fatalf("item = %s/%s/%s %s; want done/pr_opened held for review", got.State, got.Phase, got.ErrorKind, got.ErrorDetail)
	}
	if len(f.forge.mergeReqs) != 0 {
		t.Fatalf("merges = %+v; want none", f.forge.mergeReqs)
	}
	if len(lf.labels) != 1 || lf.labels[0] != DefaultHeldReviewLabel {
		t.Fatalf("labels = %q; want %q", lf.labels, DefaultHeldReviewLabel)
	}
	if d.runNames() != "work,review1" {
		t.Fatalf("runs = %s; the PR is still reviewed before it is held", d.runNames())
	}
}

// The label comes from settings, and an empty one puts none on the PR.
func TestTheHeldLabelComesFromSettings(t *testing.T) {
	d := &reviewDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}, verdicts: map[string]string{"review1": approve}}
	f, lf := newHoldFixture(t, d)
	f.g.HeldReviewLabel = func() string { return "needs:owner-review" }
	f.restart(t)
	if len(lf.labels) != 1 || lf.labels[0] != "needs:owner-review" {
		t.Fatalf("labels = %q", lf.labels)
	}
}

// A repo with an integration branch, where Vapula merges by default, holds a
// local PR too.
func TestALocalPRIntoTheIntegrationBranchIsHeld(t *testing.T) {
	auth := mergeAuthority(adapters.GitAuthority{DefaultBranch: "main"}, "dev", "dev")
	if !canAutoMerge(auth) {
		t.Fatal("the integration branch should auto-merge for a frontier job")
	}
	js := &jobState{Provider: "local"}
	if localHoldReason(js) == "" {
		t.Fatal("a local job's PR is not held")
	}
}

// A frontier reviewer's approval lets a local job's PR merge in the job; a
// local reviewer's does not.
func TestAFrontierApprovalMergesALocalPR(t *testing.T) {
	for _, tc := range []struct {
		reviewer string
		merged   bool
	}{{"antigravity", true}, {"local", false}, {"", false}} {
		js := &jobState{Provider: "local", Review: &reviewState{Approved: "abc", Provider: tc.reviewer}}
		if got := localHoldReason(js) == ""; got != tc.merged {
			t.Fatalf("reviewer %q: may merge = %v; want %v", tc.reviewer, got, tc.merged)
		}
	}
	if localHoldReason(&jobState{Provider: "claude"}) != "" {
		t.Fatal("a frontier job's PR is held")
	}
	d := &reviewDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}, verdicts: map[string]string{"review1": approve}}
	f, lf := newHoldFixture(t, d)
	f.g.ReviewAgent = func(string) string { return "nova" }
	f.g.ResolveAgent = frontierAuthor
	f.restart(t)
	if got := f.state(t); got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want merged after the frontier review", got.State, got.Phase, got.ErrorDetail)
	}
	if len(lf.labels) != 0 {
		t.Fatalf("labels = %q; want none on a merged PR", lf.labels)
	}
}

// The bead's test: a held local PR waits while no frontier agent has usage;
// once one does, the job runs again on it, on the same branch, reviews the
// local model's work and merges the PR (vap-vvgh).
func TestAFrontierRecoveryReviewsAndMergesAHeldPR(t *testing.T) {
	d := &reviewDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}},
		verdicts: map[string]string{"review1": approve}}
	f, lf := newHoldFixture(t, d)
	f.restart(t)
	if got := f.state(t); got.ErrorKind != store.ErrorKindHeldForReview {
		t.Fatalf("item = %s/%s/%s; want held", got.State, got.Phase, got.ErrorKind)
	}

	frontier := ""
	f.g.ResolveAgent = frontierAuthor
	sched := &Scheduler{OwnerID: "vapulad", Store: f.st, Executor: f.g, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute,
		HeldReviewAgent: func() string { return frontier }}
	ctx := context.Background()

	// No frontier agent has usage: nothing moves.
	if n, err := sched.ReviewHeldPRs(ctx); n != 0 || err != nil {
		t.Fatalf("ReviewHeldPRs = %d, %v; want nothing while frontier usage is out", n, err)
	}
	if got := f.state(t); got.State != store.WorkStateDone || got.ErrorKind != store.ErrorKindHeldForReview {
		t.Fatalf("item = %s/%s; want still held", got.State, got.ErrorKind)
	}

	// Frontier usage is back.
	frontier = "nova"
	if n, err := sched.ReviewHeldPRs(ctx); n != 1 || err != nil {
		t.Fatalf("ReviewHeldPRs = %d, %v; want the held PR queued", n, err)
	}
	if got := f.state(t); got.State != store.WorkStateQueued || got.AgentID != "nova" || got.Phase != store.PhaseFrontierReview {
		t.Fatalf("item = %s/%s on %s; want queued for nova's review", got.State, got.Phase, got.AgentID)
	}
	d.verdicts["review1"] = approve
	if _, err := sched.Tick(ctx, 1); err != nil {
		t.Fatal(err)
	}
	sched.Wait()
	got := f.state(t)
	if got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s/%s %s; want merged after the frontier review", got.State, got.Phase, got.ErrorKind, got.ErrorDetail)
	}
	if len(f.forge.mergeReqs) != 1 {
		t.Fatalf("merges = %d; want 1", len(f.forge.mergeReqs))
	}
	last := d.runs[len(d.runs)-2] // the frontier run, before its own review
	if last.RunName != "" || !strings.Contains(last.Prompt, "held for a frontier review") || !strings.Contains(last.Prompt, continuedBranchNote[2:40]) {
		t.Fatalf("frontier run prompt = %q; want the review instruction on the continued branch", last.Prompt)
	}
	if len(lf.labels) != 1 {
		t.Fatalf("labels = %q; want the one from the hold", lf.labels)
	}
	// A merged PR is never queued again.
	if n, _ := sched.ReviewHeldPRs(ctx); n != 0 {
		t.Fatalf("ReviewHeldPRs after the merge = %d", n)
	}
}

// A held job gets maxFrontierReviews frontier runs; then it waits for the
// owner.
func TestAHeldPRGetsAtMostTwoFrontierRuns(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(t.TempDir() + "/s.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	now := time.Now()
	item := store.WorkItem{ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r", AgentID: "local",
		PayloadJSON: `{"title":"t","frontier_reviews":2}`}
	if err := st.EnqueueWorkItem(ctx, item, now); err != nil {
		t.Fatal(err)
	}
	_ = st.SetWorkItemPR(ctx, item.ID, 7, "u", now)
	_, _ = st.TransitionWorkItem(ctx, item.ID, store.WorkStateDone, store.PhasePROpened, store.ErrorKindHeldForReview, "held", now)
	sched := &Scheduler{Store: st, HeldReviewAgent: func() string { return "nova" }}
	if n, err := sched.ReviewHeldPRs(ctx); n != 0 || err != nil {
		t.Fatalf("ReviewHeldPRs = %d, %v; want none past the limit", n, err)
	}
}
