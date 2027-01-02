package adapters

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

// vap-6b5hq: a GitHub repository whose CI is only GitHub Actions reports
// check runs and no commit status. Its checks are its CI.
func checkRunsGitHub(t *testing.T, runs []map[string]any, code int) *GitHubClient {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("/repos/acme/app/commits/abc123/status", func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"state": "pending", "statuses": []any{}})
	})
	mux.HandleFunc("/repos/acme/app/commits/abc123/check-runs", func(w http.ResponseWriter, r *http.Request) {
		if code != 0 {
			http.Error(w, `{"message":"Resource not accessible by integration"}`, code)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"total_count": len(runs), "check_runs": runs})
	})
	ts := httptest.NewServer(mux)
	t.Cleanup(ts.Close)
	return NewGitHubClient(ts.URL, "tok", 5*time.Second)
}

func TestGitHubActionsCheckRunsAreTheCI(t *testing.T) {
	ctx := context.Background()
	failed := map[string]any{"name": "test", "status": "completed", "conclusion": "failure", "html_url": "https://github.example.test/run/7"}
	passed := map[string]any{"name": "lint", "status": "completed", "conclusion": "success", "html_url": "https://github.example.test/run/8"}
	skipped := map[string]any{"name": "deploy", "status": "completed", "conclusion": "skipped"}
	running := map[string]any{"name": "test", "status": "in_progress"}
	queued := map[string]any{"name": "test", "status": "queued"}
	for _, c := range []struct {
		name string
		runs []map[string]any
		want CIState
	}{
		{"failed", []map[string]any{passed, failed}, CIFailure},
		{"running", []map[string]any{passed, running}, CIPending},
		{"queued", []map[string]any{passed, queued}, CINotStarted},
		{"running and queued", []map[string]any{running, queued}, CIPending},
		{"passed", []map[string]any{passed, skipped}, CISuccess},
		{"none", nil, CINone},
	} {
		g := checkRunsGitHub(t, c.runs, 0)
		checks, err := g.CommitStatuses(ctx, "acme", "app", "abc123")
		if got := ReadAnswer(checks, err, nil); got != c.want {
			t.Errorf("%s: %q, %v; want %q", c.name, got, err, c.want)
		}
	}
	g := checkRunsGitHub(t, []map[string]any{failed}, 0)
	got, err := g.CommitStatuses(ctx, "acme", "app", "abc123")
	if err != nil || len(got) != 1 || got[0] != (CommitStatus{Context: "test", State: "failure", TargetURL: "https://github.example.test/run/7"}) {
		t.Fatalf("CommitStatuses = %+v, %v; want the failed check run", got, err)
	}
}

// A token that may not read check runs stops the merge with a reason; it
// is not read as "no CI".
func TestGitHubCheckRunsUnreadableIsAnError(t *testing.T) {
	g := checkRunsGitHub(t, nil, http.StatusForbidden)
	checks, err := g.CommitStatuses(context.Background(), "acme", "app", "abc123")
	if got := ReadAnswer(checks, err, nil); err == nil || got != CIFailure {
		t.Fatalf("%q, %v; want a lasting error", got, err)
	}
}
