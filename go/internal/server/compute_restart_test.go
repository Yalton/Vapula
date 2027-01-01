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

// vapulad keeps compute runs only in memory. After a restart, a run its runner
// still lists (heartbeat running_runs) or reports a result for is known again,
// so its client can renew the ticket it needs to fetch the outputs (vap-696t).
func TestComputeRunIsKnownAgainAfterARestart(t *testing.T) {
	clientSum := sha256.Sum256([]byte("client-tok"))
	runners := []hostconfig.VapulaComputeRunner{}
	for _, name := range []string{"one", "two"} {
		sum := sha256.Sum256([]byte(name + "-tok"))
		runners = append(runners, hostconfig.VapulaComputeRunner{Name: name, TokenSHA256: hex.EncodeToString(sum[:]),
			TicketSecret: "0123456789abcdef0123456789abcdef"})
	}
	start := func() func(method, path, token, body string) (int, map[string]any) {
		st, err := store.Open(t.TempDir() + "/vapula.db")
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { st.Close() })
		srv := New(config.Config{StateDir: t.TempDir()}, st, func(s *Server) {
			s.vapulaCfg = hostconfig.VapulaConfig{
				APIClients: []hostconfig.VapulaAPIClient{{Name: "cli", TokenSHA256: hex.EncodeToString(clientSum[:])}},
				Compute:    hostconfig.VapulaComputeConfig{Enabled: true, Runners: runners},
			}
			s.auth.AddBearerHash(hex.EncodeToString(clientSum[:]), "cli")
		})
		return func(method, path, token, body string) (int, map[string]any) {
			req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
			req.Header.Set("Authorization", "Bearer "+token)
			w := httptest.NewRecorder()
			srv.Handler().ServeHTTP(w, req)
			var answer map[string]any
			_ = json.Unmarshal(w.Body.Bytes(), &answer)
			return w.Code, answer
		}
	}
	register := func(call func(string, string, string, string) (int, map[string]any), name string) {
		if code, a := call("POST", "/api/v1/compute/hosts/register", name+"-tok",
			`{"data_url":"http://`+name+`:8788","labels":["go"],"cores":8,"memory_mb":16384}`); code != http.StatusOK {
			t.Fatalf("register %s: %d %v", name, code, a)
		}
	}

	before := start()
	register(before, "one")
	code, lease := before("POST", "/api/v1/compute/runs", "client-tok", `{"request":{},"requires":["go"],"host":"one"}`)
	if code != http.StatusCreated {
		t.Fatalf("lease: %d %v", code, lease)
	}
	id, _ := lease["run_id"].(string)

	// The restart: a new vapulad that has never heard of the run.
	after := start()
	if code, _ := after("POST", "/api/v1/compute/runs/"+id+"/ticket", "client-tok", ""); code != http.StatusNotFound {
		t.Fatalf("ticket before any heartbeat: %d, want 404", code)
	}
	register(after, "one")
	register(after, "two")
	// Another host listing the run does not take it over.
	after("POST", "/api/v1/compute/hosts/heartbeat", "one-tok", `{"running_runs":["`+id+`","Not_A_Run"]}`)
	after("POST", "/api/v1/compute/hosts/heartbeat", "two-tok", `{"running_runs":["`+id+`"]}`)
	code, ticket := after("POST", "/api/v1/compute/runs/"+id+"/ticket", "client-tok", "")
	if code != http.StatusOK || ticket["host"] != "one" || ticket["data_url"] != "http://one:8788" || ticket["ticket"] == "" {
		t.Fatalf("ticket after the heartbeat: %d %v", code, ticket)
	}
	if code, _ := after("GET", "/api/v1/compute/runs/Not_A_Run", "client-tok", ""); code == http.StatusOK {
		t.Fatal("a malformed run id was adopted")
	}
	// A run its client stops is named in its own runner's next heartbeat, and only there (vap-abki).
	if code, beat := after("POST", "/api/v1/compute/hosts/heartbeat", "one-tok", `{"running_runs":["`+id+`"]}`); code != http.StatusOK || len(beat["stop"].([]any)) != 0 {
		t.Fatalf("heartbeat before the stop: %d %v", code, beat)
	}
	after("POST", "/api/v1/compute/runs/"+id+"/stop", "client-tok", "")
	if _, beat := after("POST", "/api/v1/compute/hosts/heartbeat", "two-tok", `{"running_runs":["`+id+`"]}`); len(beat["stop"].([]any)) != 0 {
		t.Fatalf("another host was told to stop the run: %v", beat)
	}
	if _, beat := after("POST", "/api/v1/compute/hosts/heartbeat", "one-tok", `{"running_runs":["`+id+`"]}`); len(beat["stop"].([]any)) != 1 || beat["stop"].([]any)[0] != id {
		t.Fatalf("heartbeat after the stop: %v, want stop [%s]", beat, id)
	}
	after("POST", "/api/v1/compute/runs/"+id+"/result", "two-tok", `{"exit_code":9,"state":"failed"}`)
	after("POST", "/api/v1/compute/runs/"+id+"/result", "one-tok", `{"exit_code":0,"state":"succeeded"}`)
	if code, run := after("GET", "/api/v1/compute/runs/"+id, "client-tok", ""); code != http.StatusOK || run["state"] != "succeeded" || run["exit_code"] != 0.0 {
		t.Fatalf("run after its result: %d %v", code, run)
	}

	// A run that ended during the restart is known from its result alone.
	again := start()
	register(again, "one")
	again("POST", "/api/v1/compute/runs/r-0123456789/result", "one-tok", `{"exit_code":3,"state":"failed"}`)
	if code, ticket := again("POST", "/api/v1/compute/runs/r-0123456789/ticket", "client-tok", ""); code != http.StatusOK || ticket["host"] != "one" {
		t.Fatalf("ticket for a run known from its result: %d %v", code, ticket)
	}
}
