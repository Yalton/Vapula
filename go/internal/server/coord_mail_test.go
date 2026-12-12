package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/store"
)

// Mail routes refuse what they cannot deliver and let a session ack only
// its own mail (vap-ygek.9).
func TestCoordMailRefusesBadSendsAndForeignAcks(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	sum := sha256.Sum256([]byte("desk-tok"))
	srv := New(config.Config{StateDir: t.TempDir()}, st, func(s *Server) {
		s.vapulaCfg = VapulaConfig{Coordination: CoordPrincipalsCfg{Enabled: true, Principals: []CoordPrincipalSpec{
			{ID: "desk", TokenSHA256: hex.EncodeToString(sum[:])}}}}
	})
	call := func(method, path, token, body string) (int, map[string]any) {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		var answer map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &answer)
		return w.Code, answer
	}
	register := func(agent, instance string) (string, string) {
		code, answer := call("POST", "/api/v1/coordination/sessions", "desk-tok",
			`{"agentId":"`+agent+`","runtime":"claude-code","repository":"agents/Vapula","instanceId":"`+instance+`"}`)
		if code != http.StatusCreated {
			t.Fatalf("register: %d %v", code, answer)
		}
		return answer["sessionId"].(string), answer["sessionToken"].(string)
	}
	aliceID, aliceTok := register("alice", "a:1")
	_, bobTok := register("bob", "b:1")
	_, eveTok := register("eve", "e:1")

	send := func(body string) int {
		raw, _ := json.Marshal(map[string]any{"to": map[string]string{"sessionId": aliceID}, "body": body})
		code, _ := call("POST", "/api/v1/coordination/messages", bobTok, string(raw))
		return code
	}
	if code := send("   "); code != http.StatusBadRequest {
		t.Fatalf("blank body: %d, want 400", code)
	}
	if code := send(strings.Repeat("x", maxMailBody+1)); code != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized body: %d, want 413", code)
	}
	if code := send(strings.Repeat("x", maxMailBody)); code != http.StatusCreated {
		t.Fatalf("16 KB body: %d, want 201", code)
	}
	if code := send("hello"); code != http.StatusCreated {
		t.Fatalf("send: %d", code)
	}
	_, inbox := call("GET", "/api/v1/coordination/inbox", aliceTok, "")
	msgs, _ := inbox["messages"].([]any)
	if len(msgs) != 2 {
		t.Fatalf("alice inbox = %v; want 2 messages", inbox)
	}
	id := msgs[0].(map[string]any)["messageId"].(string)

	if code, _ := call("POST", "/api/v1/coordination/messages/"+id+"/ack", eveTok, `{}`); code != http.StatusNotFound {
		t.Fatalf("eve acked alice's mail: %d, want 404", code)
	}
	if _, inbox = call("GET", "/api/v1/coordination/inbox", aliceTok, ""); len(inbox["messages"].([]any)) != 2 {
		t.Fatalf("eve's ack changed alice's inbox: %v", inbox)
	}
	if code, _ := call("POST", "/api/v1/coordination/messages/"+id+"/ack", aliceTok, `{}`); code != http.StatusOK {
		t.Fatalf("alice ack: %d", code)
	}
	if _, inbox = call("GET", "/api/v1/coordination/inbox", aliceTok, ""); len(inbox["messages"].([]any)) != 1 {
		t.Fatalf("after ack inbox = %v; want 1", inbox)
	}

	// A store that cannot write answers 500, not 201.
	_ = st.Close()
	if code := send("lost"); code != http.StatusInternalServerError {
		t.Fatalf("send with a closed store: %d, want 500", code)
	}
}
