package scheduler

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/store"
)

// A job end posts to Agora once, through the real client against a fake
// server (vap-yk2y.3), and never pages ntfy: a job handed to the owner goes
// to an agent as a bead (vap-i6ch). A job that opens a pull request posts
// only; a requeue sends nothing.
func TestJobEndsSignalThroughNtfyAndAgora(t *testing.T) {
	var mu sync.Mutex
	var pages []string
	var posts []map[string]any
	ntfy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		mu.Lock()
		pages = append(pages, r.Header.Get("Title")+"|"+string(raw))
		mu.Unlock()
	}))
	defer ntfy.Close()
	agora := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer agora-tk" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		var p map[string]any
		_ = json.NewDecoder(r.Body).Decode(&p)
		mu.Lock()
		posts = append(posts, p)
		mu.Unlock()
		w.WriteHeader(http.StatusCreated)
	}))
	defer agora.Close()

	dir := t.TempDir()
	tokenFile := filepath.Join(dir, "agora-token")
	if err := os.WriteFile(tokenFile, []byte("agora-tk\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(filepath.Join(dir, "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	signals, err := notify.New(notify.Config{
		Pager: notify.PagerConfig{URL: ntfy.URL + "/vapula"},
		Feed:  notify.FeedConfig{URL: agora.URL, TokenFile: tokenFile},
	}, st)
	if err != nil || signals == nil {
		t.Fatalf("notify.New = (%v, %v)", signals, err)
	}

	ctx := context.Background()
	payload := `{"title":"Fix the login","labels":["order:trip"]}`
	for _, id := range []string{"b-owner", "b-tests", "b-pr", "b-retry", "b-review"} {
		if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "bead:org/r:" + id, SourceKind: "bead", ExternalID: id, Repo: "org/r",
			AgentID: "local", Priority: 2, PayloadJSON: payload}, time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	// A benchmark task that fails is a measurement: it sends nothing.
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "bench:run1:t1", SourceKind: SourceKindBench, ExternalID: "bench-t1", Repo: "org/r",
		AgentID: "local", Priority: 1, PayloadJSON: "{}"}, time.Now()); err != nil {
		t.Fatal(err)
	}
	exec := &stubWorkExecutor{fn: func(item *store.WorkItem) ExecutionOutcome {
		switch item.ExternalID {
		case "bench-t1":
			return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "verify_failed"}
		case "b-owner":
			return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: PhaseReviewChangesRequested, ErrorDetail: "still asks for changes",
				PRNumber: 6, PRURL: "https://forge.example/org/r/pulls/6"}
		case "b-tests":
			return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "verify_failed", ErrorKind: "code_fail", ErrorDetail: "tests failed"}
		case "b-review":
			return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: PhaseReviewFailed, ErrorKind: PhaseReviewFailed,
				ErrorDetail: "the reviewer did not finish", PRNumber: 5, PRURL: "https://forge.example/org/r/pulls/5",
				Cause: "refused", Provider: "codex"}
		case "b-pr":
			return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: store.PhasePROpened, PRNumber: 4, PRURL: "https://forge.example/org/r/pulls/4"}
		}
		return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: "model_unavailable"}
	}}
	var faults []AgentFault
	sched := &Scheduler{OwnerID: "vapulad-1", Store: st, Executor: exec, AgentSlots: map[string]int{"local": 20},
		LeaseTTL: time.Minute, MaxInfraRequeues: 99, Signals: signals,
		JobLink: func(thread string) string { return "https://vapula.example/?thread=" + thread },
		FileAgentFault: func(_ context.Context, f AgentFault) error {
			mu.Lock()
			faults = append(faults, f)
			mu.Unlock()
			return nil
		}}
	if _, err := sched.Tick(ctx, 20); err != nil { // b-retry may be claimed again in the same tick
		t.Fatal(err)
	}
	sched.Wait()

	mu.Lock()
	defer mu.Unlock()
	// vap-i6ch: no job end pages. The reviewer who still asks for changes,
	// the failing tests and the review that could not finish go to agents.
	if len(pages) != 0 {
		t.Fatalf("pages = %q, want none", pages)
	}
	byTitle := map[string]AgentFault{}
	for _, f := range faults {
		byTitle[f.Title] = f
	}
	review, tests := byTitle["In r, the review of pull request #5 could not finish"], byTitle["In r, the tests for “Fix the login” do not pass"]
	changes := byTitle["In r, the reviewer still asks for changes on pull request #6 after every repair round"]
	if len(faults) != 3 || review.JobTitle != "Fix the login" || review.PRURL != "https://forge.example/org/r/pulls/5" ||
		tests.JobURL != "https://vapula.example/?thread=bead-b-tests" || changes.Detail != "still asks for changes" {
		t.Fatalf("agent faults = %+v, want one each for b-owner, b-review and b-tests", faults)
	}
	// The review's stable cause and the provider it refused on ride into
	// the fault, so its bead and the owner's paging can key one cause
	// across repositories (vap-i6ch); the other faults carry none.
	if review.Cause != "refused" || review.Provider != "codex" || tests.Cause != "" || changes.Provider != "" {
		t.Fatalf("review fault = %+v, tests = %+v: want the review's cause and provider carried", review, tests)
	}
	if len(posts) != 4 {
		t.Fatalf("posts = %v, want b-owner's, b-tests', b-review's and b-pr's", posts)
	}
	var sawPR bool
	for _, p := range posts {
		if p["tag"] != "order-trip" {
			t.Fatalf("post tag = %v, want order-trip", p["tag"])
		}
		if p["link"] == "https://forge.example/org/r/pulls/4" && strings.HasPrefix(p["headline"].(string), "PR opened: org/r b-pr") {
			sawPR = true
		}
	}
	if !sawPR {
		t.Fatalf("no PR-opened post: %v", posts)
	}
}
