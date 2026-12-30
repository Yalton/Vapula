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

// A session keeps its id, and so its name and inbox, when it registers again after a vapulad
// restart or a failed heartbeat (vap-ojuw). Another principal sending the same instanceId gets
// a different session, and a client that sends no instanceId still gets a fresh one each time.
func TestSessionKeepsItsIDAcrossARestart(t *testing.T) {
	dbPath := t.TempDir() + "/vapula.db"
	st, err := store.Open(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	deskSum := sha256.Sum256([]byte("desk-tok"))
	otherSum := sha256.Sum256([]byte("other-tok"))
	newServer := func() *Server {
		return New(config.Config{StateDir: t.TempDir()}, st, func(s *Server) {
			s.vapulaCfg = hostconfig.VapulaConfig{Coordination: hostconfig.CoordPrincipalsCfg{Enabled: true, Principals: []hostconfig.CoordPrincipalSpec{
				{ID: "desk", TokenSHA256: hex.EncodeToString(deskSum[:]), Scopes: ownerCoordScopes},
				{ID: "other", TokenSHA256: hex.EncodeToString(otherSum[:]), Scopes: ownerCoordScopes}}}}
		})
	}
	srv := newServer()
	call := func(method, path, token, body string) (int, map[string]any) {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		var answer map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &answer)
		return w.Code, answer
	}
	register := func(principalToken, instance string) (string, string) {
		code, answer := call("POST", "/api/v1/coordination/sessions", principalToken,
			`{"agentId":"claude-local","runtime":"claude-code","repository":"agents/Vapula","instanceId":"`+instance+`"}`)
		if code != http.StatusCreated {
			t.Fatalf("register: %d %v", code, answer)
		}
		return answer["sessionId"].(string), answer["sessionToken"].(string)
	}

	id, tok := register("desk-tok", "claude-code:4242:abc")
	peerID, peerTok := register("desk-tok", "codex:7:def")
	if id == peerID {
		t.Fatalf("two instances share session %s", id)
	}

	// The same client registers again while vapulad still runs (its heartbeat failed).
	again, againTok := register("desk-tok", "claude-code:4242:abc")
	if again != id {
		t.Fatalf("re-register gave %s, want %s", again, id)
	}
	if code, _ := call("POST", "/api/v1/coordination/sessions/"+id+"/heartbeat", tok, `{}`); code != http.StatusUnauthorized {
		t.Fatalf("old token still heartbeats: %d", code)
	}
	if code, answer := call("POST", "/api/v1/coordination/sessions/"+id+"/heartbeat", againTok, `{}`); code != http.StatusOK {
		t.Fatalf("new token heartbeat: %d %v", code, answer)
	}

	// A peer mails it, then vapulad restarts: same store, empty memory.
	if code, answer := call("POST", "/api/v1/coordination/messages", peerTok,
		`{"to":{"sessionId":"`+id+`"},"body":"hello across the restart"}`); code/100 != 2 {
		t.Fatalf("send: %d %v", code, answer)
	}
	srv = newServer()
	if code, _ := call("POST", "/api/v1/coordination/sessions/"+id+"/heartbeat", againTok, `{}`); code != http.StatusUnauthorized {
		t.Fatalf("token survived a restart: %d", code)
	}
	after, afterTok := register("desk-tok", "claude-code:4242:abc")
	if after != id {
		t.Fatalf("after restart got %s, want %s", after, id)
	}
	code, inbox := call("GET", "/api/v1/coordination/inbox", afterTok, "")
	raw, _ := json.Marshal(inbox)
	if code != http.StatusOK || !bytes.Contains(raw, []byte("hello across the restart")) {
		t.Fatalf("inbox after restart: %d %s", code, raw)
	}
	code, agents := call("GET", "/api/v1/coordination/agents", afterTok, "")
	_ = agents
	if code != http.StatusOK {
		t.Fatalf("agents: %d", code)
	}

	// Another principal cannot take the session by sending the same instanceId.
	if foreign, _ := register("other-tok", "claude-code:4242:abc"); foreign == id {
		t.Fatal("another principal took the session")
	}
	// No instanceId: a fresh session each time.
	a, _ := register("desk-tok", "")
	b, _ := register("desk-tok", "")
	if a == b {
		t.Fatalf("sessions without instanceId share %s", a)
	}
}
