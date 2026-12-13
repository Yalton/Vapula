package adapters

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

// CommentPR posts an issue comment on the PR, on Forgejo and GitHub alike.
func TestCommentPRPostsAnIssueComment(t *testing.T) {
	var path, body string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var in map[string]string
		_ = json.NewDecoder(r.Body).Decode(&in)
		path, body = r.Method+" "+r.URL.Path, in["body"]
		w.WriteHeader(http.StatusCreated)
		_, _ = w.Write([]byte(`{}`))
	}))
	defer srv.Close()
	ctx := context.Background()
	if err := NewForgejoClient(srv.URL, "t", time.Second).CommentPR(ctx, "o", "r", 7, "approved"); err != nil {
		t.Fatal(err)
	}
	if path != "POST /api/v1/repos/o/r/issues/7/comments" || body != "approved" {
		t.Fatalf("forgejo: %s %q", path, body)
	}
	if err := NewGitHubClient(srv.URL, "t", time.Second).CommentPR(ctx, "o", "r", 7, "changes"); err != nil {
		t.Fatal(err)
	}
	if path != "POST /repos/o/r/issues/7/comments" || body != "changes" {
		t.Fatalf("github: %s %q", path, body)
	}
}

// LabelPR creates a missing label on Forgejo and adds it by id; GitHub takes
// the name.
func TestLabelPRAddsTheLabel(t *testing.T) {
	var calls []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw := map[string]any{}
		_ = json.NewDecoder(r.Body).Decode(&raw)
		b, _ := json.Marshal(raw)
		calls = append(calls, r.Method+" "+r.URL.Path+" "+string(b))
		switch {
		case r.Method == http.MethodGet:
			_, _ = w.Write([]byte(`[{"id":3,"name":"other"}]`))
		case r.URL.Path == "/api/v1/repos/o/r/labels":
			w.WriteHeader(http.StatusCreated)
			_, _ = w.Write([]byte(`{"id":9}`))
		default:
			_, _ = w.Write([]byte(`[]`))
		}
	}))
	defer srv.Close()
	ctx := context.Background()
	if err := NewForgejoClient(srv.URL, "t", time.Second).LabelPR(ctx, "o", "r", 7, "fleet:needs-review"); err != nil {
		t.Fatal(err)
	}
	want := []string{
		"GET /api/v1/repos/o/r/labels {}",
		`POST /api/v1/repos/o/r/labels {"color":"#e4b400","name":"fleet:needs-review"}`,
		`POST /api/v1/repos/o/r/issues/7/labels {"labels":[9]}`,
	}
	if len(calls) != len(want) {
		t.Fatalf("forgejo calls: %q", calls)
	}
	for i := range want {
		if calls[i] != want[i] {
			t.Fatalf("forgejo call %d: %q, want %q", i, calls[i], want[i])
		}
	}
	calls = nil
	if err := NewGitHubClient(srv.URL, "t", time.Second).LabelPR(ctx, "o", "r", 7, "fleet:needs-review"); err != nil {
		t.Fatal(err)
	}
	if len(calls) != 1 || calls[0] != `POST /repos/o/r/issues/7/labels {"labels":["fleet:needs-review"]}` {
		t.Fatalf("github calls: %q", calls)
	}
}
