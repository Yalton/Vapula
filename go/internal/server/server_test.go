package server

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/cookiejar"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/store"
)

func newTestServer(t *testing.T, opts ...Option) (*Server, *httptest.Server, *store.Store) {
	t.Helper()
	tmp := t.TempDir()
	uiDir := filepath.Join(tmp, "ui")
	if err := os.MkdirAll(uiDir, 0o755); err != nil {
		t.Fatalf("mkdir ui: %v", err)
	}
	_ = os.WriteFile(filepath.Join(uiDir, "index.html"), []byte("<!doctype html><div id='root'></div>"), 0o644)

	st, err := store.Open(filepath.Join(tmp, "vapula.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	t.Cleanup(func() { _ = st.Close() })

	cfg := config.Config{
		ListenAddr: "127.0.0.1:0",
		StateDir:   tmp,
		DBPath:     filepath.Join(tmp, "vapula.db"),
		UIDir:      uiDir,
	}
	srv := New(cfg, st, opts...)
	ts := httptest.NewServer(srv.Handler())
	t.Cleanup(ts.Close)
	return srv, ts, st
}

func TestHealthzAuthSettingsOptimisticLockAndUI(t *testing.T) {
	_, ts, _ := newTestServer(t, WithPassword("s3cr3t"))

	// 1. /healthz works unauthenticated and returns X-Request-Id.
	resp, err := http.Get(ts.URL + "/healthz")
	if err != nil {
		t.Fatalf("GET /healthz: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || resp.Header.Get(adapters.RequestIDHeader) == "" {
		t.Fatalf("healthz status=%d reqid=%q", resp.StatusCode, resp.Header.Get(adapters.RequestIDHeader))
	}

	// 2. /api/settings rejected 401 before login.
	unauth, _ := http.Get(ts.URL + "/api/settings")
	unauth.Body.Close()
	if unauth.StatusCode != http.StatusUnauthorized {
		t.Fatalf("unauth status = %d, want 401", unauth.StatusCode)
	}

	// 3. Login with cookie jar.
	jar, _ := cookiejar.New(nil)
	client := &http.Client{Jar: jar}
	loginResp, err := client.Post(ts.URL+"/login", "application/json", strings.NewReader(`{"password":"s3cr3t"}`))
	if err != nil || loginResp.StatusCode != http.StatusOK {
		t.Fatalf("login failed: %v status=%v", err, loginResp)
	}
	loginResp.Body.Close()

	// 4. PUT /api/settings succeeds on version 1 -> bumps to 2, rejects stale version 1 with 409.
	// The agent is new, so the server gives it its id from the handle.
	body := `{"version":1,"settings":{"version":1,"agents":[{"id":"","name":"Local","handle":"local","avatar":"","engine":{"runtime":"opencode","provider":"local","model":"m1"},"modes":["direct","tickets"],"archived":false,"max_concurrent":2}],"fleet":{"usage_threshold":80,"local_endpoint":""}}}`
	putReq, _ := http.NewRequest(http.MethodPut, ts.URL+"/api/settings", strings.NewReader(body))
	putResp, err := client.Do(putReq)
	if err != nil || putResp.StatusCode != http.StatusOK {
		t.Fatalf("PUT settings: err=%v status=%d", err, putResp.StatusCode)
	}
	putResp.Body.Close()

	staleReq, _ := http.NewRequest(http.MethodPut, ts.URL+"/api/settings", strings.NewReader(body))
	staleResp, _ := client.Do(staleReq)
	staleResp.Body.Close()
	if staleResp.StatusCode != http.StatusConflict {
		t.Fatalf("stale PUT status = %d, want 409", staleResp.StatusCode)
	}

	// 5. GET /api/contacts reflects saved agent.
	cResp, err := client.Get(ts.URL + "/api/contacts")
	if err != nil {
		t.Fatalf("GET contacts: %v", err)
	}
	defer cResp.Body.Close()
	var contacts []Contact
	if err := json.NewDecoder(cResp.Body).Decode(&contacts); err != nil || len(contacts) != 1 || contacts[0].ID != "local" {
		t.Fatalf("contacts = %+v, err=%v", contacts, err)
	}

	// 6. SPA UI served at root and client-side route.
	uiResp, err := http.Get(ts.URL + "/projects")
	if err != nil {
		t.Fatalf("GET /projects: %v", err)
	}
	defer uiResp.Body.Close()
	html, _ := io.ReadAll(uiResp.Body)
	if uiResp.StatusCode != http.StatusOK || !strings.Contains(string(html), "id='root'") {
		t.Fatalf("UI response status=%d body=%q", uiResp.StatusCode, string(html))
	}
}

func TestThreadSSEStreamReceivesInitialAndPublishedEvents(t *testing.T) {
	srv, ts, st := newTestServer(t)
	ctx := context.Background()
	if err := st.CreateThread(ctx, store.Thread{ID: "t-1", Kind: "direct", Contact: "local", Repo: "org/a"}); err != nil {
		t.Fatalf("CreateThread: %v", err)
	}

	streamCtx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	req, _ := http.NewRequestWithContext(streamCtx, http.MethodGet, ts.URL+"/api/threads/t-1/stream?after=0", nil)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET stream: %v", err)
	}
	defer resp.Body.Close()

	sc := bufio.NewScanner(resp.Body)
	if !sc.Scan() {
		t.Fatal("expected initial thread SSE frame")
	}
	if !strings.Contains(sc.Text(), `"type":"thread"`) {
		t.Fatalf("first frame = %q, want type:thread", sc.Text())
	}

	srv.Hub().Publish("t-1", map[string]any{"type": "event", "seq": 1, "event": map[string]any{"id": "e1"}})
	for sc.Scan() {
		if strings.Contains(sc.Text(), `"type":"event"`) {
			return
		}
	}
	t.Fatal("did not receive published SSE event frame")
}
