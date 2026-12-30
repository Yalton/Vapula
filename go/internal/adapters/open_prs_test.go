package adapters

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

// The open pull requests into one branch are listed from either forge, through
// the router.
func TestOpenPRsIntoOneBranch(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`[{"number":1,"head":{"ref":"fix"},"base":{"ref":"main"}},{"number":2,"head":{"ref":"x"},"base":{"ref":"dev"}}]`))
	}))
	t.Cleanup(ts.Close)
	gh := NewGitHubClient(ts.URL, "tok", 5*time.Second)
	r := NewForgeRouter(NewForgejoClient(ts.URL, "tok", 5*time.Second), gh)
	for _, owner := range []string{"agents", "github.com/someone"} {
		prs, err := r.OpenPRs(context.Background(), owner, "made-up", "main")
		if err != nil || len(prs) != 1 || prs[0].HeadRef != "fix" {
			t.Fatalf("%s: prs = %+v, err = %v", owner, prs, err)
		}
	}
}
