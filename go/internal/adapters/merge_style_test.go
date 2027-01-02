package adapters

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestMergeStyleFollowsTheRepository(t *testing.T) {
	for _, tc := range []struct{ name, repo, want string }{
		{"merge commits allowed", `{"allow_merge_commits":true,"allow_fast_forward_only_merge":true,"default_merge_style":"fast-forward-only"}`, MergeCommit},
		{"fast-forward only", `{"allow_merge_commits":false,"allow_fast_forward_only_merge":true,"default_merge_style":"fast-forward-only"}`, FastForwardOnly},
		{"the default among others", `{"allow_fast_forward_only_merge":true,"allow_squash_merge":true,"default_merge_style":"squash"}`, "squash"},
		{"a default that is not allowed", `{"allow_rebase":true,"default_merge_style":"merge"}`, "rebase"},
		{"a forge that names none", `{}`, MergeCommit},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte(tc.repo)) }))
			defer srv.Close()
			router := NewForgeRouter(NewForgejoClient(srv.URL, "", time.Second), NewGitHubClient(srv.URL, "t", time.Second))
			if got, err := router.MergeStyle(context.Background(), "org", "r"); err != nil || got != tc.want {
				t.Fatalf("MergeStyle = %q, %v; want %q", got, err, tc.want)
			}
			if got, err := router.MergeStyle(context.Background(), "github.com/org", "r"); err != nil || got != MergeCommit {
				t.Fatalf("GitHub MergeStyle = %q, %v; want a merge commit", got, err)
			}
		})
	}
}
