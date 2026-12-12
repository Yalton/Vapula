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

func call(t *testing.T, method, url, token, body string) (int, map[string]any) {
	t.Helper()
	req, _ := http.NewRequest(method, url, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	var out map[string]any
	_ = json.Unmarshal(raw, &out)
	return resp.StatusCode, out
}

// vap-dqju.4: the job page sets a direct job's usage-gate override; the
// claim then reads it. "on" is the owner's; a bead job has no override.
func TestTheJobPageSetsItsUsageGate(t *testing.T) {
	_, url, st := scopeFixture(t)
	ctx := context.Background()
	for _, v := range []string{"on", "off", "inherit"} {
		code, th := call(t, "PUT", url+"/api/threads/d-own/usage-gate", "tok-owner", `{"past_usage_gate":"`+v+`"}`)
		if code != http.StatusOK || th["past_usage_gate"] != v {
			t.Fatalf("owner sets %s = %d %v", v, code, th["past_usage_gate"])
		}
		got, _ := st.GetThread(ctx, "d-own")
		if got.PastGate != v {
			t.Fatalf("stored past_gate = %q, want %q", got.PastGate, v)
		}
	}
	for _, c := range []struct {
		token, id, body string
		want            int
	}{
		{"tok-pc", "d-own", `{"past_usage_gate":"on"}`, http.StatusForbidden},
		{"tok-pc", "d-own", `{"past_usage_gate":"off"}`, http.StatusOK},
		{"tok-owner", "d-own", `{"past_usage_gate":"always"}`, http.StatusBadRequest},
		{"tok-owner", "d-own", `{}`, http.StatusBadRequest},
		{"tok-owner", "bead-x-1", `{"past_usage_gate":"on"}`, http.StatusNotFound},
		{"tok-owner", "nope", `{"past_usage_gate":"on"}`, http.StatusNotFound},
	} {
		if code, _ := call(t, "PUT", url+"/api/threads/"+c.id+"/usage-gate", c.token, c.body); code != c.want {
			t.Errorf("%s PUT %s usage-gate %s = %d, want %d", c.token, c.id, c.body, code, c.want)
		}
	}

	// The claim honours it: claude is over the gate, and the job set "on" starts.
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:d-own", SourceKind: "direct", Repo: "vapula-bot/scratch", ExternalID: "d-own",
		AgentID: "claude", Priority: 1, PayloadJSON: `{"thread_id":"d-own"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	holds := store.UsageHolds{"claude": {Reason: "claude is over"}}
	if _, ok, _ := st.ClaimNextWorkItemHolding(ctx, "t", nil, holds, time.Hour, time.Now()); ok {
		t.Fatal("job with gate off was claimed while claude is over")
	}
	if code, _ := call(t, "PUT", url+"/api/threads/d-own/usage-gate", "tok-owner", `{"past_usage_gate":"on"}`); code != http.StatusOK {
		t.Fatal(code)
	}
	if item, ok, _ := st.ClaimNextWorkItemHolding(ctx, "t", nil, holds, time.Hour, time.Now()); !ok || item.ID != "direct:d-own" {
		t.Fatalf("job set on was not claimed: %v %v", item, ok)
	}
}

// vap-dqju.4: a dismissed job leaves the Inbox until its state or reason
// changes; then it is back.
func TestADismissedJobLeavesTheInboxUntilItChanges(t *testing.T) {
	_, url, st := scopeFixture(t)
	ctx := context.Background()
	if err := st.UpdateThreadResult(ctx, "d-other", "needs_owner", "CI failed twice", 0, ""); err != nil {
		t.Fatal(err)
	}
	inbox := func() []string {
		t.Helper()
		code, out := call(t, "GET", url+"/api/inbox", "tok-owner", "")
		if code != http.StatusOK {
			t.Fatalf("GET /api/inbox = %d", code)
		}
		var ids []string
		items, _ := out["items"].([]any)
		for _, it := range items {
			th, _ := it.(map[string]any)["thread"].(map[string]any)
			ids = append(ids, th["id"].(string))
		}
		return ids
	}
	if got := inbox(); len(got) != 1 || got[0] != "d-other" {
		t.Fatalf("inbox = %v, want [d-other]", got)
	}
	if code, _ := call(t, "POST", url+"/api/threads/d-other/dismiss", "tok-pc", "{}"); code != http.StatusNotFound {
		t.Fatalf("a scoped client dismissing another's job = %d, want 404", code)
	}
	if code, _ := call(t, "POST", url+"/api/threads/d-own/dismiss", "tok-pc", "{}"); code != http.StatusForbidden {
		t.Fatalf("a scoped client dismissing = %d, want 403", code)
	}
	if code, out := call(t, "POST", url+"/api/threads/d-other/dismiss", "tok-owner", ""); code != http.StatusOK || out["ok"] != true {
		t.Fatalf("dismiss = %d %v", code, out)
	}
	if got := inbox(); len(got) != 0 {
		t.Fatalf("inbox after dismiss = %v, want empty", got)
	}
	if code, _ := call(t, "POST", url+"/api/threads/nope/dismiss", "tok-owner", ""); code != http.StatusNotFound {
		t.Fatalf("dismiss unknown = %d, want 404", code)
	}
	// A new question brings it back.
	if err := st.UpdateThreadResult(ctx, "d-other", "needs_owner", "The review asked for changes twice", 0, ""); err != nil {
		t.Fatal(err)
	}
	if got := inbox(); len(got) != 1 {
		t.Fatalf("inbox after a new question = %v, want it back", got)
	}
}
