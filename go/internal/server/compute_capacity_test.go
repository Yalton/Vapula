package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// poolTestServer serves requests on a vapulad with compute runners named *names* (token
// "<name>-tok") and an API client (token "client-tok").
func poolTestServer(t *testing.T, names ...string) func(path, token, body string) (int, http.Header, map[string]any) {
	t.Helper()
	_, call := poolTestServerWith(t, hostconfig.VapulaComputeConfig{}, names...)
	return call
}

// poolTestServerWith is poolTestServer with more of the pool's configuration, and the server.
func poolTestServerWith(t *testing.T, compute hostconfig.VapulaComputeConfig, names ...string) (*Server, func(path, token, body string) (int, http.Header, map[string]any)) {
	t.Helper()
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	clientSum := sha256.Sum256([]byte("client-tok"))
	runners := []hostconfig.VapulaComputeRunner{}
	for _, name := range names {
		sum := sha256.Sum256([]byte(name + "-tok"))
		runners = append(runners, hostconfig.VapulaComputeRunner{Name: name, TokenSHA256: hex.EncodeToString(sum[:]),
			TicketSecret: "0123456789abcdef0123456789abcdef"})
	}
	compute.Enabled, compute.Runners = true, runners
	srv := New(config.Config{StateDir: t.TempDir()}, st, func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{
			APIClients: []hostconfig.VapulaAPIClient{{Name: "cli", TokenSHA256: hex.EncodeToString(clientSum[:])}},
			Compute:    compute,
		}
		s.auth.AddBearerHash(hex.EncodeToString(clientSum[:]), "cli")
	})
	return srv, func(path, token, body string) (int, http.Header, map[string]any) {
		method := http.MethodPost
		if body == "" {
			method = http.MethodGet
		}
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		var answer map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &answer)
		return w.Code, w.Header(), answer
	}
}

// A heartbeat as runner/vapula_runner/control.py sends it: it lists the runs the runner holds
// and says nothing of active_runs or free_cores.
func runnerBeat(runs []string, busy bool, reason string) string {
	b, _ := json.Marshal(map[string]any{
		"pressure": 0.4, "running_runs": runs, "disk": map[string]int{"warm_bytes": 0, "cache_bytes": 0},
		"slots": []any{}, "busy": busy, "busy_reason": reason, "host_cores": 6, "cores_in_use_elsewhere": 0.3,
	})
	return string(b)
}

func poolHost(t *testing.T, call func(string, string, string) (int, http.Header, map[string]any), name string) map[string]any {
	t.Helper()
	code, _, pool := call("/api/v1/compute/pool", "client-tok", "")
	if code != http.StatusOK {
		t.Fatalf("pool: %d %v", code, pool)
	}
	hosts, _ := pool["hosts"].([]any)
	for _, h := range hosts {
		if m, _ := h.(map[string]any); m["name"] == name {
			return m
		}
	}
	t.Fatalf("pool lists no host %s: %v", name, pool)
	return nil
}

// A runner at its limit of runs is given no more until one ends; the run goes to another host,
// or waits when it is pinned there (vap-lia4: gameservers at 3 of 3 runs showed 0 runs and all
// cores free, and a client was sent back to it for eleven minutes while other hosts were idle).
func TestARunnerAtItsRunLimitIsGivenNoMoreRuns(t *testing.T) {
	call := poolTestServer(t, "full", "spare")
	for name, body := range map[string]string{
		"full": `{"data_url":"http://full:8788","labels":["go"],"cores":6,"memory_mb":65536,
			"max_runs":3,"max_run_cpus":6,"max_run_memory_bytes":8589934592,"busy":false,"busy_reason":""}`,
		"spare": `{"data_url":"http://spare:8788","labels":["go"],"cores":2,"memory_mb":65536,
			"max_runs":3,"max_run_cpus":2,"max_run_memory_bytes":8589934592}`,
	} {
		if code, _, answer := call("/api/v1/compute/hosts/register", name+"-tok", body); code != http.StatusOK {
			t.Fatalf("register %s: %d %v", name, code, answer)
		}
	}
	lease := func(body string) (int, http.Header, map[string]any) {
		return call("/api/v1/compute/runs", "client-tok", body)
	}
	var held []string
	for i := 0; i < 3; i++ {
		code, _, answer := lease(`{"request":{"cpus":1},"requires":["go"],"command":["true"]}`)
		if code != http.StatusCreated || answer["host"] != "full" {
			t.Fatalf("run %d: got %d %v, want host full", i+1, code, answer)
		}
		held = append(held, answer["run_id"].(string))
	}
	// The runner lists them as it does; the router counts them either way.
	if code, _, answer := call("/api/v1/compute/hosts/heartbeat", "full-tok", runnerBeat(held, false, "")); code != http.StatusOK {
		t.Fatalf("heartbeat: %d %v", code, answer)
	}
	h := poolHost(t, call, "full")
	if h["running"] != 3.0 || h["active_runs"] != 3.0 || h["free_cores"] != 3.0 || h["max_runs"] != 3.0 {
		t.Fatalf("pool lists full as %v, want 3 runs of 3 and 3 of 6 cores free", h)
	}
	if h["host_cores"] != 6.0 || h["cores_in_use_elsewhere"] != 0.3 || h["busy"] != false {
		t.Fatalf("pool lists full as %v, want what its runner said of other work", h)
	}
	if code, _, answer := lease(`{"request":{"cpus":1},"requires":["go"],"dry_run":true}`); code != http.StatusCreated || answer["host"] != "spare" {
		t.Fatalf("fourth run: got %d %v, want host spare", code, answer)
	}
	code, hdr, answer := lease(`{"request":{"cpus":1},"requires":["go"],"host":"full"}`)
	if code != http.StatusServiceUnavailable || answer["reason"] != "no host free" || hdr.Get("Retry-After") == "" {
		t.Fatalf("pinned to a full host: got %d %v, want 503 no host free with Retry-After", code, answer)
	}
	// A run that ends frees its place.
	if code, _, answer := call("/api/v1/compute/runs/"+held[0]+"/result", "full-tok", `{"exit_code":0,"state":"succeeded"}`); code != http.StatusOK {
		t.Fatalf("result: %d %v", code, answer)
	}
	if code, _, answer := lease(`{"request":{"cpus":1},"requires":["go"],"host":"full","dry_run":true}`); code != http.StatusCreated {
		t.Fatalf("after a run ended: got %d %v, want the run placed on full", code, answer)
	}
	// Registering again (its labels changed) keeps the runs the runner listed.
	call("/api/v1/compute/hosts/register", "full-tok", `{"data_url":"http://full:8788","labels":["go","rust"],"cores":6,
		"memory_mb":65536,"max_runs":2,"max_run_cpus":6,"max_run_memory_bytes":8589934592}`)
	if h := poolHost(t, call, "full"); h["running"] != 2.0 {
		t.Fatalf("after registering again full lists %v runs, want 2", h["running"])
	}
	if code, _, answer := lease(`{"request":{"cpus":1},"requires":["go"],"host":"full","dry_run":true}`); code != http.StatusServiceUnavailable {
		t.Fatalf("at its new limit of 2: got %d %v, want 503", code, answer)
	}
}

// A host whose runner says it is busy with other work is given no run, pinned or not, until it
// says it is not; the client is told to wait.
func TestAHostBusyWithOtherWorkIsGivenNoRun(t *testing.T) {
	call := poolTestServer(t, "box")
	call("/api/v1/compute/hosts/register", "box-tok", `{"data_url":"http://box:8788","labels":["go"],"cores":8,
		"memory_mb":65536,"max_runs":2,"max_run_cpus":8,"max_run_memory_bytes":8589934592}`)
	call("/api/v1/compute/hosts/heartbeat", "box-tok", runnerBeat(nil, true, "game server match running"))
	h := poolHost(t, call, "box")
	if h["busy"] != true || h["busy_reason"] != "game server match running" {
		t.Fatalf("pool lists box as %v, want busy with its reason", h)
	}
	for _, body := range []string{`{"request":{"cpus":1},"requires":["go"],"dry_run":true}`,
		`{"request":{"cpus":1},"requires":["go"],"host":"box","dry_run":true}`} {
		if code, _, answer := call("/api/v1/compute/runs", "client-tok", body); code != http.StatusServiceUnavailable || answer["reason"] != "no host free" {
			t.Fatalf("%s on a busy host: got %d %v, want 503 no host free", body, code, answer)
		}
	}
	call("/api/v1/compute/hosts/heartbeat", "box-tok", runnerBeat(nil, false, ""))
	if code, _, answer := call("/api/v1/compute/runs", "client-tok", `{"request":{"cpus":1},"requires":["go"],"dry_run":true}`); code != http.StatusCreated {
		t.Fatalf("no longer busy: got %d %v, want the run placed", code, answer)
	}
}

// A run asking for more cores than are free waits, and one larger than the host fails at once.
func TestARunWaitsForFreeCores(t *testing.T) {
	call := poolTestServer(t, "box")
	call("/api/v1/compute/hosts/register", "box-tok", `{"data_url":"http://box:8788","labels":["go"],"cores":8,"memory_mb":65536,"max_runs":4}`)
	if code, _, answer := call("/api/v1/compute/runs", "client-tok", `{"request":{"cpus":6},"requires":["go"]}`); code != http.StatusCreated {
		t.Fatalf("first run: %d %v", code, answer)
	}
	if code, _, answer := call("/api/v1/compute/runs", "client-tok", `{"request":{"cpus":4},"requires":["go"],"dry_run":true}`); code != http.StatusServiceUnavailable || answer["reason"] != "no host free" {
		t.Fatalf("4 cpus with 2 free: got %d %v, want 503 no host free", code, answer)
	}
	if code, _, answer := call("/api/v1/compute/runs", "client-tok", `{"request":{"cpus":2},"requires":["go"],"dry_run":true}`); code != http.StatusCreated {
		t.Fatalf("2 cpus with 2 free: got %d %v, want placed", code, answer)
	}
	if code, _, answer := call("/api/v1/compute/runs", "client-tok", `{"request":{"cpus":9},"requires":["go"],"dry_run":true}`); code != http.StatusServiceUnavailable || answer["reason"] != "no host can take the run" {
		t.Fatalf("9 cpus on an 8-core host: got %d %v, want 503 no host can take the run", code, answer)
	}
}

// A lease its runner never lists stops holding a place once its ticket could no longer start it;
// one the runner listed and then no longer lists holds none either.
func TestALeaseNotTakenUpStopsCounting(t *testing.T) {
	cp := newComputePoolState(hostconfig.VapulaComputeConfig{})
	now := time.Now()
	cp.hosts["box"] = &computeHostState{Name: "box", Cores: 4, listed: map[string]bool{"r-listed": true}}
	cp.runs["r-fresh"] = &computeRunRecord{ID: "r-fresh", Host: "box", State: "leased", Created: now.Unix(), CPUs: 1}
	cp.runs["r-old"] = &computeRunRecord{ID: "r-old", Host: "box", State: "leased", Created: now.Add(-leasedRunWindow - time.Minute).Unix(), CPUs: 1}
	cp.runs["r-gone"] = &computeRunRecord{ID: "r-gone", Host: "box", State: "leased", Created: now.Unix(), CPUs: 1, seen: true}
	cp.runs["r-listed"] = &computeRunRecord{ID: "r-listed", Host: "box", State: "stopped", Created: now.Add(-time.Hour).Unix(), CPUs: 2, seen: true}
	exit := 0
	cp.runs["r-done"] = &computeRunRecord{ID: "r-done", Host: "box", State: "succeeded", Created: now.Unix(), CPUs: 1, Exit: &exit}
	if got := cp.loads(now)["box"]; got.runs != 2 || got.cores != 3 {
		t.Fatalf("loads = %+v, want the fresh lease and the listed run: 2 runs, 3 cores", got)
	}
}
