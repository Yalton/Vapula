package adapters

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// renamedForge answers the old repository path with a redirect to the new
// one, the way Forgejo does after a rename or transfer, and records every
// request that reaches the new path.
func renamedForge(t *testing.T, status int) (*httptest.Server, *[]string) {
	t.Helper()
	var reached []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if p := r.URL.Path; p == "/api/v1/repos/old/app" || strings.HasPrefix(p, "/api/v1/repos/old/app/") {
			http.Redirect(w, r, strings.Replace(p, "/old/app", "/new/app", 1), status)
			return
		}
		reached = append(reached, r.Method+" "+r.URL.Path)
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/api/v1/repos/new/app":
			_, _ = w.Write([]byte(`{"full_name":"new/app","default_branch":"main"}`))
		default:
			w.WriteHeader(http.StatusOK) // Forgejo answers GET on .../merge with 200 or 204 once merged
		}
	}))
	t.Cleanup(srv.Close)
	return srv, &reached
}

// A merge sent to a renamed repository's old name must fail and name the new
// location, not turn into a GET that reports success (vap-ygek.15.2).
func TestAWriteToARenamedRepositoryFailsAndNamesTheNewOne(t *testing.T) {
	for _, status := range []int{http.StatusMovedPermanently, http.StatusFound, http.StatusTemporaryRedirect, http.StatusPermanentRedirect} {
		srv, reached := renamedForge(t, status)
		fc := NewForgejoClient(srv.URL, "tok", 5*time.Second)
		err := fc.MergePR(context.Background(), "old", "app", MergeRequest{
			PRNumber: 7, TargetBranch: "main", IsDefaultBase: true,
			Authority: GitAuthority{PushMain: "owner", Merge: "pr"},
		})
		if err == nil || !strings.Contains(err.Error(), "/repos/new/app/") {
			t.Fatalf("%d: MergePR err = %v (reached %v); want an error naming /repos/new/app/", status, err, *reached)
		}
		if len(*reached) != 0 {
			t.Fatalf("%d: requests reached the new path: %v", status, *reached)
		}
	}
}

// Reads still follow the redirect.
func TestAReadOfARenamedRepositoryFollowsTheRedirect(t *testing.T) {
	srv, _ := renamedForge(t, http.StatusMovedPermanently)
	fc := NewForgejoClient(srv.URL, "tok", 5*time.Second)
	meta, err := fc.GetRepo(context.Background(), "old", "app")
	if err != nil || meta.FullName != "new/app" {
		t.Fatalf("GetRepo = %+v, %v; want new/app", meta, err)
	}
}
