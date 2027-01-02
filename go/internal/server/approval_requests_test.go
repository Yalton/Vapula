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

// A retried ask_owner, sent again with the same clientRef after a timeout, queues its
// questions once; a batch over the limits is refused (vap-dqju.15).
func TestARetriedAskQueuesItsQuestionsOnce(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	principalSum := sha256.Sum256([]byte("desk-tok"))
	ownerSum := sha256.Sum256([]byte("owner-tok"))
	srv := New(config.Config{StateDir: t.TempDir()}, st, WithPassword("s3cr3t"), func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{Coordination: hostconfig.CoordPrincipalsCfg{Enabled: true, Principals: []hostconfig.CoordPrincipalSpec{
			{ID: "desk", TokenSHA256: hex.EncodeToString(principalSum[:]), Scopes: ownerCoordScopes}}}}
		s.auth.AddBearerHash(hex.EncodeToString(ownerSum[:]), "owner")
	})
	call := func(method, path, token, body string) (int, map[string]any) {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		var m map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &m)
		return w.Code, m
	}
	code, reg := call("POST", "/api/v1/coordination/sessions", "desk-tok",
		`{"agentId":"claude-local","runtime":"claude-code","repository":"agents/Vapula","instanceId":"x:1"}`)
	if code != http.StatusCreated {
		t.Fatalf("register: %d %v", code, reg)
	}
	sess := reg["sessionToken"].(string)
	ask := `{"clientRef":"ask-1","items":[{"title":"Ship it?","options":[{"key":"y","label":"Yes","rec":true}]}]}`
	code, first := call("POST", "/api/v1/coordination/approvals", sess, ask)
	if code != http.StatusCreated {
		t.Fatalf("ask: %d %v", code, first)
	}
	code, again := call("POST", "/api/v1/coordination/approvals", sess, ask)
	if code != http.StatusOK || again["id"] != first["id"] || fmt.Sprint(again["items"]) != fmt.Sprint(first["items"]) {
		t.Fatalf("retry: %d %v, want 200 with the first batch %v", code, again, first)
	}
	_, inbox := call("GET", "/api/inbox", "owner-tok", "")
	if open := inbox["approvals"].(map[string]any)["open"].([]any); len(open) != 1 {
		t.Fatalf("the owner's Inbox has %d batches, want 1", len(open))
	}

	item := func(title, options string) string {
		return `{"title":"` + title + `","options":[` + options + `]}`
	}
	many := func(n int, one string) string {
		parts := make([]string, n)
		for i := range parts {
			parts[i] = strings.ReplaceAll(one, "#", fmt.Sprint(i))
		}
		return strings.Join(parts, ",")
	}
	for name, body := range map[string]string{
		"no questions":          `{"items":[]}`,
		"21 questions":          `{"items":[` + many(21, item("q", "")) + `]}`,
		"9 options":             `{"items":[` + item("q", many(9, `{"key":"k#","label":"L"}`)) + `]}`,
		"an empty title":        `{"items":[` + item("", "") + `]}`,
		"a long title":          `{"items":[` + item(strings.Repeat("t", 201), "") + `]}`,
		"a repeated key":        `{"items":[` + item("q", `{"key":"a","label":"A"},{"key":"a","label":"B"}`) + `]}`,
		"two recommendations":   `{"items":[` + item("q", `{"key":"a","label":"A","rec":true},{"key":"b","label":"B","rec":true}`) + `]}`,
		"an option with no key": `{"items":[` + item("q", `{"label":"A"}`) + `]}`,
		"a long label":          `{"label":"` + strings.Repeat("l", 41) + `","items":[` + item("q", "") + `]}`,
		"five images":           `{"items":[{"title":"q","images":["a","b","c","d","e"]}]}`,
	} {
		if code, reply := call("POST", "/api/v1/coordination/approvals", sess, body); code != http.StatusBadRequest {
			t.Errorf("a batch with %s: %d %v, want 400", name, code, reply)
		}
	}

	for i := 1; i < store.MaxOpenApprovalBatches; i++ {
		if code, reply := call("POST", "/api/v1/coordination/approvals", sess, `{"items":[`+item("q", "")+`]}`); code != http.StatusCreated {
			t.Fatalf("batch %d: %d %v", i+1, code, reply)
		}
	}
	if code, reply := call("POST", "/api/v1/coordination/approvals", sess, `{"items":[`+item("q", "")+`]}`); code != http.StatusBadRequest {
		t.Fatalf("batch %d while %d wait: %d %v, want 400", store.MaxOpenApprovalBatches+1, store.MaxOpenApprovalBatches, code, reply)
	}
	if code, _ := call("POST", "/api/v1/coordination/approvals", sess, ask); code != http.StatusOK {
		t.Fatalf("a retry of the first batch while the limit is reached: %d, want 200", code)
	}
}
