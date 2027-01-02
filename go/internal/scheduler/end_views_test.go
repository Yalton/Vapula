package scheduler_test

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/server"
	"vapula.dev/vapula/internal/store"
)

// endingExecutor ends every start as out, handed over the way
// GitPipelineExecutor hands every end to the scheduler.
type endingExecutor struct {
	t       *testing.T
	st      *store.Store
	out     scheduler.ExecutionOutcome
	message bool // an owner's message arrives while the job runs
}

func (e endingExecutor) ExecuteWorkItem(ctx context.Context, item *store.WorkItem) scheduler.ExecutionOutcome {
	if e.message {
		if _, ok, err := e.st.AddFollowUpForThread(ctx, "d-1", "org/r", "d-1", "one more thing", time.Now()); !ok || err != nil {
			e.t.Errorf("the message was not taken: ok=%v err=%v", ok, err)
		}
	}
	return scheduler.Finish(scheduler.GitPipelineExecutor{Store: e.st}, ctx, item, e.out)
}

// jobViews is one job as the store, the job API and the job page show it.
type jobViews struct{ item, api, page, reason string }

func readViews(t *testing.T, st *store.Store, url string) (jobViews, string) {
	t.Helper()
	items, err := st.ListWorkItemsByEpic(context.Background(), "ep")
	if err != nil || len(items) != 1 {
		t.Fatalf("items %v %v", items, err)
	}
	get := func(path string) (state, reason string) {
		req, _ := http.NewRequest(http.MethodGet, url+path, nil)
		req.Header.Set("Authorization", "Bearer tok")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var body struct {
			State, Reason string
			Jobs          []struct{ ID, State, Reason string }
		}
		if err := json.NewDecoder(resp.Body).Decode(&body); err != nil || resp.StatusCode != http.StatusOK {
			t.Fatalf("GET %s: %d %v", path, resp.StatusCode, err)
		}
		if body.Jobs != nil {
			if len(body.Jobs) != 1 {
				t.Fatalf("GET %s: jobs %+v", path, body.Jobs)
			}
			return body.Jobs[0].State, body.Jobs[0].Reason
		}
		return body.State, body.Reason
	}
	v := jobViews{item: items[0].State}
	var pageReason string
	v.api, v.reason = get("/api/v1/jobs")
	v.page, pageReason = get("/api/threads/d-1")
	return v, pageReason
}

// Every end of a job, with and without a waiting message, reads the same in
// the store, the job API and the job page (vap-nu2w5). The ends the scheduler
// changes itself are the ones that once disagreed (vap-rsir).
func TestEveryJobEndShowsTheSameInStoreAPIAndPage(t *testing.T) {
	type out = scheduler.ExecutionOutcome
	const why = "the reason"
	queued := jobViews{item: "queued", api: "queued", page: "queued"}
	gaveUp := jobViews{item: "needs_owner", api: "needs-you", page: "needs-you"}
	for name, c := range map[string]struct {
		out  out
		want jobViews
		// messaged is what shows when a message waited; nil is queued. A job
		// already queued again is not an end, and keeps its reason.
		messaged *jobViews
	}{
		"merged": {out: out{FinalState: "done", Phase: "merged", PRNumber: 7, PRURL: "u7"},
			want: jobViews{"done", "pr-open", "done", ""}, messaged: &jobViews{"done", "pr-open", "done", ""}},
		"done without a change": {out: out{FinalState: "done", Phase: "already_done", ErrorDetail: why},
			want: jobViews{"done", "done", "done", why}},
		"pull request left for the owner": {out: out{FinalState: "done", Phase: "pr_opened", PRNumber: 8, PRURL: "u8", ErrorDetail: why},
			want: jobViews{"done", "pr-open", "done", why}},
		"review unfinished": {out: out{FinalState: "needs_owner", Phase: "review_failed", PRNumber: 8, PRURL: "u8", ErrorDetail: why},
			want: jobViews{"needs_owner", "needs-you", "needs-you", why}},
		"pull request closed while the job ran": {out: out{FinalState: "needs_owner", Phase: "pr_closed", ErrorKind: "pr_closed", PRNumber: 8, PRURL: "u8", ErrorDetail: why},
			want: jobViews{"needs_owner", "needs-you", "needs-you", why}},
		"CI failed on its pull request": {out: out{FinalState: "failed", Phase: "ci_failed", ErrorKind: "ci_failed", PRNumber: 8, PRURL: "u8", ErrorDetail: why},
			want: jobViews{"failed", "failed", "failed", why}},
		"blocked": {out: out{FinalState: "blocked", Phase: "no_change_needed", ErrorDetail: why},
			want: jobViews{"blocked", "blocked", "blocked", why}},
		"failed": {out: out{FinalState: "failed", Phase: "bad_repo", ErrorKind: "config", ErrorDetail: why},
			want: jobViews{"failed", "failed", "failed", why}},
		"needs the owner": {out: out{FinalState: "needs_owner", Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: why},
			want: jobViews{"needs_owner", "needs-you", "needs-you", why}},
		"held": {out: out{FinalState: "held", Phase: "hands_on", ErrorDetail: why},
			want: jobViews{"held", "queued", "held", why}},
		"stopped": {out: out{FinalState: "needs_owner", Phase: "stopped", ErrorKind: "stopped", ErrorDetail: why},
			want: jobViews{"needs_owner", "stopped", "stopped", why}, messaged: &jobViews{"needs_owner", "stopped", "stopped", why}},
		"queued again": {out: out{FinalState: "queued", Phase: "forge_unavailable", ErrorKind: "forge_unavailable", ErrorDetail: why},
			want: jobViews{"queued", "queued", "queued", why}, messaged: &jobViews{"queued", "queued", "queued", why}},
		"queued again with a pull request": {out: out{FinalState: "queued", Phase: "retry", PRNumber: 8, PRURL: "u8", ErrorDetail: why},
			want: jobViews{"queued", "queued", "queued", why}, messaged: &jobViews{"queued", "queued", "queued", why}},
		"model server gave up": {out: out{FinalState: "queued", Phase: "model_unavailable", ErrorDetail: why},
			want: gaveUp},
		"broker gave up": {out: out{FinalState: "queued", Phase: scheduler.PhaseBrokerRefused, ErrorDetail: why},
			want: gaveUp},
		"forge gave up": {out: out{FinalState: "queued", Phase: scheduler.PhaseForgeUnavailable, ErrorDetail: why},
			want: gaveUp},
		"worker never launched": {out: out{FinalState: "queued", Phase: "launch_failed", ErrorDetail: why},
			want: gaveUp},
	} {
		for _, message := range []bool{false, true} {
			t.Run(map[bool]string{false: name, true: name + ", with a waiting message"}[message], func(t *testing.T) {
				want := c.want
				if message {
					if c.messaged != nil {
						want = *c.messaged
					} else {
						want = queued
					}
				}
				// An exhausted count is what turns these into the owner's.
				limit := 1
				if name == "queued again" {
					limit = 5
				}
				got, pageReason, detail := endJob(t, c.out, message, limit)
				if want.item == "needs_owner" && want.reason == "" {
					want.reason = detail // the scheduler words why it gave up
				}
				if got != want {
					t.Errorf("store/API/page/reason = %q, want %q", got, want)
				}
				if got.reason != detail || pageReason != detail {
					t.Errorf("reason: item %q, API %q, page %q", detail, got.reason, pageReason)
				}
			})
		}
	}
}

// endJob runs one direct job to out and returns how it reads afterwards, and
// the reason the work item stored.
func endJob(t *testing.T, out scheduler.ExecutionOutcome, message bool, limit int) (jobViews, string, string) {
	t.Helper()
	t.Setenv("HOME", t.TempDir())
	ctx := context.Background()
	dir := t.TempDir()
	st, err := store.Open(filepath.Join(dir, "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	sum := sha256.Sum256([]byte("tok"))
	srv := server.New(config.Config{StateDir: dir, DBPath: filepath.Join(dir, "s.db"), UIDir: dir}, st,
		server.WithPassword("p"), server.WithAPIClients(hostconfig.VapulaAPIClient{Name: "me", TokenSHA256: hex.EncodeToString(sum[:]), Owner: true}))
	web := httptest.NewServer(srv.Handler())
	t.Cleanup(web.Close)
	if err := st.CreateThread(ctx, store.Thread{ID: "d-1", Kind: "direct", Contact: "nova", Repo: "org/r",
		Instruction: "Do it", State: "running"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:d-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		EpicID: "ep", AgentID: "nova", PayloadJSON: `{"thread_id":"d-1","instruction":"Do it"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	s := &scheduler.Scheduler{OwnerID: "o", Store: st, Executor: endingExecutor{t, st, out, message},
		AgentSlots: map[string]int{"nova": 1}, LeaseTTL: time.Minute, MaxInfraRequeues: limit, MaxLaunchFailures: limit}
	if _, err := s.Tick(ctx, 1); err != nil {
		t.Fatal(err)
	}
	s.Wait()
	got, pageReason := readViews(t, st, web.URL)
	items, _ := st.ListWorkItemsByEpic(ctx, "ep")
	return got, pageReason, items[0].ErrorDetail
}
