package server

import (
	"context"
	"errors"
	"testing"
	"time"

	"vapula.dev/vapula/internal/ownertext"
	"vapula.dev/vapula/internal/store"
)

type summaryWriter func(context.Context, ownertext.Facts) (string, error)

func (w summaryWriter) Write(ctx context.Context, f ownertext.Facts) (string, error) {
	return w(ctx, f)
}

func inboxItem(t *testing.T, url, id string) map[string]any {
	t.Helper()
	var inbox map[string]any
	getJSON(t, url+"/api/inbox", &inbox)
	items, _ := inbox["items"].([]any)
	for _, raw := range items {
		m, _ := raw.(map[string]any)
		if th, _ := m["thread"].(map[string]any); th != nil && th["id"] == id {
			return m
		}
	}
	return nil
}

// An Inbox entry and its job page lead with a plain summary: the fixed
// sentence while the model is down, the model's draft once written, and the
// full report stays as the entry's why (vap-xw46).
func TestAnInboxEntryLeadsWithAPlainSummary(t *testing.T) {
	down := true
	_, ts, st := newTestServer(t, WithSummaryWriter(summaryWriter(func(context.Context, ownertext.Facts) (string, error) {
		if down {
			return "", errors.New("model server down")
		}
		return "The agent found nothing to change in the smoke test, so Vapula stopped it for you to check. Delete the job if that is right.", nil
	})))
	ctx := context.Background()
	const reason = "No change made: pid 11790 finished, `go test` passed."
	if err := st.CreateThread(ctx, store.Thread{ID: "d-1", Kind: "direct", Contact: "local", Repo: "org/a", Title: "Run the smoke test",
		State: store.WorkStateBlocked, Reason: reason}); err != nil {
		t.Fatal(err)
	}
	item := inboxItem(t, ts.URL, "d-1")
	if item == nil {
		t.Fatal("the blocked job is not in the Inbox")
	}
	want := "The job “Run the smoke test” in a changed nothing and the agent says no change is needed, so Vapula stopped it for you to check. Read its answer under Details; delete the job if it is right, or reply with what to change."
	if item["summary"] != want || item["why"] != reason || item["cue"] != "Needs you" {
		t.Fatalf("with the model down: summary %q why %q, want the fixed sentence and the full report", item["summary"], item["why"])
	}
	if th, _ := item["thread"].(map[string]any); th["summary"] != want || th["summary_cue"] != "Needs you" {
		t.Fatalf("job page summary = %v", th["summary"])
	}
}

// A job waiting for provider usage starts by itself, so it stays out of
// the owner's Inbox; a blocked job beside it stays in.
func TestAJobThatNeedsNothingFromTheOwnerStaysOutOfTheInbox(t *testing.T) {
	_, ts, st := newTestServer(t)
	ctx := context.Background()
	for _, th := range []store.Thread{
		{ID: "d-wait", Kind: "direct", Contact: "local", Repo: "org/a", State: "usage-wait", Reason: "waiting for claude usage"},
		{ID: "d-stop", Kind: "direct", Contact: "local", Repo: "org/a", State: store.WorkStateBlocked, Reason: "No change made."},
	} {
		if err := st.CreateThread(ctx, th); err != nil {
			t.Fatal(err)
		}
	}
	if inboxItem(t, ts.URL, "d-wait") != nil {
		t.Fatal("a job waiting for usage is in the Inbox")
	}
	if inboxItem(t, ts.URL, "d-stop") == nil {
		t.Fatal("a blocked job is missing from the Inbox")
	}
}

// The model's draft replaces the fixed sentence once it is written.
func TestTheModelsDraftReplacesTheFixedSentence(t *testing.T) {
	const draft = "The agent found nothing to change in the smoke test, so Vapula stopped it for you to check. Delete the job if that is right."
	_, ts, st := newTestServer(t, WithSummaryWriter(summaryWriter(func(context.Context, ownertext.Facts) (string, error) { return draft, nil })))
	if err := st.CreateThread(context.Background(), store.Thread{ID: "d-1", Kind: "direct", Contact: "local", Repo: "org/a",
		State: store.WorkStateBlocked, Reason: "No change made."}); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 100; i++ {
		if item := inboxItem(t, ts.URL, "d-1"); item != nil && item["summary"] == draft {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("the model's draft never replaced the fixed sentence")
}
