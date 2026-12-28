package server

import (
	"context"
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
		id string
		pr int
	}{{"d-review", 7}, {"d-nopr", 0}} {
		if err := st.CreateThread(ctx, store.Thread{ID: c.id, Kind: "direct", Contact: "local", Repo: "yalt/x",
			State: store.WorkStateNeedsOwner, PRNumber: c.pr}); err != nil {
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
		if err := st.TransitionWorkItem(ctx, item.ID, store.WorkStateNeedsOwner, "review_failed", "review_failed", "the reviewer did not finish", now); err != nil {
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
	if err := st.TransitionWorkItem(ctx, "direct:d-review", store.WorkStateNeedsOwner, "review_failed", "review_failed", "again", now); err != nil {
		t.Fatal(err)
	}
	if code := post("d-review", "retry"); code != http.StatusOK {
		t.Fatalf("retry = %d", code)
	}
	if w := item("d-review"); w.State != store.WorkStateQueued || strings.Contains(w.PayloadJSON, "review_only") {
		t.Fatalf("after retry: state %s payload %s", w.State, w.PayloadJSON)
	}
}
