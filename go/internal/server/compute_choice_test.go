package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// The router sends a run only to a host whose runner takes a run of that size: the cpus and
// memory of one run that each runner reports when it registers (vap-lxkw).
func TestComputeRunGoesOnlyToARunnerThatTakesItsSize(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	clientSum := sha256.Sum256([]byte("client-tok"))
	runners := []hostconfig.VapulaComputeRunner{}
	for _, name := range []string{"small", "big", "old"} {
		sum := sha256.Sum256([]byte(name + "-tok"))
		runners = append(runners, hostconfig.VapulaComputeRunner{Name: name, TokenSHA256: hex.EncodeToString(sum[:]),
			TicketSecret: "0123456789abcdef0123456789abcdef"})
	}
	srv := New(config.Config{StateDir: t.TempDir()}, st, func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{
			APIClients: []hostconfig.VapulaAPIClient{{Name: "cli", TokenSHA256: hex.EncodeToString(clientSum[:])}},
			Compute:    hostconfig.VapulaComputeConfig{Enabled: true, Runners: runners},
		}
		s.auth.AddBearerHash(hex.EncodeToString(clientSum[:]), "cli")
	})
	call := func(path, token, body string) (int, map[string]any) {
		req := httptest.NewRequest(http.MethodPost, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		var answer map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &answer)
		return w.Code, answer
	}
	// No runner has registered yet, as right after a vapulad restart: waiting
	// can mend that, so the answer says "no host free" and when to ask again,
	// and `vapula run --wait` keeps waiting instead of exiting 69 (vap-4x5r).
	req := httptest.NewRequest(http.MethodPost, "/api/v1/compute/runs", bytes.NewBufferString(`{"request":{},"requires":["go"]}`))
	req.Header.Set("Authorization", "Bearer client-tok")
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, req)
	var none map[string]any
	_ = json.Unmarshal(rec.Body.Bytes(), &none)
	if rec.Code != http.StatusServiceUnavailable || none["reason"] != "no host free" || rec.Header().Get("Retry-After") == "" {
		t.Fatalf("no runner registered: got %d %v Retry-After=%q, want 503 no host free", rec.Code, none, rec.Header().Get("Retry-After"))
	}
	register := func(name, body string) {
		if code, answer := call("/api/v1/compute/hosts/register", name+"-tok", body); code != http.StatusOK {
			t.Fatalf("register %s: %d %v", name, code, answer)
		}
	}
	// small has the most cores to give, so it would win on free cores alone.
	register("small", `{"data_url":"http://small:8788","labels":["go"],"cores":16,"memory_mb":65536,
		"max_runs":2,"max_run_cpus":4,"max_run_memory_bytes":8589934592}`)
	register("big", `{"data_url":"http://big:8788","labels":["go"],"cores":12,"memory_mb":65536,
		"max_runs":2,"max_run_cpus":8,"max_run_memory_bytes":34359738368}`)
	lease := func(request string) (int, map[string]any) {
		return call("/api/v1/compute/runs", "client-tok", `{"request":`+request+`,"requires":["go"],"dry_run":true}`)
	}

	for _, tc := range []struct{ request, host string }{
		{`{"cpus":4}`, "small"},
		{`{"cpus":8}`, "big"},
		{`{"cpus":2,"memory":"16g"}`, "big"},
		{`{}`, "small"},
	} {
		code, answer := lease(tc.request)
		if code != http.StatusCreated || answer["host"] != tc.host {
			t.Fatalf("request %s: got %d %v, want host %s", tc.request, code, answer, tc.host)
		}
	}
	// "old" is configured but has not registered: it may take a run too large
	// for the others once it does, so the client is told to wait.
	if code, answer := lease(`{"cpus":12}`); code != http.StatusServiceUnavailable || answer["reason"] != "no host free" {
		t.Fatalf("cpus 12 before old registers: got %d %v, want 503 no host free", code, answer)
	}
	if code, answer := lease(`{"cpus":"eight"}`); code != http.StatusBadRequest {
		t.Fatalf("cpus as a word: got %d %v, want 400", code, answer)
	}

	// A runner from before the limits says none; the router cannot tell, so it may get the run.
	register("old", `{"data_url":"http://old:8788","labels":["go"],"cores":32,"memory_mb":65536}`)
	if code, answer := lease(`{"cpus":12}`); code != http.StatusCreated || answer["host"] != "old" {
		t.Fatalf("cpus 12 with an old runner: got %d %v, want host old", code, answer)
	}
	// With every configured runner registered, a run no host can take fails at
	// once instead of waiting out --wait: too large, a label no host has, or a
	// pin to a host without the labels.
	register("old", `{"data_url":"http://old:8788","labels":["go"],"cores":32,"memory_mb":65536,
		"max_runs":2,"max_run_cpus":8,"max_run_memory_bytes":34359738368}`)
	for _, body := range []string{
		`{"request":{"cpus":12},"requires":["go"],"dry_run":true}`,
		`{"request":{"memory":"64g"},"requires":["go"],"dry_run":true}`,
		`{"request":{},"requires":["gpu"],"dry_run":true}`,
		`{"request":{},"requires":["go"],"host":"nosuch","dry_run":true}`,
	} {
		code, answer := call("/api/v1/compute/runs", "client-tok", body)
		if code != http.StatusServiceUnavailable || answer["reason"] != "no host can take the run" {
			t.Fatalf("%s: got %d %v, want 503 no host can take the run", body, code, answer)
		}
	}
}
