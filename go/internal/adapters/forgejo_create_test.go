package adapters

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestForgejoClientCreateRepoFallsBackToUserNamespace(t *testing.T) {
	var paths []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.Method+" "+r.URL.Path)
		if r.URL.Path == "/api/v1/orgs/missing-org/repos" {
			http.Error(w, "not found", http.StatusNotFound)
			return
		}
		if r.URL.Path == "/api/v1/user/repos" {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"full_name":      "vapula-bot/sand-box",
				"default_branch": "main",
				"clone_url":      "https://repo.example/vapula-bot/sand-box.git",
				"html_url":       "https://repo.example/vapula-bot/sand-box",
			})
			return
		}
		http.NotFound(w, r)
	}))
	defer srv.Close()

	fc := NewForgejoClient(srv.URL, "tok", 5*time.Second)
	router := NewForgeRouter(fc, nil)
	meta, err := router.CreateRepo(context.Background(), "missing-org", "sand-box", "Sand physics", true)
	if err != nil {
		t.Fatalf("CreateRepo: %v", err)
	}
	if meta.FullName != "vapula-bot/sand-box" || meta.DefaultBranch != "main" {
		t.Fatalf("unexpected meta: %+v", meta)
	}
	if len(paths) != 2 {
		t.Fatalf("expected org attempt + user fallback, got %v", paths)
	}
}
