package server

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// Review again (vap-iu4c) queues a stopped job with an open PR to review the
// PR only; a job with no PR is refused, and Retry afterwards reruns the whole
// job again.
func TestReviewAgainQueuesOnlyTheReview(t *testing.T) {
	_, ts, st := newTestServer(t)
	ctx := context.Background()
	now := time.Now()
	for _, c := range []struct {
		id    string
		pr    int
		phase string
	}{{"d-review", 7, "review_failed"}, {"d-nopr", 0, "review_failed"}, {"d-redwip", 8, "verify_failed_pr_open"},
		{"d-repairdied", 9, "review_repair_failed"}} {
		// A job that ends with its PR open says "pr" on its thread, whatever
		// its work item says (GitPipelineExecutor.finish).
		if err := st.CreateThread(ctx, store.Thread{ID: c.id, Kind: "direct", Contact: "local", Repo: "yalt/x",
			State: "pr", PRNumber: c.pr}); err != nil {
			t.Fatal(err)
		}
		item := store.WorkItem{ID: "direct:" + c.id, SourceKind: "direct", Repo: "yalt/x", ExternalID: c.id,
			AgentID: "local", PayloadJSON: `{"thread_id":"` + c.id + `"}`}
		if err := st.EnqueueWorkItem(ctx, item, now); err != nil {
			t.Fatal(err)
		}
		if c.pr > 0 {
			if err := st.SetWorkItemPR(ctx, item.ID, c.pr, "https://forge.invalid/yalt/x/pulls/7", now); err != nil {
				t.Fatal(err)
			}
		}
		if _, err := st.TransitionWorkItem(ctx, item.ID, store.WorkStateNeedsOwner, c.phase, c.phase, "stopped for the owner", now); err != nil {
			t.Fatal(err)
		}
	}
	post := func(id, action string) int {
		req, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/threads/"+id+"/"+action, strings.NewReader("{}"))
		req.Header.Set("Content-Type", "application/json")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}
	item := func(id string) store.WorkItem {
		w, ok, err := st.WorkItemByID(ctx, "direct:"+id)
		if err != nil || !ok {
			t.Fatalf("work item %s: %v %v", id, ok, err)
		}
		return w
	}

	if code := post("d-nopr", "review-again"); code != http.StatusConflict {
		t.Fatalf("review again with no PR = %d, want 409", code)
	}
	if w := item("d-nopr"); w.State != store.WorkStateNeedsOwner {
		t.Fatalf("job with no PR was queued: %s", w.State)
	}

	// A PR left open with failing checks must not skip them.
	if code := post("d-redwip", "review-again"); code != http.StatusConflict {
		t.Fatalf("review again on a verify-failed PR = %d, want 409", code)
	}
	if w := item("d-redwip"); w.State != store.WorkStateNeedsOwner {
		t.Fatalf("verify-failed PR job was queued: %s", w.State)
	}
	offered := func(id string) bool {
		resp, err := http.Get(ts.URL + "/api/threads/" + id)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		on, _ := out["review_again"].(bool)
		return on
	}
	if !offered("d-review") || offered("d-redwip") || offered("d-nopr") {
		t.Fatalf("offered: review %v, verify-failed %v, no PR %v", offered("d-review"), offered("d-redwip"), offered("d-nopr"))
	}

	// A review repair round that did not finish pushed nothing: its PR is
	// reviewed again, and a new repair round follows (vap-tc5d).
	if !offered("d-repairdied") {
		t.Fatal("Review again is not offered after a review repair round died")
	}
	if code := post("d-repairdied", "review-again"); code != http.StatusOK {
		t.Fatalf("review again after a dead repair round = %d, want 200", code)
	}
	if w := item("d-repairdied"); w.State != store.WorkStateQueued || w.Phase != store.PhaseReviewAgain {
		t.Fatalf("after review again on a dead repair: state %s phase %s", w.State, w.Phase)
	}

	if code := post("d-review", "review-again"); code != http.StatusOK {
		t.Fatalf("review again = %d, want 200", code)
	}
	w := item("d-review")
	if w.State != store.WorkStateQueued || w.Phase != store.PhaseReviewAgain || !strings.Contains(w.PayloadJSON, `"review_only":true`) {
		t.Fatalf("after review again: state %s phase %s payload %s", w.State, w.Phase, w.PayloadJSON)
	}
	if th, _ := st.GetThread(ctx, "d-review"); th == nil || th.State != "queued" || th.PRNumber != 7 {
		t.Fatalf("thread after review again: %+v", th)
	}
	if code := post("d-review", "review-again"); code != http.StatusConflict {
		t.Fatalf("review again while queued = %d, want 409", code)
	}

	// The review fails again; Retry then reruns the whole job.
	if _, err := st.TransitionWorkItem(ctx, "direct:d-review", store.WorkStateNeedsOwner, "review_failed", "review_failed", "again", now); err != nil {
		t.Fatal(err)
	}
	if code := post("d-review", "retry"); code != http.StatusOK {
		t.Fatalf("retry = %d", code)
	}
	if w := item("d-review"); w.State != store.WorkStateQueued || strings.Contains(w.PayloadJSON, "review_only") {
		t.Fatalf("after retry: state %s payload %s", w.State, w.PayloadJSON)
	}
}

// A scoped client may ask for Review again on its own job: it reaches the
// handler (here 409, the job has no PR), not a scope refusal.
func TestAScopedClientMayAskReviewAgainOnItsOwnJob(t *testing.T) {
	_, url, _ := scopeFixture(t)
	if code := doReq(t, "POST", url+"/api/threads/d-own/review-again", "tok-pc", "{}"); code != http.StatusConflict {
		t.Fatalf("paperclip review again on its own job = %d, want 409", code)
	}
}
