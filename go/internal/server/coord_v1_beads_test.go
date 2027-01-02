package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// fakeBD is a bd that answers the coordination Beads calls from files in
// its state folder: held names who holds lab-1, and log records every call.
const fakeBD = `#!/bin/sh
st="$FAKE_BD_STATE"
echo "$*" >> "$st/log"
actor=""
if [ "$1" = "--actor" ]; then actor="$2"; shift 2; fi
case "$1" in
ready)
  echo '[{"id":"lab-1","title":"One","status":"open"},{"id":"lab-2","title":"Two","status":"open"}]' ;;
show)
  [ "$2" = "lab-gone" ] && { echo '[]'; exit 0; }
  echo "[{\"id\":\"$2\",\"title\":\"One\",\"status\":\"in_progress\",\"assignee\":\"$(cat "$st/held" 2>/dev/null)\"}]" ;;
heartbeat)
  [ "$(cat "$st/held" 2>/dev/null)" = "$actor" ] || exit 1 ;;
esac
`

type coordBeadsFixture struct {
	t     *testing.T
	srv   *Server
	state string
	// dbPath is the store's file, for a test that must age a row.
	dbPath string
}

func newCoordBeadsFixture(t *testing.T) *coordBeadsFixture {
	t.Helper()
	declaredDBCache.Lock()
	declaredDBCache.repos = nil
	declaredDBCache.Unlock()
	fleet := base64.StdEncoding.EncodeToString([]byte(`{"beads":{"database":"lab"}}`))
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/repos/agents/lab/contents", "/api/v1/repos/agents/nopush/contents":
			_, _ = w.Write([]byte(`[{"name":".fleet.json"}]`))
		case "/api/v1/repos/agents/lab/contents/.fleet.json", "/api/v1/repos/agents/nopush/contents/.fleet.json":
			_, _ = w.Write([]byte(`{"content":"` + fleet + `","encoding":"base64"}`))
		case "/api/v1/repos/agents/plain/contents":
			_, _ = w.Write([]byte(`[{"name":"README.md"}]`))
		case "/api/v1/repos/agents/lab":
			_, _ = w.Write([]byte(`{"full_name":"agents/lab","permissions":{"push":true}}`))
		case "/api/v1/repos/agents/nopush":
			_, _ = w.Write([]byte(`{"full_name":"agents/nopush","permissions":{"push":false}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(forge.Close)

	root, state := t.TempDir(), t.TempDir()
	stub := filepath.Join(root, "server-lab", ".beads")
	if err := os.MkdirAll(stub, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(stub, "metadata.json"), []byte(`{"dolt_mode":"server","dolt_database":"lab"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	bin := filepath.Join(t.TempDir(), "bd")
	if err := os.WriteFile(bin, []byte(fakeBD), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FAKE_BD_STATE", state)

	dbPath := t.TempDir() + "/vapula.db"
	st, err := store.Open(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	spec := func(id, actor string, scopes ...string) hostconfig.CoordPrincipalSpec {
		sum := sha256.Sum256([]byte(id + "-tok"))
		return hostconfig.CoordPrincipalSpec{ID: id, TokenSHA256: hex.EncodeToString(sum[:]), Scopes: scopes, Repos: []string{"agents/*"}, BeadsActor: actor}
	}
	narrow := func(p hostconfig.CoordPrincipalSpec, repos ...string) hostconfig.CoordPrincipalSpec {
		p.Repos = repos
		return p
	}
	srv := New(config.Config{StateDir: t.TempDir(), ForgeURL: forge.URL}, st, func(s *Server) {
		s.forgeToken = "tok"
		s.forge = adapters.NewForgejoClient(forge.URL, "tok", 5*time.Second)
		s.coordBeads = adapters.CLIBeadsClient{Bin: bin}
		s.coordBeadsRoot = root
		s.vapulaCfg = hostconfig.VapulaConfig{Coordination: hostconfig.CoordPrincipalsCfg{Enabled: true, Principals: []hostconfig.CoordPrincipalSpec{
			spec("alice", "alice-bd", hostconfig.ScopeRegister, hostconfig.ScopeBeadsClaim),
			spec("bob", "bob-bd", hostconfig.ScopeRegister, hostconfig.ScopeBeadsClaim),
			spec("nobeads", "nb-bd", hostconfig.ScopeRegister),
			spec("twin1", "same-bd", hostconfig.ScopeRegister, hostconfig.ScopeBeadsClaim),
			spec("twin2", "same-bd", hostconfig.ScopeRegister, hostconfig.ScopeBeadsClaim),
			spec("dan", "dan-bd", hostconfig.ScopeRegister, hostconfig.ScopeDelegOffer),
			spec("rita", "rita-bd", hostconfig.ScopeRegister, hostconfig.ScopeDelegTake),
			spec("rex", "rex-bd", hostconfig.ScopeRegister),
			spec("sam", "sam-bd", hostconfig.ScopeRegister, hostconfig.ScopeDelegOffer, hostconfig.ScopeDelegTake),
			spec("dup1", "dup-bd", hostconfig.ScopeRegister, hostconfig.ScopeDelegOffer),
			spec("dup2", "dup-bd", hostconfig.ScopeRegister, hostconfig.ScopeDelegOffer),
			narrow(spec("nora", "nora-bd", hostconfig.ScopeRegister, hostconfig.ScopeDelegTake), "agents/elsewhere", "agents/plain"),
		}}}
	})
	f := &coordBeadsFixture{t: t, srv: srv, state: state, dbPath: dbPath}
	return f
}

// heartbeats is how many times bd was asked to renew a lease.
func (f *coordBeadsFixture) heartbeats() int {
	raw, _ := os.ReadFile(filepath.Join(f.state, "log"))
	return strings.Count(string(raw), "heartbeat ")
}

func (f *coordBeadsFixture) call(method, path, token, body string) (int, map[string]any) {
	req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
	req.Header.Set("Authorization", "Bearer "+token)
	w := httptest.NewRecorder()
	f.srv.Handler().ServeHTTP(w, req)
	var answer map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &answer)
	return w.Code, answer
}

func (f *coordBeadsFixture) register(principal, repo string) string {
	code, a := f.call("POST", "/api/v1/coordination/sessions", principal+"-tok",
		`{"agentId":"`+principal+`","runtime":"claude","repository":"`+repo+`","instanceId":"`+principal+repo+`"}`)
	tok, _ := a["sessionToken"].(string)
	if code != http.StatusCreated || tok == "" {
		f.t.Fatalf("register %s in %s: %d %v", principal, repo, code, a)
	}
	return tok
}

func beadOf(a map[string]any) string {
	b, _ := a["bead"].(map[string]any)
	id, _ := b["beadId"].(string)
	return id
}

func TestCoordBeadHolderReadsAndHeartbeats(t *testing.T) {
	f := newCoordBeadsFixture(t)
	tok := f.register("alice", "agents/lab")
	f.hold("alice-bd")

	beat := func() (int, map[string]any) {
		return f.call("POST", "/api/v1/coordination/beads/lab-1/heartbeat", tok, `{"repository":"agents/lab"}`)
	}
	if code, a := beat(); code != http.StatusOK {
		t.Fatalf("heartbeat = %d %v", code, a)
	}
	if code, a := f.call("GET", "/api/v1/coordination/beads/lab-1?repository=agents/lab", tok, ""); code != http.StatusOK || beadOf(a) != "lab-1" {
		t.Fatalf("show = %d %v", code, a)
	}
	if code, a := f.call("GET", "/api/v1/coordination/beads/ready?repository=agents/lab", tok, ""); code != http.StatusOK || len(a["beads"].([]any)) != 2 {
		t.Fatalf("ready = %d %v", code, a)
	}

	f.hold("bob-bd")
	if code, a := beat(); code != http.StatusConflict || a["code"] != "BEAD_NOT_HELD" {
		t.Fatalf("heartbeat after loss = %d %v", code, a)
	}
}

// The coordinator claims nothing: there is no claim route.
func TestCoordBeadsHaveNoClaimRoute(t *testing.T) {
	f := newCoordBeadsFixture(t)
	tok := f.register("alice", "agents/lab")
	code, a := f.call("POST", "/api/v1/coordination/beads/claim", tok, `{"repository":"agents/lab","clientRef":"x"}`)
	if code != http.StatusNotFound && code != http.StatusMethodNotAllowed {
		t.Fatalf("claim = %d %v", code, a)
	}
	if raw, err := os.ReadFile(filepath.Join(f.state, "log")); err == nil {
		t.Fatalf("the claim request reached bd: %s", raw)
	}
}

func TestCoordBeadRoutesRefuseWhatTheyMayNotDo(t *testing.T) {
	f := newCoordBeadsFixture(t)
	alice := f.register("alice", "agents/lab")
	bobNoPush, bobPlain := f.register("bob", "agents/nopush"), f.register("bob", "agents/plain")
	const beat = "/api/v1/coordination/beads/lab-1/heartbeat"
	cases := []struct {
		name, method, path, token, body string
		status                          int
		code                            string
	}{
		{"no beads:claim", "POST", beat, f.register("nobeads", "agents/lab"), `{"repository":"agents/lab"}`, 403, "BEADS_NOT_ALLOWED"},
		{"shared actor", "POST", beat, f.register("twin1", "agents/lab"), `{"repository":"agents/lab"}`, 403, "BEADS_NOT_ALLOWED"},
		{"session elsewhere", "POST", beat, bobNoPush, `{"repository":"agents/lab"}`, 403, "REPOSITORY_UNAVAILABLE"},
		{"no push", "POST", beat, bobNoPush, `{"repository":"agents/nopush"}`, 403, "REPOSITORY_UNAVAILABLE"},
		{"not enrolled", "GET", "/api/v1/coordination/beads/ready?repository=agents/plain", bobPlain, "", 409, "BEADS_NOT_ENROLLED"},
		{"extra key", "POST", beat, alice, `{"repository":"agents/lab","more":1}`, 400, ""},
		{"no repository", "POST", beat, alice, `{}`, 400, ""},
		{"extra query", "GET", "/api/v1/coordination/beads/ready?repository=agents/lab&x=1", alice, "", 400, ""},
		{"flag as bead id", "GET", "/api/v1/coordination/beads/-x?repository=agents/lab", alice, "", 404, "BEAD_UNAVAILABLE"},
		{"no session", "GET", "/api/v1/coordination/beads/ready?repository=agents/lab", "nope", "", 401, ""},
	}
	for _, c := range cases {
		code, a := f.call(c.method, c.path, c.token, c.body)
		if code != c.status || c.code != "" && a["code"] != c.code {
			t.Errorf("%s: %d %v; want %d %s", c.name, code, a, c.status, c.code)
		}
	}
	if f.heartbeats() != 0 {
		t.Fatalf("a refused request reached bd (%d)", f.heartbeats())
	}
}
