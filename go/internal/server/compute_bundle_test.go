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
		s.vapulaCfg = VapulaConfig{
			APIClients: []VapulaAPIClient{{Name: "ops", TokenSHA256: sum("ops-tok"), MayRunCompute: true}},
			Compute: VapulaComputeConfig{Enabled: true, RunnerBundleDir: bundle, Runners: []VapulaComputeRunner{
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
