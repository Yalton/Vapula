package ownertext

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// A summary the owner reads has no ids, hashes, paths, commands or process
// numbers, and at most three sentences (vap-xw46).
func TestCheckRejectsWhatTheOwnerShouldNotRead(t *testing.T) {
	good := "The job to add a review button in Vapula found the work already done. Nothing was changed. Nothing for you to do."
	if err := Check(good); err != nil {
		t.Fatalf("plain summary rejected: %v", err)
	}
	for name, text := range map[string]string{
		"hash":      "The fix is already on the main branch at 5470a05. Nothing for you to do.",
		"bead id":   "The job for vap-xw46 stopped. Look at it.",
		"ticket id": "The job for CIT-609 stopped. Look at it.",
		"job id":    "Job d-363238cc6592 stopped.",
		"pid":       "The test run with pid 11790 finished. Nothing for you to do.",
		"path":      "The tests in go/internal failed. Retry it.",
		"file":      "The change to settings.go does not build. Retry it.",
		"backticks": "Run `go test` again.",
		"pr number": "Pull request #895 conflicts. Resolve it.",
		"too long":  "One. Two. Three. Four.",
		"markdown":  "- The job stopped.",
		"empty":     "  ",
	} {
		if Check(text) == nil {
			t.Errorf("%s: %q passed the check", name, text)
		}
	}
}

// The fixed sentences pass the same check, whatever the title holds.
func TestTheFallbackAlwaysPassesTheCheck(t *testing.T) {
	titles := []string{"", "CIT-609 leg 1: Review again reruns only the review", "Fix the thing in go/internal/x.go", "[vap-x] Make it work. Then more. And more.", strings.Repeat("word ", 40)}
	details := []string{"No change made: done", "git rebase onto origin/master conflicted", "Vapula did not start this job: no access", "harness startup environment error: docker", "", "waited for the owner's yes"}
	phases := []string{"", "review_failed", "verify_failed", "env_blocked", "provider_failed_exhausted", "usage_wait"}
	for _, title := range titles {
		for _, d := range details {
			for _, p := range phases {
				f := Facts{Repo: "agents/Vapula", Title: title, State: "blocked", Phase: p, Detail: d}
				if text := Fallback(f); Check(text) != nil {
					t.Fatalf("fallback %q for %+v fails the check: %v", text, f, Check(text))
				}
			}
		}
	}
	got := Fallback(Facts{Repo: "agents/Vapula", Title: "CIT-609 leg 1: Review again reruns only the review", State: "blocked", Detail: "No change made: it is already there"})
	want := "The job “Review again reruns only the review” in Vapula stopped without changing anything, because the agent decided no change is needed. Read its answer under Details, then dismiss it or say what to change."
	if got != want {
		t.Fatalf("fallback = %q, want %q", got, want)
	}
}

// Only a stop Vapula moves on from by itself stays out of the Inbox.
func TestOnlyAJobWaitingForUsageNeedsNothingFromTheOwner(t *testing.T) {
	if !NothingForOwner(Facts{State: "usage-wait"}) {
		t.Fatal("a job waiting for usage shows in the Inbox")
	}
	for _, f := range []Facts{{State: "blocked", Detail: "No change made"}, {State: "needs_owner", Phase: "review_failed"}, {State: "stalled"}} {
		if NothingForOwner(f) {
			t.Fatalf("%+v hidden from the Inbox", f)
		}
	}
}

type writerFunc func(context.Context, Facts) (string, error)

func (w writerFunc) Write(ctx context.Context, f Facts) (string, error) { return w(ctx, f) }

func waitFor(t *testing.T, cond func() bool) {
	t.Helper()
	for i := 0; i < 200; i++ {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("timed out")
}

// A page load gets the fallback at once; the model's draft replaces it once
// written, and the model is asked once per job state.
func TestASummaryIsDraftedOnceInTheBackground(t *testing.T) {
	var calls atomic.Int32
	release := make(chan struct{})
	s := NewSummaries(writerFunc(func(context.Context, Facts) (string, error) {
		calls.Add(1)
		<-release
		return "\"The job found its work already merged. Nothing was changed. Nothing for you to do.\"", nil
	}), nil)
	f := Facts{Repo: "a/b", Title: "Add a button", State: "blocked", Detail: "No change made: already merged"}
	key := Key("d-1", f)
	if got := s.Summary(key, f); got != Fallback(f) {
		t.Fatalf("first load = %q, want the fallback", got)
	}
	s.Summary(key, f)
	close(release)
	want := "The job found its work already merged. Nothing was changed. Nothing for you to do."
	waitFor(t, func() bool { return s.Summary(key, f) == want })
	if n := calls.Load(); n != 1 {
		t.Fatalf("model asked %d times, want 1", n)
	}
}

// A model that is down, or a draft that breaks the rules, leaves the
// fallback; a down model is left alone for a while, then asked again.
func TestAModelThatIsDownOrBreaksTheRulesLeavesTheFallback(t *testing.T) {
	var calls atomic.Int32
	down := true
	s := NewSummaries(writerFunc(func(context.Context, Facts) (string, error) {
		calls.Add(1)
		if down {
			return "", errors.New("connection refused")
		}
		return "The job at 5470a05 is done.", nil
	}), nil)
	now := time.Unix(1000, 0)
	s.now = func() time.Time { return now }
	f := Facts{State: "blocked", Detail: "No change made"}
	key := Key("d-1", f)
	s.Summary(key, f)
	waitFor(t, func() bool { s.mu.Lock(); defer s.mu.Unlock(); return !s.pending[key] && calls.Load() == 1 })
	if got := s.Summary(key, f); got != Fallback(f) || calls.Load() != 1 {
		t.Fatalf("with the model down: %q after %d calls, want the fallback and no new call", got, calls.Load())
	}
	down, now = false, now.Add(downPause)
	s.Summary(key, f)
	waitFor(t, func() bool { return calls.Load() == 2 })
	waitFor(t, func() bool { s.mu.Lock(); defer s.mu.Unlock(); _, ok := s.done[key]; return ok })
	if got := s.Summary(key, f); got != Fallback(f) {
		t.Fatalf("a draft with a hash = %q, want the fallback", got)
	}
}

// The local model is asked through its chat completions endpoint, and a
// reasoning block before the answer is dropped.
func TestTheLocalModelWritesTheDraft(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/chat/completions" {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"<think>hmm</think>\nThe job stopped. Nothing for you to do."}}]}`))
	}))
	defer srv.Close()
	got, err := LocalModel{BaseURL: srv.URL + "/v1"}.Write(context.Background(), Facts{Detail: "x"})
	if err != nil || got != "The job stopped. Nothing for you to do." {
		t.Fatalf("Write = %q, %v", got, err)
	}
	if _, err := (LocalModel{}).Write(context.Background(), Facts{}); err == nil {
		t.Fatal("no endpoint gave no error")
	}
}
