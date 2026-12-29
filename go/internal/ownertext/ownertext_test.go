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
// numbers, and at most two sentences (vap-xw46).
func TestCheckRejectsWhatTheOwnerShouldNotRead(t *testing.T) {
	good := "The agent changed nothing, because it found the review button already merged. Delete the job if that is right."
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
		"too long":  "One. Two. Three.",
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
	want := "The job “Review again reruns only the review” in Vapula changed nothing and the agent says no change is needed, so Vapula stopped it for you to check. Read its answer under Details; delete the job if it is right, or reply with what to change."
	if got != want {
		t.Fatalf("fallback = %q, want %q", got, want)
	}
}

// A job that changed nothing because it was blocked is not read as one that
// found nothing to change, and its fallback names what it is missing.
func TestABlockedJobSaysWhatItIsMissing(t *testing.T) {
	for _, c := range []struct{ detail, want string }{
		{"No change made: I stopped — two hard blockers. I can't verify approval; the API returns 401; the private repo gives 403.",
			"This job changed nothing, because it is missing an approval, a token or login and access to a host or repository. Details says what it needs; provide that, then press Retry."},
		{"No change made: the bug is already fixed on \x60main\x60. The live service needs a bearer token and this sandbox has none (unauthenticated, 401).",
			"This job found the fix already on the main branch but could not confirm it, because it is missing a token or login. Details says what it needs; provide that, then press Retry."},
		{"Vapula did not start this job: the worker cannot reach deploycheck@x port 22 (ssh: Could not resolve hostname x).",
			"This job was not started, because its worker is missing access to a host or repository. Grant that access and press Retry, or reply with a narrower task."},
		{"No change made: all four commands finished, the feature is already merged and works.",
			"This job changed nothing and the agent says no change is needed, so Vapula stopped it for you to check. Read its answer under Details; delete the job if it is right, or reply with what to change."},
	} {
		if got := Fallback(Facts{State: "blocked", Phase: "no_change_needed", Detail: c.detail}); got != c.want {
			t.Errorf("fallback for %q\n got %q\nwant %q", c.detail, got, c.want)
		}
	}
}

// Every summary that needs the owner leads with "Needs you" and names an
// action; only a job waiting for usage is for information.
func TestEveryStopTheOwnerMustActOnNamesTheAction(t *testing.T) {
	if Cue(Facts{State: "usage-wait"}) != CueFYI {
		t.Fatal("a job waiting for usage does not read as for information")
	}
	for _, f := range []Facts{{State: "blocked", Detail: "No change made"}, {State: "stalled"}, {State: "failed", Phase: "verify_failed"}, {State: "blocked", Phase: "env_blocked"}} {
		text := Fallback(f)
		if Cue(f) != CueNeedsYou || CheckFor(f, text) != nil || len(Sentences(text)) != 2 {
			t.Errorf("%+v: cue %q, fallback %q (%v)", f, Cue(f), text, CheckFor(f, text))
		}
	}
	if CheckFor(Facts{State: "blocked"}, "The agent finished every check. Nothing for you to do.") == nil {
		t.Fatal("a draft telling the owner of a blocked job there is nothing to do passed")
	}
	noChange := Facts{State: "blocked", Phase: "no_change_needed", Detail: "No change made: the work is already complete."}
	if CheckFor(noChange, "The agent changed nothing; the work is already complete. Delete the job if that is right.") == nil {
		t.Fatal("a draft for a job held for the owner that reads as finished passed")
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
		return "\"The agent changed nothing and found its work already merged, so Vapula stopped it for you to check. Delete the job if that is right.\"", nil
	}), nil)
	f := Facts{Repo: "a/b", Title: "Add a button", State: "blocked", Detail: "No change made: already merged"}
	key := Key("d-1", f)
	if got := s.Summary(key, f); got != Fallback(f) {
		t.Fatalf("first load = %q, want the fallback", got)
	}
	s.Summary(key, f)
	close(release)
	want := "The agent changed nothing and found its work already merged, so Vapula stopped it for you to check. Delete the job if that is right."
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
