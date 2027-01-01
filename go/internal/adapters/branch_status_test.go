package adapters

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

// vap-5d5n: the branch head and the combined status, check by check with
// links, as the Forgejo/Gitea and GitHub APIs report them.

func branchStatusForge(t *testing.T, github bool) *httptest.Server {
	t.Helper()
	mux := http.NewServeMux()
	// ForgejoClient prefixes /api/v1; GitHubClient does not.
	handle := func(pattern string, h http.HandlerFunc) {
		mux.HandleFunc(pattern, h)
		if !github {
			mux.HandleFunc("/api/v1"+pattern, h)
		}
	}
	// GitHub names the commit "sha"; Forgejo and Gitea name it "id".
	key := "id"
	if github {
		key = "sha"
	}
	handle("/repos/agents/Vapula/branches/master", func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"name": "master", "commit": map[string]any{key: "68bec8af0123"},
		})
	})
	handle("/repos/agents/Vapula/commits/68bec8af0123/status", func(w http.ResponseWriter, r *http.Request) {
		statuses := []map[string]any{
			{"context": "ci/go-unit", "state": "failure", "target_url": "https://repo.example.test/run/1"},
		}
		if !github {
			// Forgejo and Gitea also report the legacy "status" key.
			statuses[0]["status"] = "failure"
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"state": "failure", "statuses": statuses})
	})
	if github {
		// GitHub Actions reports check runs (vap-6b5hq); this commit has none.
		mux.HandleFunc("/repos/agents/Vapula/commits/68bec8af0123/check-runs", func(w http.ResponseWriter, r *http.Request) {
			_ = json.NewEncoder(w).Encode(map[string]any{"total_count": 0, "check_runs": []any{}})
		})
	}
	ts := httptest.NewServer(mux)
	t.Cleanup(ts.Close)
	return ts
}

func TestBranchHeadAndCommitStatuses(t *testing.T) {
	ctx := context.Background()
	want := []CommitStatus{{Context: "ci/go-unit", State: "failure", TargetURL: "https://repo.example.test/run/1"}}

	t.Run("forgejo", func(t *testing.T) {
		ts := branchStatusForge(t, false)
		f := NewForgejoClient(ts.URL, "tok", 5*time.Second)
		sha, err := f.BranchHead(ctx, "agents", "Vapula", "master")
		if err != nil || sha != "68bec8af0123" {
			t.Fatalf("BranchHead = %q, %v", sha, err)
		}
		got, err := f.CommitStatuses(ctx, "agents", "Vapula", sha)
		if err != nil || len(got) != 1 || got[0] != want[0] {
			t.Fatalf("CommitStatuses = %+v, %v", got, err)
		}
	})

	t.Run("github", func(t *testing.T) {
		ts := branchStatusForge(t, true)
		g := NewGitHubClient(ts.URL, "tok", 5*time.Second)
		sha, err := g.BranchHead(ctx, "agents", "Vapula", "master")
		if err != nil || sha != "68bec8af0123" {
			t.Fatalf("BranchHead = %q, %v", sha, err)
		}
		got, err := g.CommitStatuses(ctx, "agents", "Vapula", sha)
		if err != nil || len(got) != 1 || got[0] != want[0] {
			t.Fatalf("CommitStatuses = %+v, %v", got, err)
		}
	})

	t.Run("router", func(t *testing.T) {
		ts := branchStatusForge(t, false)
		r := NewForgeRouter(NewForgejoClient(ts.URL, "tok", 5*time.Second), nil)
		if _, ok := Forge(r).(BranchStatusReader); !ok {
			t.Fatal("the router does not offer BranchStatusReader")
		}
		sha, err := r.BranchHead(ctx, "agents", "Vapula", "master")
		if err != nil || sha != "68bec8af0123" {
			t.Fatalf("BranchHead = %q, %v", sha, err)
		}
		got, err := r.CommitStatuses(ctx, "agents", "Vapula", sha)
		if err != nil || len(got) != 1 || got[0] != want[0] {
			t.Fatalf("CommitStatuses = %+v, %v", got, err)
		}
	})
}
