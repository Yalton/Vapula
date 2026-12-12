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
	"vapula.dev/vapula/internal/store"
)

// fakeBD is a bd that answers the coordination Beads calls from files in
// its state folder: mode (claim, empty, blank, noreceipt, crash) says how the next
// claim goes, held names who holds lab-1, receipt-<token> is a claim's
// receipt, and log records every call.
const fakeBD = `#!/bin/sh
st="$FAKE_BD_STATE"
echo "$*" >> "$st/log"
actor=""
if [ "$1" = "--actor" ]; then actor="$2"; shift 2; fi
case "$1" in
sql)
  case "$2" in
  "SELECT 1") echo '[{"1":1}]' ;;
  *claim.receipt.*)
    tok=$(echo "$2" | sed 's/.*claim\.receipt\.\([0-9a-f]*\).*/\1/')
    if [ -f "$st/receipt-$tok" ]; then printf '[{"value":%s}]' "$(cat "$st/receipt-$tok")"; else echo '[]'; fi ;;
  esac ;;
ready)
  if [ "$2" != "--claim" ]; then echo '[{"id":"lab-1","title":"One","status":"open"},{"id":"lab-2","title":"Two","status":"open"}]'; exit 0; fi
  tok=""; while [ $# -gt 0 ]; do [ "$1" = "--claim-request-id" ] && tok="$2"; shift; done
  mode=$(cat "$st/mode")
  receipt() { echo "\"{\\\"request_id\\\":\\\"$tok\\\",\\\"actor\\\":\\\"$actor\\\",\\\"issue_id\\\":\\\"lab-1\\\"}\"" > "$st/receipt-$tok"; echo "$actor" > "$st/held"; }
  case "$mode" in
  claim) receipt; echo "[{\"id\":\"lab-1\",\"title\":\"One\",\"status\":\"in_progress\",\"assignee\":\"$actor\"}]" ;;
  empty) echo '[]' ;;
  blank) ;;
  noreceipt) echo "[{\"id\":\"lab-1\",\"title\":\"One\",\"status\":\"in_progress\",\"assignee\":\"$actor\"}]" ;;
  crash) receipt; exit 1 ;;
  esac ;;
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
	spec := func(id, actor string, scopes ...string) CoordPrincipalSpec {
		sum := sha256.Sum256([]byte(id + "-tok"))
		return CoordPrincipalSpec{ID: id, TokenSHA256: hex.EncodeToString(sum[:]), Scopes: scopes, Repos: []string{"agents/*"}, BeadsActor: actor}
	}
	narrow := func(p CoordPrincipalSpec, repos ...string) CoordPrincipalSpec { p.Repos = repos; return p }
	srv := New(config.Config{StateDir: t.TempDir(), ForgeURL: forge.URL}, st, func(s *Server) {
		s.forgeToken = "tok"
		s.forge = adapters.NewForgejoClient(forge.URL, "tok", 5*time.Second)
		s.coordBeads = adapters.CLIBeadsClient{Bin: bin}
		s.coordBeadsRoot = root
		s.vapulaCfg = VapulaConfig{Coordination: CoordPrincipalsCfg{Enabled: true, Principals: []CoordPrincipalSpec{
			spec("alice", "alice-bd", scopeRegister, scopeBeadsClaim),
			spec("bob", "bob-bd", scopeRegister, scopeBeadsClaim),
			spec("nobeads", "nb-bd", scopeRegister),
			spec("twin1", "same-bd", scopeRegister, scopeBeadsClaim),
			spec("twin2", "same-bd", scopeRegister, scopeBeadsClaim),
			spec("dan", "dan-bd", scopeRegister, scopeDelegOffer),
			spec("rita", "rita-bd", scopeRegister, scopeDelegTake),
			spec("rex", "rex-bd", scopeRegister),
			spec("sam", "sam-bd", scopeRegister, scopeDelegOffer, scopeDelegTake),
			spec("dup1", "dup-bd", scopeRegister, scopeDelegOffer),
			spec("dup2", "dup-bd", scopeRegister, scopeDelegOffer),
			narrow(spec("nora", "nora-bd", scopeRegister, scopeDelegTake), "agents/elsewhere", "agents/plain"),
		}}}
	})
	f := &coordBeadsFixture{t: t, srv: srv, state: state, dbPath: dbPath}
	f.mode("claim")
	return f
}

func (f *coordBeadsFixture) mode(m string) {
	if err := os.WriteFile(filepath.Join(f.state, "mode"), []byte(m), 0o600); err != nil {
		f.t.Fatal(err)
	}
}

// claims is how many times bd was asked to claim.
func (f *coordBeadsFixture) claims() int {
	raw, _ := os.ReadFile(filepath.Join(f.state, "log"))
	return strings.Count(string(raw), "ready --claim")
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

func (f *coordBeadsFixture) claim(tok, repo, ref string) (int, map[string]any) {
	return f.call("POST", "/api/v1/coordination/beads/claim", tok, `{"repository":"`+repo+`","clientRef":"`+ref+`"}`)
}

func beadOf(a map[string]any) string {
	b, _ := a["bead"].(map[string]any)
	id, _ := b["beadId"].(string)
	return id
}

// A claim runs bd once; a resend of its clientRef answers the same bead
// from the ledger and claims nothing more.
func TestCoordBeadClaimIsIdempotent(t *testing.T) {
	f := newCoordBeadsFixture(t)
	tok := f.register("alice", "agents/lab")

	code, a := f.claim(tok, "agents/lab", "c-1")
	if code != http.StatusOK || beadOf(a) != "lab-1" || a["created"] != true {
		t.Fatalf("claim = %d %v", code, a)
	}
	code, a = f.claim(tok, "agents/lab", "c-1")
	if code != http.StatusOK || beadOf(a) != "lab-1" || a["created"] != false || f.claims() != 1 {
		t.Fatalf("resend = %d %v, claims %d; want the same bead and one claim", code, a, f.claims())
	}
	if code, a := f.call("POST", "/api/v1/coordination/beads/lab-1/heartbeat", tok, `{"repository":"agents/lab"}`); code != http.StatusOK {
		t.Fatalf("heartbeat = %d %v", code, a)
	}
	if code, a := f.call("GET", "/api/v1/coordination/beads/lab-1?repository=agents/lab", tok, ""); code != http.StatusOK || beadOf(a) != "lab-1" {
		t.Fatalf("show = %d %v", code, a)
	}
	if code, a := f.call("GET", "/api/v1/coordination/beads/ready?repository=agents/lab", tok, ""); code != http.StatusOK || len(a["beads"].([]any)) != 2 {
		t.Fatalf("ready = %d %v", code, a)
	}

	// Another holder: the claim is no longer held, and its heartbeat fails.
	if err := os.WriteFile(filepath.Join(f.state, "held"), []byte("bob-bd\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if code, a := f.claim(tok, "agents/lab", "c-1"); code != http.StatusConflict || a["code"] != "CLAIM_NO_LONGER_HELD" {
		t.Fatalf("resend after loss = %d %v", code, a)
	}
	if code, a := f.call("POST", "/api/v1/coordination/beads/lab-1/heartbeat", tok, `{"repository":"agents/lab"}`); code != http.StatusConflict || a["code"] != "BEAD_NOT_HELD" {
		t.Fatalf("heartbeat after loss = %d %v", code, a)
	}

	f.mode("empty")
	code, a = f.claim(tok, "agents/lab", "c-2")
	if code != http.StatusOK || a["bead"] != nil || a["created"] != true {
		t.Fatalf("nothing ready = %d %v", code, a)
	}
	if code, a = f.claim(tok, "agents/lab", "c-2"); code != http.StatusOK || a["bead"] != nil || a["created"] != false {
		t.Fatalf("resend of an empty claim = %d %v", code, a)
	}
}

// A claim whose reply is lost stays pending: the principal's next claim is
// refused, and a resend of the lost clientRef is answered from bd's receipt
// without a second claim.
func TestCoordBeadClaimLostReplyIsResolvedFromTheReceipt(t *testing.T) {
	f := newCoordBeadsFixture(t)
	tok := f.register("alice", "agents/lab")

	f.mode("crash")
	if code, a := f.claim(tok, "agents/lab", "lost"); code != http.StatusServiceUnavailable || a["code"] != "CLAIM_UNCERTAIN" {
		t.Fatalf("crashed claim = %d %v", code, a)
	}
	f.mode("claim")
	if code, a := f.claim(tok, "agents/lab", "next"); code != http.StatusConflict || a["code"] != "CLAIM_UNCERTAIN" || f.claims() != 1 {
		t.Fatalf("claim while one is pending = %d %v, claims %d", code, a, f.claims())
	}
	code, a := f.claim(tok, "agents/lab", "lost")
	if code != http.StatusOK || beadOf(a) != "lab-1" || a["created"] != false || f.claims() != 1 {
		t.Fatalf("resend of the lost claim = %d %v, claims %d", code, a, f.claims())
	}
	if code, a := f.claim(tok, "agents/lab", "next"); code != http.StatusOK || a["created"] != true || f.claims() != 2 {
		t.Fatalf("claim after it resolved = %d %v", code, a)
	}

	// An empty reply proves nothing: it stays pending with no receipt.
	tokB := f.register("bob", "agents/lab")
	f.mode("blank")
	if code, a := f.claim(tokB, "agents/lab", "b-1"); code != http.StatusServiceUnavailable || a["code"] != "CLAIM_UNCERTAIN" {
		t.Fatalf("blank reply = %d %v", code, a)
	}
	if code, a := f.claim(tokB, "agents/lab", "b-1"); code != http.StatusConflict || a["code"] != "CLAIM_UNCERTAIN" {
		t.Fatalf("resend of a blank reply = %d %v", code, a)
	}

	// A claimed row with no receipt for this request does not prove it.
	f.mode("noreceipt")
	if code, a := f.claim(tok, "agents/lab", "a-3"); code != http.StatusServiceUnavailable || a["code"] != "CLAIM_UNCERTAIN" {
		t.Fatalf("claim without a receipt = %d %v", code, a)
	}
}

func TestCoordBeadRoutesRefuseWhatTheyMayNotDo(t *testing.T) {
	f := newCoordBeadsFixture(t)
	alice := f.register("alice", "agents/lab")
	bobNoPush, bobPlain := f.register("bob", "agents/nopush"), f.register("bob", "agents/plain")
	cases := []struct {
		name, method, path, token, body string
		status                          int
		code                            string
	}{
		{"no beads:claim", "POST", "/api/v1/coordination/beads/claim", f.register("nobeads", "agents/lab"), `{"repository":"agents/lab","clientRef":"x"}`, 403, "BEADS_NOT_ALLOWED"},
		{"shared actor", "POST", "/api/v1/coordination/beads/claim", f.register("twin1", "agents/lab"), `{"repository":"agents/lab","clientRef":"x"}`, 403, "BEADS_NOT_ALLOWED"},
		{"session elsewhere", "POST", "/api/v1/coordination/beads/claim", bobNoPush, `{"repository":"agents/lab","clientRef":"x"}`, 403, "REPOSITORY_UNAVAILABLE"},
		{"no push", "POST", "/api/v1/coordination/beads/claim", bobNoPush, `{"repository":"agents/nopush","clientRef":"x"}`, 403, "REPOSITORY_UNAVAILABLE"},
		{"not enrolled", "GET", "/api/v1/coordination/beads/ready?repository=agents/plain", bobPlain, "", 409, "BEADS_NOT_ENROLLED"},
		{"extra key", "POST", "/api/v1/coordination/beads/claim", alice, `{"repository":"agents/lab","clientRef":"x","more":1}`, 400, ""},
		{"no clientRef", "POST", "/api/v1/coordination/beads/claim", alice, `{"repository":"agents/lab"}`, 400, ""},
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
	if f.claims() != 0 {
		t.Fatalf("a refused request claimed (%d)", f.claims())
	}
}
