package adapters

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestForgejoDetectsForgejoWorkflowsAndDeletesBranchOnMerge(t *testing.T) {
	var mergeBody map[string]any
	var branchDeleted bool

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/api/v1/repos/org/app/contents/.forgejo/workflows":
			_ = json.NewEncoder(w).Encode([]map[string]string{{"name": "ci.yml", "type": "file"}})
		case r.Method == http.MethodPost && r.URL.Path == "/api/v1/repos/org/app/pulls/12/merge":
			_ = json.NewDecoder(r.Body).Decode(&mergeBody)
			w.WriteHeader(http.StatusOK)
		case r.Method == http.MethodGet && r.URL.Path == "/api/v1/repos/org/app/branches/feat/a":
			// Simulate Forgejo leaving branch behind despite delete_branch_after_merge=true.
			_ = json.NewEncoder(w).Encode(map[string]string{"name": "feat/a"})
		case r.Method == http.MethodDelete && r.URL.Path == "/api/v1/repos/org/app/branches/feat/a":
			branchDeleted = true
			w.WriteHeader(http.StatusNoContent)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	fc := NewForgejoClient(srv.URL, "secret-token", 5*time.Second)
	hasCI, err := fc.HasCIWorkflows(context.Background(), "org", "app", "main")
	if err != nil || !hasCI {
		t.Fatalf("HasCIWorkflows = (%v, %v), want true", hasCI, err)
	}

	// Refused when git_authority forbids merge.
	err = fc.MergePR(context.Background(), "org", "app", MergeRequest{
		PRNumber: 12, SourceBranch: "feat/a", TargetBranch: "main", IsDefaultBase: true,
		Authority: GitAuthority{PushMain: "owner", Merge: "owner"},
	})
	if !errors.Is(err, ErrMergeUnauthorized) {
		t.Fatalf("expected ErrMergeUnauthorized, got %v", err)
	}

	// Permitted merge sends delete_branch_after_merge=true and cleans up leftover branch.
	err = fc.MergePR(context.Background(), "org", "app", MergeRequest{
		PRNumber: 12, HeadSHA: "deadbeef", SourceBranch: "feat/a", TargetBranch: "main", IsDefaultBase: true,
		Authority: GitAuthority{PushMain: "owner", Merge: "pr"},
	})
	if err != nil {
		t.Fatalf("MergePR: %v", err)
	}
	if mergeBody["delete_branch_after_merge"] != true || mergeBody["head_commit_id"] != "deadbeef" {
		t.Fatalf("unexpected mergeBody: %+v", mergeBody)
	}
	if !branchDeleted {
		t.Fatal("expected leftover source branch to be explicitly deleted")
	}
}

func TestForgejoFastForwardStaleIntegrationBranch(t *testing.T) {
	var patchedSHA string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/api/v1/repos/org/app/branches/integration":
			_ = json.NewEncoder(w).Encode(map[string]any{"commit": map[string]string{"id": "oldsha"}})
		case r.Method == http.MethodPatch && r.URL.Path == "/api/v1/repos/org/app/git/refs/heads/integration":
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			patchedSHA, _ = body["sha"].(string)
			w.WriteHeader(http.StatusOK)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	fc := NewForgejoClient(srv.URL, "tok", 5*time.Second)
	moved, err := fc.FastForwardBranch(context.Background(), "org", "app", "integration", "newsha")
	if err != nil || !moved || patchedSHA != "newsha" {
		t.Fatalf("FastForwardBranch = (%v, %v, sha=%q), want moved=true sha=newsha", moved, err, patchedSHA)
	}
}
