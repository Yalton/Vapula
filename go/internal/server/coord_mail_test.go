package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// Mail routes refuse what they cannot deliver, store a retried send once,
// and let a session ack only its own mail (vap-ygek.9).
func TestCoordMailRefusesBadSendsAndForeignAcks(t *testing.T) {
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

	// ?after=<seq> returns only later mail, and nextCursor is the last seq
	// returned (vap-29v7).
	first := msgs[0].(map[string]any)["seq"].(float64)
	last := msgs[1].(map[string]any)["seq"].(float64)
	if first >= last || inbox["nextCursor"] != last {
		t.Fatalf("inbox seqs %v then %v, nextCursor %v; want rising seqs and nextCursor = the last", first, last, inbox["nextCursor"])
	}
	_, later := call("GET", fmt.Sprintf("/api/v1/coordination/inbox?after=%d", int64(first)), aliceTok, "")
	if lm, _ := later["messages"].([]any); len(lm) != 1 || lm[0].(map[string]any)["seq"] != last {
		t.Fatalf("inbox after %v = %v; want only the message with seq %v", first, later, last)
	}
	_, none := call("GET", fmt.Sprintf("/api/v1/coordination/inbox?after=%d", int64(last)), aliceTok, "")
	if nm, _ := none["messages"].([]any); len(nm) != 0 || none["nextCursor"] != last {
		t.Fatalf("inbox after the last seq = %v; want no messages and the same cursor", none)
	}
	if code, _ := call("GET", "/api/v1/coordination/inbox?after=x", aliceTok, ""); code != http.StatusBadRequest {
		t.Fatalf("after=x: %d, want 400", code)
	}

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

	// A retried clientRef stores the message once and returns its id; the
	// same clientRef with other content is refused.
	sendRef := func(ref, text string) (int, string) {
		raw, _ := json.Marshal(map[string]any{"to": map[string]string{"sessionId": aliceID}, "body": text, "clientRef": ref})
		code, answer := call("POST", "/api/v1/coordination/messages", bobTok, string(raw))
		got, _ := answer["messageId"].(string)
		return code, got
	}
	code1, id1 := sendRef("retry-1", "once only")
	code2, id2 := sendRef("retry-1", "once only")
	if code1 != http.StatusCreated || code2 != http.StatusOK || id1 == "" || id1 != id2 {
		t.Fatalf("retry: %d %s then %d %s; want 201 then 200 with the same id", code1, id1, code2, id2)
	}
	if code, _ := sendRef("retry-1", "something else"); code != http.StatusConflict {
		t.Fatalf("reused clientRef with another body: %d, want 409", code)
	}
	if _, inbox = call("GET", "/api/v1/coordination/inbox", aliceTok, ""); len(inbox["messages"].([]any)) != 2 {
		t.Fatalf("after a retried send inbox = %v; want 2 (one copy)", inbox)
	}

	// A store that cannot write answers 500, not 201.
	_ = st.Close()
	if code := send("lost"); code != http.StatusInternalServerError {
		t.Fatalf("send with a closed store: %d, want 500", code)
	}
}
