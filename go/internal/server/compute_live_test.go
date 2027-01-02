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

// The pool list says which hosts are live, as bin/vapula's --dry-run needs;
// without it every host read as "no heartbeat lately" (vap-ygek.35).
func TestThePoolListSaysWhichHostsAreLive(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	clientSum := sha256.Sum256([]byte("client-tok"))
	hostSum := sha256.Sum256([]byte("h-tok"))
	srv := New(config.Config{StateDir: t.TempDir()}, st, func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{
			APIClients: []hostconfig.VapulaAPIClient{{Name: "cli", TokenSHA256: hex.EncodeToString(clientSum[:])}},
			Compute: hostconfig.VapulaComputeConfig{Enabled: true, Runners: []hostconfig.VapulaComputeRunner{{Name: "h",
				TokenSHA256: hex.EncodeToString(hostSum[:]), TicketSecret: "0123456789abcdef0123456789abcdef"}}},
		}
		s.auth.AddBearerHash(hex.EncodeToString(clientSum[:]), "cli")
	})
	do := func(method, path, token, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		return w
	}
	if w := do(http.MethodPost, "/api/v1/compute/hosts/register", "h-tok", `{"data_url":"http://h:8788","labels":["go"],"cores":4}`); w.Code != http.StatusOK {
		t.Fatalf("register: %d %s", w.Code, w.Body)
	}
	w := do(http.MethodGet, "/api/v1/compute/pool", "client-tok", "")
	var pool struct {
		Hosts []map[string]any `json:"hosts"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &pool); err != nil || len(pool.Hosts) != 1 || pool.Hosts[0]["live"] != true {
		t.Fatalf("pool = %d %s; want one live host", w.Code, w.Body)
	}
	old := computeHostState{LastSeenAt: time.Now().Add(-hostLiveWindow - time.Second).Unix()}
	if old.live(time.Now()) {
		t.Fatal("a host silent past the window reads live")
	}
}
