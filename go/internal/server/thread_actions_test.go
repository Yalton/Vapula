package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// A direct job on a pull request, with its one work item in state and phase.
func actionFixture(t *testing.T, st *store.Store, state, phase string) {
	t.Helper()
	ctx := context.Background()
	if err := st.CreateThread(ctx, store.Thread{ID: "d-a1", Kind: "direct", Contact: "local", Repo: "org/a", State: state, PRNumber: 7, PRURL: "u7"}); err != nil {
		t.Fatal(err)
	}
	item := store.WorkItem{ID: "direct:d-a1", SourceKind: "direct", Repo: "org/a", ExternalID: "d-a1",
		AgentID: "local", State: state, Phase: phase, PayloadJSON: `{"thread_id":"d-a1"}`}
	if err := st.EnqueueWorkItem(ctx, item, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := st.SetWorkItemPR(ctx, item.ID, 7, "u7", time.Now()); err != nil {
		t.Fatal(err)
	}
}

func postAction(t *testing.T, url, action, body string) map[string]any {
	t.Helper()
	var in io.Reader = http.NoBody
	if body != "" {
		in = strings.NewReader(body)
	}
	resp, err := http.Post(url+"/api/threads/d-a1/"+action, "application/json", in)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var out map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("%s = %d %v", action, resp.StatusCode, err)
	}
	return out
}

func TestStopOnAJobThatEndedChangesNothing(t *testing.T) {
	for _, state := range []string{"needs_owner", "blocked", "failed", "done"} {
		t.Run(state, func(t *testing.T) {
			_, ts, st := newTestServer(t)
			actionFixture(t, st, state, "")
			postAction(t, ts.URL, "stop", "")
			th, err := st.GetThread(context.Background(), "d-a1")
			if err != nil || th == nil || th.State != state || th.Reason != "" {
				t.Fatalf("thread = %+v, %v; want %s", th, err, state)
			}
		})
	}
}

// A queued item that never had the pull request, as the new item of a Retry.
func TestStopKeepsTheThreadsPullRequest(t *testing.T) {
	_, ts, st := newTestServer(t)
	actionFixture(t, st, "done", "")
	postAction(t, ts.URL, "retry", "")
	postAction(t, ts.URL, "stop", "")
	th, err := st.GetThread(context.Background(), "d-a1")
	if err != nil || th == nil || th.State != "stopped" || th.PRNumber != 7 {
		t.Fatalf("thread = %+v, %v; want stopped with PR 7", th, err)
	}
}

// The thread after each action is the one the store writes from the item.
func TestThreadActionsWriteTheThreadFromTheItem(t *testing.T) {
	cases := []struct {
		name, action, body, state, phase string
		want, reason, contact            string
	}{
		{"stop running", "stop", "", "running", "", "stopped", "stopped by operator", "local"},
		{"stop queued", "stop", "", "queued", "", "stopped", "stopped by operator", "local"},
		{"retry", "retry", "", "failed", "", "queued", "", "local"},
		{"retry, new item", "retry", "", "done", "", "queued", "", "local"},
		{"review again", "review-again", "", "needs_owner", store.PhaseReviewFailed, "queued", "Reviewing the pull request again", "local"},
		{"hand off", "handoff", `{"contact":"claude"}`, "failed", "", "queued", "", "claude"},
		{"hand off, new item", "handoff", `{"contact":"claude"}`, "done", "", "queued", "", "claude"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, ts, st := newTestServer(t)
			actionFixture(t, st, c.state, c.phase)
			postAction(t, ts.URL, c.action, c.body)
			th, err := st.GetThread(context.Background(), "d-a1")
			if err != nil || th == nil || th.State != c.want || th.Reason != c.reason || th.Contact != c.contact || th.PRNumber != 7 || th.PRURL != "u7" {
				t.Fatalf("thread = %+v, %v; want %s %q %s with PR 7", th, err, c.want, c.reason, c.contact)
			}
		})
	}
}
