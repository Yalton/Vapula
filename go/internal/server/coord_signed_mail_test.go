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
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// A signed send's envelope reaches the recipient unchanged, so its hook can
// verify a standing order; a malformed one is refused (vap-ygek.9).
func TestSignedMailKeepsItsEnvelope(t *testing.T) {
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
	register := func(agent, instance string) (string, string) {
		_, raw := call("POST", "/api/v1/coordination/sessions", "desk-tok",
			`{"agentId":"`+agent+`","runtime":"claude-code","repository":"agents/Vapula","instanceId":"`+instance+`"}`)
		var a map[string]any
		_ = json.Unmarshal(raw, &a)
		return a["sessionId"].(string), a["sessionToken"].(string)
	}
	_, deskTok := register("map-desk", "d:1")
	bID, bTok := register("claude-local", "b:1")
	env := map[string]any{"keyId": "desk-1", "signature": strings.Repeat("A", 86) + "==",
		"sentAt": 1765512345, "nonce": strings.Repeat("ab", 16)}
	send := func(meta any) int {
		raw, _ := json.Marshal(map[string]any{"to": map[string]string{"sessionId": bID}, "body": "standing order", "metadata": meta})
		code, _ := call("POST", "/api/v1/coordination/messages", deskTok, string(raw))
		return code
	}
	if code := send(env); code != http.StatusCreated {
		t.Fatalf("signed send: %d", code)
	}
	for _, bad := range []map[string]any{
		{"keyId": "desk-1", "signature": "short", "sentAt": 1, "nonce": strings.Repeat("ab", 16)},
		{"keyId": "desk-1", "signature": strings.Repeat("A", 88), "sentAt": 1.5, "nonce": strings.Repeat("ab", 16)},
		{"keyId": "desk-1", "signature": strings.Repeat("A", 88), "sentAt": 1, "nonce": strings.Repeat("ab", 16), "extra": 1},
	} {
		if code := send(bad); code != http.StatusBadRequest {
			t.Fatalf("malformed envelope %v: %d, want 400", bad, code)
		}
	}
	_, raw := call("GET", "/api/v1/coordination/inbox", bTok, "")
	var inbox struct {
		Messages []map[string]any `json:"messages"`
	}
	_ = json.Unmarshal(raw, &inbox)
	if len(inbox.Messages) != 1 {
		t.Fatalf("inbox = %s; want the one signed message", raw)
	}
	got, _ := json.Marshal(inbox.Messages[0]["metadata"])
	want, _ := json.Marshal(env)
	if string(got) != string(want) {
		t.Fatalf("metadata = %s, want %s", got, want)
	}
}
