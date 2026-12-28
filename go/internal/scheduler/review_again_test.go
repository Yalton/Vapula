package scheduler

import (
	"context"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// Review again (vap-iu4c): after a review that did not finish, the owner's
// Review again runs only the review on the PR as it stands, with no agent
// run, and the approved PR merges.
func TestReviewAgainRunsOnlyTheReview(t *testing.T) {
	d := &reviewDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}},
		verdicts: map[string]string{"review1": approve}, outcome: harnesses.OutcomeUsageLimit}
	f, rf := newReviewFixture(t, "agent", d)
	f.restart(t)
	got := f.state(t)
	if got.State != store.WorkStateNeedsOwner || got.Phase != PhaseReviewFailed {
		t.Fatalf("first run = %s/%s %s; want the review failed with the PR open", got.State, got.Phase, got.ErrorDetail)
	}
	headBefore := f.publishedHead(t)
	d.outcome = "" // the reviewer has usage again

	ctx := context.Background()
	queued, err := f.st.RequeueWorkItemForReview(ctx, "", f.item.Repo, f.item.ExternalID, time.Now())
	if err != nil || !queued { // only an item with its PR recorded is queued
		t.Fatalf("RequeueWorkItemForReview = %v, %v", queued, err)
	}
	item, ok, err := f.st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 1}, time.Minute, time.Now())
	if err != nil || !ok {
		t.Fatalf("claim: %v %v", ok, err)
	}
	if !itemReviewOnly(item) {
		t.Fatalf("claimed item is not review only: %s", item.PayloadJSON)
	}
	f.g.ResolveAgent = frontierAuthor
	before := len(d.runs)
	out := f.g.ExecuteWorkItem(ctx, item)
	if out.Cleanup != nil {
		out.Cleanup()
	}
	if out.FinalState != store.WorkStateDone || out.Phase != "merged" {
		t.Fatalf("review again = %s/%s %s; want merged", out.FinalState, out.Phase, out.ErrorDetail)
	}
	if len(d.runs) != before+1 || d.runs[before].RunName != "review1" {
		t.Fatalf("runs = %s, %d before review again; want only one review run after it", d.runNames(), before)
	}
	if out.PRURL == "" {
		t.Fatal("the outcome lost the PR's URL")
	}
	if head := f.publishedHead(t); head != headBefore {
		t.Fatalf("the PR branch moved from %s to %s; review again must review it as it stands", headBefore, head)
	}
	if len(rf.comments) == 0 || !strings.Contains(rf.comments[len(rf.comments)-1], "approved") {
		t.Fatalf("comments = %q", rf.comments)
	}
}

// A work item queued without Review again is an ordinary run.
func TestAnOrdinaryItemIsNotReviewOnly(t *testing.T) {
	for _, item := range []*store.WorkItem{
		nil,
		{PRNumber: 3, PayloadJSON: `{"thread_id":"d-1"}`},
		{PRNumber: 0, PayloadJSON: `{"review_only":true}`},
		{PRNumber: 3, PayloadJSON: `not json`},
	} {
		if itemReviewOnly(item) {
			t.Fatalf("%+v is review only", item)
		}
	}
	if !itemReviewOnly(&store.WorkItem{PRNumber: 3, PayloadJSON: `{"review_only":true}`}) {
		t.Fatal("a review-only item with a PR is not review only")
	}
}

// publishedHead is the commit the job's branch points at on the forge.
func (f *restartFixture) publishedHead(t *testing.T) string {
	t.Helper()
	out, err := exec.Command("git", "-C", filepath.Join(f.forgeRoot, "org", "r.git"), "rev-parse", "vapula/r-1").CombinedOutput()
	if err != nil {
		t.Fatalf("rev-parse: %s", out)
	}
	return strings.TrimSpace(string(out))
}
