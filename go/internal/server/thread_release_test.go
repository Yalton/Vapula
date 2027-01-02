package server

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

type releaseForge struct{ adapters.Forge }

func (releaseForge) GetRepo(context.Context, string, string) (adapters.RepoMeta, error) {
	return adapters.RepoMeta{}, nil
}

func gitIn(t *testing.T, dir string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), "GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@example.com",
		"GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@example.com")
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v\n%s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

func postRelease(t *testing.T, url string) (int, map[string]any) {
	t.Helper()
	resp, err := http.Post(url, "application/json", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var body map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&body)
	return resp.StatusCode, body
}

// vap-dqju.5: the owner stops a chat, then Release pushes the work the job
// left on the host to vapula/released/<id>-<sha8>; the chat is over after it.
func TestReleasePushesAStoppedChatsWorkToABranch(t *testing.T) {
	ctx := context.Background()
	root := t.TempDir()
	pipeline := scheduler.GitPipelineExecutor{JobsDir: filepath.Join(root, "jobs"), ForgeURL: root, Forge: releaseForge{}, ForgeToken: "tok"}
	srv, ts, st := newTestServer(t)
	srv.SetThreadReleaser(pipeline)
	if err := st.CreateThread(ctx, store.Thread{ID: "d-r1", Kind: "direct", Contact: "local", Repo: "org/a"}); err != nil {
		t.Fatal(err)
	}
	item := store.WorkItem{ID: "direct:d-r1", SourceKind: "direct", Repo: "org/a", ExternalID: "d-r1", AgentID: "local",
		PayloadJSON: `{"thread_id":"d-r1"}`}
	if err := st.EnqueueWorkItem(ctx, item, time.Now()); err != nil {
		t.Fatal(err)
	}
	// A chat that is still queued is not released.
	if code, _ := postRelease(t, ts.URL+"/api/threads/d-r1/release"); code != http.StatusConflict {
		t.Fatalf("release of a queued chat = %d, want 409", code)
	}
	if code, _ := postRelease(t, ts.URL+"/api/threads/d-r1/stop"); code != http.StatusOK {
		t.Fatalf("stop = %d", code)
	}
	// Stopped, but the job left nothing on the host.
	if code, body := postRelease(t, ts.URL+"/api/threads/d-r1/release"); code != http.StatusConflict ||
		!strings.Contains(body["error"].(string), "no unpublished work") {
		t.Fatalf("release with no checkout = %d %v, want 409 nothing to release", code, body)
	}

	// The forge, and a held bundle carrying the job's work.
	origin, work, heldDir := filepath.Join(root, "org", "a.git"), filepath.Join(root, "work"), filepath.Join(root, "held-work")
	if err := os.MkdirAll(filepath.Dir(origin), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(heldDir, 0o700); err != nil {
		t.Fatal(err)
	}
	gitIn(t, root, "init", "-q", "--bare", "-b", "main", origin)
	gitIn(t, root, "clone", "-q", origin, work)
	_ = os.WriteFile(filepath.Join(work, "a.txt"), []byte("base\n"), 0o644)
	gitIn(t, work, "add", "a.txt")
	gitIn(t, work, "commit", "-q", "-m", "base")
	gitIn(t, work, "push", "-q", "origin", "HEAD:main")
	fork := gitIn(t, work, "rev-parse", "HEAD")
	_ = os.WriteFile(filepath.Join(work, "a.txt"), []byte("the agent's work\n"), 0o644)
	gitIn(t, work, "commit", "-q", "-am", "work")
	gitIn(t, work, "update-ref", "refs/vapula/held", "HEAD")
	sum := sha256.Sum256([]byte(item.ID))
	gitIn(t, work, "bundle", "create", "-q", filepath.Join(heldDir, fmt.Sprintf("d-r1-%x@%s@t.bundle", sum[:6], fork)), fork+"..refs/vapula/held")

	code, body := postRelease(t, ts.URL+"/api/threads/d-r1/release")
	if code != http.StatusOK {
		t.Fatalf("release = %d %v", code, body)
	}
	branch, _ := body["released_branch"].(string)
	if !strings.HasPrefix(branch, "vapula/released/d-r1-") || body["state"] != "stopped" {
		t.Fatalf("released thread = %v; want state stopped and a vapula/released/d-r1-* branch", body)
	}
	if got := gitIn(t, root, "--git-dir", origin, "show", branch+":a.txt"); got != "the agent's work" {
		t.Fatalf("pushed a.txt = %q", got)
	}
	// The chat is over: a second release, a retry and a message are refused,
	// and the work item does not run again.
	for _, path := range []string{"release", "retry"} {
		if code, _ := postRelease(t, ts.URL+"/api/threads/d-r1/"+path); code != http.StatusConflict {
			t.Fatalf("%s after release = %d, want 409", path, code)
		}
	}
	resp, err := http.Post(ts.URL+"/api/threads/d-r1/messages", "application/json", strings.NewReader(`{"text":"more"}`))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("message after release = %d, want 409", resp.StatusCode)
	}
	if _, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 1}, time.Minute, time.Now()); ok || err != nil {
		t.Fatalf("the released work item was claimable again (ok=%v err=%v)", ok, err)
	}
}
