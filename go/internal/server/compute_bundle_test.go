package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// The pool listing says which hosts run the runner and images deployed last
// (vap-mqap): a host reporting other hashes is stale, one reporting none is
// unknown, and a new deploy is seen without a restart.
func TestThePoolShowsHostsWithAnOlderRunnerAsStale(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	sum := func(tok string) string { s := sha256.Sum256([]byte(tok)); return hex.EncodeToString(s[:]) }
	bundle := t.TempDir()
	write := func(name, v string) {
		if err := os.WriteFile(filepath.Join(bundle, name), []byte(v+"\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	write("runner.sha256", "code-new")
	write("images.sha256", "img-1")
	secret := "0123456789abcdef0123456789abcdef"
	srv := New(config.Config{StateDir: t.TempDir()}, st, WithPassword("s3cr3t"), func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{
			APIClients: []hostconfig.VapulaAPIClient{{Name: "ops", TokenSHA256: sum("ops-tok"), MayRunCompute: true}},
			Compute: hostconfig.VapulaComputeConfig{Enabled: true, RunnerBundleDir: bundle, Runners: []hostconfig.VapulaComputeRunner{
				{Name: "a", TokenSHA256: sum("a-tok"), TicketSecret: secret},
				{Name: "b", TokenSHA256: sum("b-tok"), TicketSecret: secret},
				{Name: "c", TokenSHA256: sum("c-tok"), TicketSecret: secret},
			}},
		}
		s.auth.AddBearerHash(sum("ops-tok"), "ops")
	})
	call := func(method, path, token, body string) (int, []byte) {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		return w.Code, w.Body.Bytes()
	}
	for tok, body := range map[string]string{
		"a-tok": `{"data_url":"http://a:8788","cores":4,"version":"0.1","code_hash":"code-new","images_hash":"img-1"}`,
		"b-tok": `{"data_url":"http://b:8788","cores":4,"code_hash":"code-old","images_hash":"img-0"}`,
		"c-tok": `{"data_url":"http://c:8788","cores":4,"runner_version":"0.1"}`,
	} {
		if code, out := call(http.MethodPost, "/api/v1/compute/hosts/register", tok, body); code != http.StatusOK {
			t.Fatalf("register %s: %d %s", tok, code, out)
		}
	}
	list := func() map[string]computeHostState {
		code, out := call(http.MethodGet, "/api/v1/compute/pool", "ops-tok", "")
		if code != http.StatusOK {
			t.Fatalf("pool: %d %s", code, out)
		}
		var body struct {
			Hosts []computeHostState `json:"hosts"`
		}
		if err := json.Unmarshal(out, &body); err != nil {
			t.Fatal(err)
		}
		got := map[string]computeHostState{}
		for _, h := range body.Hosts {
			got[h.Name] = h
		}
		return got
	}
	got := list()
	if h := got["a"]; h.Runner != "current" || h.Images != "current" || h.RunnerVersion != "0.1" {
		t.Fatalf("a = %+v; want current, current, version 0.1 from the old key", h)
	}
	if h := got["b"]; h.Runner != "stale" || h.Images != "stale" {
		t.Fatalf("b = %+v; want stale", h)
	}
	if h := got["c"]; h.Runner != "unknown" || h.Images != "unknown" {
		t.Fatalf("c = %+v; want unknown (an older runner reports no hash)", h)
	}
	write("runner.sha256", "code-newer")
	if h := list()["a"]; h.Runner != "stale" || h.Images != "current" {
		t.Fatalf("after a deploy a = %+v; want runner stale, images current", h)
	}
}

// A runner learns the wanted hashes from its heartbeat answer, downloads the
// bundle with its own token, and reports a failed update (vap-mqap.2).
func TestRunnersGetTheBundleAndTheWantedHashesFromTheController(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	sum := func(tok string) string { s := sha256.Sum256([]byte(tok)); return hex.EncodeToString(s[:]) }
	bundle := t.TempDir()
	secret := "0123456789abcdef0123456789abcdef"
	srv := New(config.Config{StateDir: t.TempDir()}, st, WithPassword("s3cr3t"), func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{
			APIClients: []hostconfig.VapulaAPIClient{{Name: "ops", TokenSHA256: sum("ops-tok"), MayRunCompute: true}},
			Compute: hostconfig.VapulaComputeConfig{Enabled: true, RunnerBundleDir: bundle, Runners: []hostconfig.VapulaComputeRunner{
				{Name: "a", TokenSHA256: sum("a-tok"), TicketSecret: secret},
			}},
		}
		s.auth.AddBearerHash(sum("ops-tok"), "ops")
	})
	call := func(method, path, token, body string) (int, []byte) {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		return w.Code, w.Body.Bytes()
	}
	if code, out := call(http.MethodPost, "/api/v1/compute/hosts/register", "a-tok", `{"cores":4,"code_hash":"old"}`); code != http.StatusOK {
		t.Fatalf("register: %d %s", code, out)
	}
	beat := func(body string) map[string]any {
		code, out := call(http.MethodPost, "/api/v1/compute/hosts/heartbeat", "a-tok", body)
		if code != http.StatusOK {
			t.Fatalf("heartbeat: %d %s", code, out)
		}
		var answer map[string]any
		if err := json.Unmarshal(out, &answer); err != nil {
			t.Fatal(err)
		}
		return answer
	}
	if answer := beat(`{}`); answer["runner"] != nil {
		t.Fatalf("answer with nothing deployed = %v; want no runner", answer)
	}
	if code, _ := call(http.MethodGet, "/api/v1/compute/runner/bundle", "a-tok", ""); code != http.StatusNotFound {
		t.Fatalf("bundle with nothing deployed: %d; want 404", code)
	}

	for name, v := range map[string]string{"runner.sha256": "new\n", "images.sha256": "img\n", "runner.tar.gz": "tarball"} {
		if err := os.WriteFile(filepath.Join(bundle, name), []byte(v), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	want := map[string]any{"code_hash": "new", "images_hash": "img"}
	if got, _ := beat(`{}`)["runner"].(map[string]any); got["code_hash"] != want["code_hash"] || got["images_hash"] != want["images_hash"] {
		t.Fatalf("runner in answer = %v; want %v", got, want)
	}
	if code, out := call(http.MethodGet, "/api/v1/compute/runner/bundle", "a-tok", ""); code != http.StatusOK || string(out) != "tarball" {
		t.Fatalf("bundle: %d %q", code, out)
	}
	if code, out := call(http.MethodGet, "/api/v1/compute/runner/bundle?code_hash=new", "a-tok", ""); code != http.StatusOK || string(out) != "tarball" {
		t.Fatalf("bundle for the deployed hash: %d %q", code, out)
	}
	if code, _ := call(http.MethodGet, "/api/v1/compute/runner/bundle?code_hash=older", "a-tok", ""); code != http.StatusConflict {
		t.Fatalf("bundle for a hash no longer deployed: %d; want 409", code)
	}
	for _, tok := range []string{"ops-tok", "wrong"} {
		if code, _ := call(http.MethodGet, "/api/v1/compute/runner/bundle", tok, ""); code != http.StatusUnauthorized {
			t.Fatalf("bundle with %s: %d; want 401 (runner tokens only)", tok, code)
		}
	}

	errorOf := func() string {
		_, out := call(http.MethodGet, "/api/v1/compute/pool", "ops-tok", "")
		var body struct {
			Hosts []computeHostState `json:"hosts"`
		}
		if err := json.Unmarshal(out, &body); err != nil || len(body.Hosts) != 1 {
			t.Fatalf("pool: %v %s", err, out)
		}
		return body.Hosts[0].UpdateError
	}
	beat(`{"update_error":"install.sh exited 1"}`)
	if got := errorOf(); got != "install.sh exited 1" {
		t.Fatalf("update_error = %q", got)
	}
	beat(`{}`)
	if got := errorOf(); got != "" {
		t.Fatalf("update_error after a clean heartbeat = %q; want it cleared", got)
	}
}
