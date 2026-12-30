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
	f.g.Store = f.st // as vapulad runs it: attempts and the flag are recorded
	before := len(d.runs)
	out := f.g.ExecuteWorkItem(ctx, item)
	if out.Cleanup != nil {
		out.Cleanup(out.FinalState)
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
	// The flag is spent: a message or a hand-off now runs the agent.
	if w, _, _ := f.st.WorkItemByID(ctx, f.item.ID); strings.Contains(w.PayloadJSON, store.ReviewOnlyKey) {
		t.Fatalf("payload still review only: %s", w.PayloadJSON)
	}
}

// A Review again run resolves a runtime of its own (for a repair turn), but
// the review goes by the PR's writer, taken from the job's last run: with
// Claude signed out the fresh resolution lands on Codex, and Codex must
// still review the work Claude wrote (vap-iu4c with vap-m8ue).
func TestReviewAgainSkipsTheWriterNotTheFreshAuthor(t *testing.T) {
	nova := harnesses.AgentEngine{AgentID: "nova", Name: "Nova", Runtime: "auto", Provider: "frontier",
		Models: map[string]string{"claude": "opus", "codex": "gpt-x"}, FallbackModel: "deep"}
	g := GitPipelineExecutor{ReviewBroker: &fakeGrants{}, DefaultModel: "deep",
		ResolveAgent: func(string) harnesses.AgentEngine { return nova }}
	for _, c := range []struct {
		writerProv, writerModel, want string
	}{
		{"claude", "opus", "codex/gpt-x"},
		{"", "", "claude/opus"}, // no writer recorded: this run's codex wrote it
	} {
		run := &jobRun{item: &store.WorkItem{AgentID: "nova"}, vs: &verifySession{}, dir: t.TempDir(),
			js: &jobState{Engine: nova, Provider: "codex", Model: "gpt-x", WriterProvider: c.writerProv, WriterModel: c.writerModel}}
		rs := &reviewState{Reviewer: "nova"}
		if _, _, err := g.reviewerSpec(run, rs); err != nil {
			t.Fatal(err)
		}
		if got := rs.Provider + "/" + rs.Model; got != c.want {
			t.Errorf("writer %q: reviewer runs on %s, want %s", c.writerProv, got, c.want)
		}
	}
	// After a repair turn of this run, neither the writer nor the repairer reviews.
	run := &jobRun{item: &store.WorkItem{AgentID: "nova"}, vs: &verifySession{}, dir: t.TempDir(),
		js: &jobState{Engine: nova, Provider: "codex", Model: "gpt-x", WriterProvider: "claude", WriterModel: "opus", CIRounds: 1}}
	rs := &reviewState{Reviewer: "nova"}
	if _, _, err := g.reviewerSpec(run, rs); err != nil {
		t.Fatal(err)
	}
	if got := rs.Provider + "/" + rs.Model; got != "local/deep" {
		t.Errorf("after a repair: reviewer runs on %s, want local/deep", got)
	}
	// A local writer's PR stays held although this run resolved a frontier.
	if localHoldReason(&jobState{Provider: "codex", WriterProvider: "local"}) == "" {
		t.Fatal("a local writer's PR is not held")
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

// A job whose PR waits for the owner says so on its page; a finished one
// with its PR says "pr" (shown as done).
func TestAPRWaitingForTheOwnerSaysSo(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	g := GitPipelineExecutor{Store: st}
	for _, c := range []struct {
		out  ExecutionOutcome
		want string
	}{
		{ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: PhaseReviewFailed, PRNumber: 7}, store.WorkStateNeedsOwner},
		{ExecutionOutcome{FinalState: store.WorkStateDone, Phase: store.PhasePROpened, PRNumber: 7}, "pr"},
	} {
		if err := st.CreateThread(ctx, store.Thread{ID: "d-1", Kind: "direct", Contact: "nova", Repo: "org/r", State: "running"}); err != nil {
			t.Fatal(err)
		}
		g.finish(ctx, &store.WorkItem{ID: "w-1", SourceKind: "direct", PayloadJSON: `{"thread_id":"d-1"}`}, c.out)
		if th, _ := st.GetThread(ctx, "d-1"); th == nil || th.State != c.want || th.PRNumber != 7 {
			t.Fatalf("%s/%s: thread %+v, want state %s", c.out.FinalState, c.out.Phase, th, c.want)
		}
		_ = st.DeleteThread(ctx, "d-1")
	}
}
