package store

import (
	"context"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// The sentence about kept work shows in the job API's list as on the job page,
// and a job that has one can still be dismissed.
func TestKeptWorkShowsInTheJobListAndTheJobCanBeDismissed(t *testing.T) {
	s, err := Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.Close() })
	ctx := context.Background()
	if err := s.CreateThread(ctx, Thread{ID: "d-1", Kind: "direct", State: "needs_owner", Reason: "a guard stopped it"}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.AddEvent(ctx, ThreadEvent{ThreadID: "d-1", EventID: KeptEventPrefix + "1", BodyJSON: `{"text":"Vapula held work: kept in x."}`}); err != nil {
		t.Fatal(err)
	}
	list, err := s.ListAPIJobs(ctx, APIJobFilter{All: true})
	if err != nil || len(list) != 1 || !strings.Contains(list[0].Reason, "kept in x.") {
		t.Fatalf("list %+v (%v)", list, err)
	}
	if ok, err := s.DismissThread(ctx, "d-1", time.Now()); !ok || err != nil {
		t.Fatal(ok, err)
	}
	dismissed, err := s.DismissedThreads(ctx)
	th, err2 := s.GetThread(ctx, "d-1")
	if err != nil || err2 != nil || !DismissedNow(dismissed, *th) {
		t.Fatalf("not dismissed: %q against %q", dismissed["d-1"], th.Reason)
	}
}
