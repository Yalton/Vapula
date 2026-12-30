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

// Mail to a session that went offline is held for its agent in its
// repository and read by that agent's next session there; mail to an
// unknown session is refused (vap-ygek.29).
func TestMailToAnOfflineSessionIsHeldForItsNextSession(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	sum := sha256.Sum256([]byte("desk-tok"))
	srv := New(config.Config{StateDir: t.TempDir()}, st, func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{Coordination: hostconfig.CoordPrincipalsCfg{Enabled: true, Principals: []hostconfig.CoordPrincipalSpec{
			{ID: "desk", TokenSHA256: hex.EncodeToString(sum[:]), Scopes: ownerCoordScopes}}}}
	})
	call := func(method, path, token, body string) (int, []byte) {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		return w.Code, w.Body.Bytes()
	}
	register := func(agent, repo, instance string) (string, string) {
		code, raw := call("POST", "/api/v1/coordination/sessions", "desk-tok",
			`{"agentId":"`+agent+`","runtime":"claude-code","repository":"`+repo+`","instanceId":"`+instance+`"}`)
		var answer map[string]any
		_ = json.Unmarshal(raw, &answer)
		if code != http.StatusCreated {
			t.Fatalf("register: %d %s", code, raw)
		}
		return answer["sessionId"].(string), answer["sessionToken"].(string)
	}
	send := func(tok, sessionID, text string) (int, map[string]any) {
		raw, _ := json.Marshal(map[string]any{"to": map[string]string{"sessionId": sessionID}, "body": text})
		code, out := call("POST", "/api/v1/coordination/messages", tok, string(raw))
		var answer map[string]any
		_ = json.Unmarshal(out, &answer)
		return code, answer
	}
	_, aTok := register("codex-local", "agents/Vapula", "a:1")
	bID, bTok := register("claude-local", "agents/Vapula", "b:1")

	if code, answer := send(aTok, bID, "live"); code != http.StatusCreated || answer["held"] != false {
		t.Fatalf("send to a live session: %d %v", code, answer)
	}
	if code, _ := send(aTok, "cs-nobody00000000", "lost"); code != http.StatusNotFound {
		t.Fatalf("send to an unknown session: %d, want 404", code)
	}

	// B ends; A finds it with recent=1 and mails it; the mail is held.
	if code, _ := call("DELETE", "/api/v1/coordination/sessions/"+bID, bTok, ""); code != http.StatusOK {
		t.Fatalf("end B: %d", code)
	}
	if _, raw := call("GET", "/api/v1/coordination/agents", aTok, ""); bytes.Contains(raw, []byte(bID)) {
		t.Fatalf("live agents list the ended session: %s", raw)
	}
	_, raw := call("GET", "/api/v1/coordination/agents?recent=1", aTok, "")
	var agents []map[string]any
	_ = json.Unmarshal(raw, &agents)
	found := false
	for _, a := range agents {
		if a["sessionId"] == bID {
			found = a["online"] == false && a["offlineSince"] != nil
		}
	}
	if !found {
		t.Fatalf("recent=1 does not list B offline: %s", raw)
	}
	if code, answer := send(aTok, bID, "held for you"); code != http.StatusCreated || answer["held"] != true {
		t.Fatalf("send to an offline session: %d %v; want 201 held", code, answer)
	}

	// B's agent starts again as a new session and reads both messages.
	_, b2Tok := register("claude-local", "agents/Vapula", "b:2")
	_, raw = call("GET", "/api/v1/coordination/inbox", b2Tok, "")
	if !bytes.Contains(raw, []byte("held for you")) {
		t.Fatalf("new session's inbox lacks the held mail: %s", raw)
	}
	// Another agent in the same repository does not get it.
	_, cTok := register("opencode-local", "agents/Vapula", "c:1")
	if _, raw = call("GET", "/api/v1/coordination/inbox", cTok, ""); bytes.Contains(raw, []byte("held for you")) {
		t.Fatalf("another agent read the held mail: %s", raw)
	}
}
