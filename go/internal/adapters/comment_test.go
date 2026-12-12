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
