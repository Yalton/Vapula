package catalog

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

const fakeToken = "secret-read-token-123"

// fakeGitea is a Gitea API with a few repositories. It records each
// request, and refuses any that lacks the token or is not a GET.
type fakeGitea struct {
	t        *testing.T
	mu       sync.Mutex
	requests []string
	// status, when set, answers every repository read with it.
	status  int
	archive []byte
	file    []byte
	// hold, when set, keeps an archive request open until it is closed.
	hold chan struct{}
	// slow delays a raw file answer.
	slow time.Duration
}

func (f *fakeGitea) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	f.requests = append(f.requests, r.Method+" "+r.URL.RequestURI())
	f.mu.Unlock()
	if r.Method != http.MethodGet {
		f.t.Errorf("catalog sent %s %s", r.Method, r.URL)
	}
	if r.Header.Get("Authorization") != "token "+fakeToken {
		http.Error(w, "no token", http.StatusUnauthorized)
		return
	}
	p := r.URL.EscapedPath()
	reply := func(v any) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(v)
	}
	repo := func(full string, archived bool, updated ...string) map[string]any {
		at := "2026-12-01T00:00:00Z"
		if len(updated) > 0 {
			at = updated[0]
		}
		return map[string]any{"full_name": full, "default_branch": "main", "archived": archived,
			"description": "about " + full, "language": "Go", "topics": nil, "updated_at": at}
	}
	// Contents, trees, files and archives are served for every repository,
	// so only the catalog's own checks keep a repository out.
	switch {
	case p == "/api/v1/users/alice":
		reply(map[string]int{"id": 1})
	case p == "/api/v1/orgs/acme": // an organisation: /users/acme is 404
		reply(map[string]int{"id": 2})
	case p == "/api/v1/repos/search":
		// The forge honours uid; a stray result of another owner is still dropped.
		switch r.URL.Query().Get("uid") {
		case "1":
			reply(map[string]any{"data": []any{repo("alice/tool", false), repo("alice/old", true), repo("mallory/tool", false)}})
		case "2":
			reply(map[string]any{"data": []any{repo("Acme/lib", false, "2026-12-05T00:00:00Z")}})
		default:
			reply(map[string]any{"data": []any{repo("mallory/tool", false)}})
		}
	case f.status != 0:
		http.Error(w, "upstream says no "+fakeToken, f.status)
	case p == "/api/v1/repos/alice/tool":
		reply(repo("alice/tool", false))
	case p == "/api/v1/repos/alice/old":
		reply(repo("alice/old", true))
	case p == "/api/v1/repos/alice/moved":
		reply(repo("mallory/moved", false)) // renamed into another owner
	case strings.HasSuffix(p, "/contents"):
		reply([]map[string]string{{"name": "src", "type": "dir"}, {"name": "README.txt", "type": "file"},
			{"name": "readme.MD", "type": "file"}, {"name": "go.mod", "type": "file"}})
	case strings.HasSuffix(p, "/raw/redir-same"):
		http.Redirect(w, r, "/api/v1/repos/ALICE/Tool/raw/real?ref=main", http.StatusFound)
	case strings.HasSuffix(p, "/raw/redir-repo"):
		http.Redirect(w, r, "/api/v1/repos/alice/secret/raw/x", http.StatusFound)
	case strings.HasSuffix(p, "/raw/redir-host"):
		http.Redirect(w, r, "http://elsewhere.invalid/api/v1/repos/alice/tool/raw/x", http.StatusFound)
	case strings.HasSuffix(p, "/raw/redir-api"):
		http.Redirect(w, r, "/api/v1/user", http.StatusFound)
	case strings.Contains(p, "/git/trees/"):
		page := r.URL.Query().Get("page")
		reply(map[string]any{"truncated": page == "1" || page == "2", "tree": []map[string]string{
			{"path": "a" + page, "type": "blob"}, {"path": "dir" + page, "type": "tree"}, {"path": "b" + page, "type": "blob"}}})
	case strings.Contains(p, "/raw/"):
		if f.slow > 0 {
			time.Sleep(f.slow)
		}
		_, _ = w.Write(f.file)
	case strings.Contains(p, "/archive/"):
		if f.hold != nil {
			<-f.hold
		}
		_, _ = w.Write(f.archive)
	default:
		http.NotFound(w, r)
	}
}

func (f *fakeGitea) seen() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.requests...)
}

type fixture struct {
	h     *Handler
	gitea *fakeGitea
	srv   *httptest.Server
	logs  []string
}

func newFixture(t *testing.T, limits Limits) *fixture {
	t.Helper()
	fx := &fixture{gitea: &fakeGitea{t: t, file: []byte("hello\n"), archive: []byte("tarball")}}
	up := httptest.NewServer(fx.gitea)
	t.Cleanup(up.Close)
	h, err := New(adapters.NewForgejoCatalog(up.URL, fakeToken), []string{"alice", "acme"}, limits)
	if err != nil {
		t.Fatal(err)
	}
	h.SpoolDir = t.TempDir()
	var mu sync.Mutex
	h.Log = func(line string) { mu.Lock(); fx.logs = append(fx.logs, line); mu.Unlock() }
	fx.h = h
	fx.srv = httptest.NewServer(h)
	t.Cleanup(fx.srv.Close)
	return fx
}

func (fx *fixture) do(t *testing.T, method, path string) (int, string, http.Header) {
	t.Helper()
	req, _ := http.NewRequest(method, fx.srv.URL+path, nil)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if strings.Contains(string(body), fakeToken) {
		t.Fatalf("%s %s: the token is in the response", method, path)
	}
	for k, vs := range resp.Header {
		for _, v := range vs {
			if strings.Contains(v, fakeToken) {
				t.Fatalf("%s %s: the token is in header %s", method, path, k)
			}
		}
	}
	return resp.StatusCode, string(body), resp.Header
}

func TestUsageAndHealth(t *testing.T) {
	fx := newFixture(t, DefaultLimits())
	for _, p := range []string{"/", "/help"} {
		if code, body, _ := fx.do(t, "GET", p); code != 200 || !strings.Contains(body, "GET /search?q=TEXT") {
			t.Errorf("%s: %d %q", p, code, body)
		}
	}
	if code, body, _ := fx.do(t, "GET", "/health"); code != 200 || !strings.Contains(body, `"ok": true`) {
		t.Errorf("/health: %d %q", code, body)
	}
	if code, body, _ := fx.do(t, "GET", "/nope"); code != 404 || !strings.Contains(body, "unknown route") {
		t.Errorf("/nope: %d %q", code, body)
	}
}

// Search lists only the owners' repositories (owner names match in any
// case), never an archived one, and asks the forge for 20 non-archived.
func TestSearchKeepsToTheOwnersAndLeavesArchivedOut(t *testing.T) {
	fx := newFixture(t, DefaultLimits())
	code, body, _ := fx.do(t, "GET", "/search?q=tool")
	if code != 200 {
		t.Fatalf("%d %s", code, body)
	}
	var got []SearchResult
	if err := json.Unmarshal([]byte(body), &got); err != nil {
		t.Fatal(err)
	}
	// Newest first across the owners.
	if len(got) != 2 || got[0].Repo != "Acme/lib" || got[1].Repo != "alice/tool" {
		t.Fatalf("search = %+v", got)
	}
	if got[1].Topics == nil || got[1].DefaultBranch != "main" || got[1].Description != "about alice/tool" {
		t.Errorf("result fields %+v", got[1])
	}
	searches := 0
	for _, req := range fx.gitea.seen() {
		if !strings.HasPrefix(req, "GET /api/v1/repos/search?") {
			continue
		}
		searches++
		q, _ := url.ParseQuery(strings.SplitN(req, "?", 2)[1])
		if q.Get("limit") != "20" || q.Get("archived") != "false" || q.Get("q") != "tool" || q.Get("exclusive") != "true" || q.Get("uid") == "" {
			t.Errorf("forge search query %v", q)
		}
	}
	if searches != 2 {
		t.Errorf("%d forge searches, want one per owner", searches)
	}
	for _, p := range []string{"/search", "/search?q=" + strings.Repeat("x", 101)} {
		if code, _, _ := fx.do(t, "GET", p); code != 400 {
			t.Errorf("%s: %d, want 400", p, code)
		}
	}
}

// A repository outside the owners, archived, or renamed into another owner
// is answered exactly like a missing one, on every repository route.
func TestRepositoriesOutsideTheCatalogAreNotFound(t *testing.T) {
	fx := newFixture(t, DefaultLimits())
	for _, repo := range []string{"mallory/tool", "alice/old", "alice/moved", "alice/missing"} {
		for _, route := range []string{"/readme", "/tree", "/archive", "/file"} {
			code, body, _ := fx.do(t, "GET", route+"?repo="+repo+"&path=go.mod")
			if code != 404 || !strings.Contains(body, `"not found"`) {
				t.Errorf("%s %s: %d %s", route, repo, code, body)
			}
		}
	}
	for _, req := range fx.gitea.seen() {
		if strings.Contains(req, "mallory/tool") {
			t.Errorf("a repository of another owner reached the forge: %s", req)
		}
	}
}

func TestReadmeTreeFileAndArchive(t *testing.T) {
	fx := newFixture(t, Limits{Search: 20, Tree: 3, File: 64, Archive: 64})
	if code, body, _ := fx.do(t, "GET", "/readme?repo=alice/tool"); code != 200 || body != "hello\n" {
		t.Fatalf("/readme: %d %q", code, body)
	}
	if !containsPrefix(fx.gitea.seen(), "GET /api/v1/repos/alice/tool/raw/readme.MD?ref=main") {
		t.Errorf("README.md is not preferred: %v", fx.gitea.seen())
	}
	code, body, _ := fx.do(t, "GET", "/tree?repo=alice/tool")
	var tree Tree
	if err := json.Unmarshal([]byte(body), &tree); code != 200 || err != nil {
		t.Fatalf("/tree: %d %s", code, body)
	}
	if strings.Join(tree.Paths, ",") != "a1,b1,a2" || !tree.Truncated || tree.Ref != "main" {
		t.Errorf("tree = %+v", tree)
	}
	code, body, hdr := fx.do(t, "GET", "/file?repo=alice/tool&path=/docs/a%20b.md&ref=v1.2/x")
	if code != 200 || body != "hello\n" || hdr.Get("Content-Type") != "text/plain; charset=utf-8" {
		t.Fatalf("/file: %d %q", code, body)
	}
	if !containsPrefix(fx.gitea.seen(), "GET /api/v1/repos/alice/tool/raw/docs/a%20b.md?ref=v1.2%2Fx") {
		t.Errorf("file request %v", fx.gitea.seen())
	}
	code, body, hdr = fx.do(t, "GET", "/archive?repo=alice/tool&ref=v1")
	if code != 200 || body != "tarball" || hdr.Get("Content-Type") != "application/gzip" {
		t.Fatalf("/archive: %d %q", code, body)
	}
	if !containsPrefix(fx.gitea.seen(), "GET /api/v1/repos/alice/tool/archive/v1.tar.gz") {
		t.Errorf("archive request %v", fx.gitea.seen())
	}
}

func TestSizeLimits(t *testing.T) {
	old := spoolAbove
	spoolAbove = 8 // archives above 8 bytes go through a temporary file
	t.Cleanup(func() { spoolAbove = old })
	fx := newFixture(t, Limits{Search: 20, Tree: 10, File: 4, Archive: 16})
	if code, body, _ := fx.do(t, "GET", "/file?repo=alice/tool&path=x"); code != 413 || !strings.Contains(body, "larger than 4 bytes") {
		t.Errorf("file over the limit: %d %s", code, body)
	}
	fx.gitea.archive = []byte("0123456789abcdef")
	if code, body, _ := fx.do(t, "GET", "/archive?repo=alice/tool"); code != 200 || body != "0123456789abcdef" {
		t.Errorf("archive at the limit: %d %q", code, body)
	}
	fx.gitea.archive = []byte("0123456789abcdefg")
	if code, body, _ := fx.do(t, "GET", "/archive?repo=alice/tool"); code != 413 || !strings.Contains(body, "larger than 16 bytes") {
		t.Errorf("archive over the limit: %d %s", code, body)
	}
	if d := DefaultLimits(); d.Search != 20 || d.Tree != 5000 || d.File != 2<<20 || d.Archive != 100<<20 {
		t.Errorf("default limits %+v", d)
	}
}

func TestOnlyGET(t *testing.T) {
	fx := newFixture(t, DefaultLimits())
	for _, m := range []string{"POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"} {
		code, body, hdr := fx.do(t, m, "/search?q=tool")
		if code != 405 || hdr.Get("Allow") != "GET" || (m != "HEAD" && !strings.Contains(body, "GET only")) {
			t.Errorf("%s: %d %q", m, code, body)
		}
	}
	if n := len(fx.gitea.seen()); n != 0 {
		t.Errorf("%d requests reached the forge", n)
	}
}

func TestRefAndPathValidation(t *testing.T) {
	fx := newFixture(t, DefaultLimits())
	bad := map[string]string{
		"/tree?repo=alice":                         "repo must be OWNER/NAME",
		"/tree?repo=alice/a/b":                     "repo must be OWNER/NAME",
		"/tree?repo=alice/..x":                     "repo must be OWNER/NAME",
		"/tree?repo=alice/tool%0A":                 "repo must be OWNER/NAME",
		"/tree?repo=alice/tool&ref=a..b":           "invalid ref",
		"/tree?repo=alice/tool&ref=a%20b":          "invalid ref",
		"/tree?repo=alice/tool&ref=" + longRef():   "invalid ref",
		"/file?repo=alice/tool":                    "invalid path",
		"/file?repo=alice/tool&path=a/../b":        "invalid path",
		"/file?repo=alice/tool&path=a%5Cb":         "invalid path",
		"/file?repo=alice/tool&path=" + longPath(): "invalid path",
	}
	for p, want := range bad {
		if code, body, _ := fx.do(t, "GET", p); code != 400 || !strings.Contains(body, want) {
			t.Errorf("%s: %d %s, want 400 %q", p, code, body, want)
		}
	}
	if n := len(fx.gitea.seen()); n != 0 {
		t.Errorf("%d invalid requests reached the forge", n)
	}
}

func TestUpstreamErrorsAreMapped(t *testing.T) {
	for status, want := range map[int]string{401: "404 not found", 403: "404 not found", 404: "404 not found",
		500: "502 gitea returned 500", 429: "502 gitea returned 429"} {
		fx := newFixture(t, DefaultLimits())
		fx.gitea.status = status
		code, body, _ := fx.do(t, "GET", "/tree?repo=alice/tool")
		var e map[string]string
		_ = json.Unmarshal([]byte(body), &e)
		if strconv.Itoa(code)+" "+e["error"] != want {
			t.Errorf("upstream %d: %d %s, want %s", status, code, body, want)
		}
	}
	// A forge that is down.
	h, _ := New(adapters.NewForgejoCatalog("http://127.0.0.1:1", fakeToken), []string{"alice"}, DefaultLimits())
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("GET", "/search?q=x", nil))
	if rec.Code != 502 || !strings.Contains(rec.Body.String(), "gitea unavailable") {
		t.Errorf("forge down: %d %s", rec.Code, rec.Body)
	}
}

// The token never reaches a response (checked on every request above) or
// the request log.
func TestTheTokenIsNeverLogged(t *testing.T) {
	fx := newFixture(t, DefaultLimits())
	fx.gitea.status = 500
	fx.do(t, "GET", "/tree?repo=alice/tool")
	fx.do(t, "GET", "/search?q=tool")
	if len(fx.logs) != 2 {
		t.Fatalf("log lines %v", fx.logs)
	}
	for _, line := range fx.logs {
		if strings.Contains(line, fakeToken) {
			t.Fatalf("token logged: %s", line)
		}
	}
}

func TestNoOwnersNoCatalog(t *testing.T) {
	if _, err := New(adapters.NewForgejoCatalog("http://x", fakeToken), []string{" ", ""}, DefaultLimits()); err == nil {
		t.Fatal("a catalog with no owners was built")
	}
}

func containsPrefix(list []string, prefix string) bool {
	for _, s := range list {
		if strings.HasPrefix(s, prefix) {
			return true
		}
	}
	return false
}

func longRef() string  { return strings.Repeat("r", 201) }
func longPath() string { return strings.Repeat("p", 501) }

// Each owner is searched on its own, owner ids are read once, and the merged
// list is capped at the limit (vap-y6sk review).
func TestSearchAsksEachOwnerAndCapsTheMergedList(t *testing.T) {
	fx := newFixture(t, Limits{Search: 1, Tree: 10, File: 64, Archive: 64})
	for i := 0; i < 2; i++ {
		code, body, _ := fx.do(t, "GET", "/search?q=tool")
		var got []SearchResult
		if err := json.Unmarshal([]byte(body), &got); code != 200 || err != nil || len(got) != 1 || got[0].Repo != "Acme/lib" {
			t.Fatalf("search %d: %d %s", i, code, body)
		}
	}
	lookups := 0
	for _, req := range fx.gitea.seen() {
		if strings.HasPrefix(req, "GET /api/v1/users/") || strings.HasPrefix(req, "GET /api/v1/orgs/") {
			lookups++
		}
	}
	if lookups != 3 { // alice; acme as a user (404), then as an org
		t.Errorf("%d owner lookups over two searches, want 3: %v", lookups, fx.gitea.seen())
	}
}

// A redirect is followed only within the same repository on the forge's own
// host; any other answers 502 and is never fetched.
func TestRedirectsStayInTheRepository(t *testing.T) {
	fx := newFixture(t, DefaultLimits())
	if code, body, _ := fx.do(t, "GET", "/file?repo=alice/tool&path=redir-same"); code != 200 || body != "hello\n" {
		t.Errorf("same-repository redirect: %d %q", code, body)
	}
	for _, p := range []string{"redir-repo", "redir-host", "redir-api"} {
		code, body, _ := fx.do(t, "GET", "/file?repo=alice/tool&path="+p)
		if code != 502 || !strings.Contains(body, "redirect refused") {
			t.Errorf("%s: %d %s", p, code, body)
		}
	}
	for _, req := range fx.gitea.seen() {
		if strings.Contains(req, "alice/secret") || strings.HasPrefix(req, "GET /api/v1/user?") || req == "GET /api/v1/user" {
			t.Errorf("a refused redirect was fetched: %s", req)
		}
	}
}

// At most two archives are fetched at once; a third waits briefly, then gets 503.
func TestArchivesAreLimitedToTwoAtOnce(t *testing.T) {
	fx := newFixture(t, DefaultLimits())
	fx.gitea.hold = make(chan struct{})
	fx.h.ArchiveWait = 50 * time.Millisecond
	var wg sync.WaitGroup
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); fx.do(t, "GET", "/archive?repo=alice/tool") }()
	}
	deadline := time.Now().Add(5 * time.Second)
	for len(fx.h.archives) < 2 && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	code, body, _ := fx.do(t, "GET", "/archive?repo=alice/tool")
	close(fx.gitea.hold)
	wg.Wait()
	if code != 503 || !strings.Contains(body, "busy") {
		t.Fatalf("third archive: %d %s", code, body)
	}
	if code, _, _ := fx.do(t, "GET", "/archive?repo=alice/tool"); code != 200 {
		t.Errorf("after the others finished: %d", code)
	}
}

// A request is bounded as a whole.
func TestRequestsHaveADeadline(t *testing.T) {
	old := requestTimeout
	requestTimeout = 50 * time.Millisecond
	t.Cleanup(func() { requestTimeout = old })
	fx := newFixture(t, DefaultLimits())
	fx.gitea.slow = 500 * time.Millisecond
	if code, body, _ := fx.do(t, "GET", "/file?repo=alice/tool&path=x"); code != 502 || !strings.Contains(body, "timeout") {
		t.Errorf("slow forge: %d %s", code, body)
	}
}

// Stopping at the tree limit while the forge had more pages reports
// truncated; a tree that ends exactly at the limit does not.
func TestTreeAtTheLimitIsTruncatedOnlyWhenTheForgeHadMore(t *testing.T) {
	for limit, want := range map[int]bool{4: true, 6: false} {
		fx := newFixture(t, Limits{Search: 20, Tree: limit, File: 64, Archive: 64})
		_, body, _ := fx.do(t, "GET", "/tree?repo=alice/tool")
		var tree Tree
		if err := json.Unmarshal([]byte(body), &tree); err != nil || len(tree.Paths) != limit || tree.Truncated != want {
			t.Errorf("limit %d: %s, want truncated %v", limit, body, want)
		}
	}
}
