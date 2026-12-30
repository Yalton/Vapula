package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// Once the owner has answered every question, the asking session gets one notice a minute after
// the last change, including after it reconnected; a later change tells it again; an unanswered
// batch expires after a day with a notice (vap-ygek.18).
func TestOwnerAnswersAreAnnouncedToTheAskingSession(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	principalSum := sha256.Sum256([]byte("desk-tok"))
	ownerSum := sha256.Sum256([]byte("owner-tok"))
	srv := New(config.Config{StateDir: t.TempDir()}, st, func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{Coordination: hostconfig.CoordPrincipalsCfg{Enabled: true, Principals: []hostconfig.CoordPrincipalSpec{
			{ID: "desk", TokenSHA256: hex.EncodeToString(principalSum[:]), Scopes: ownerCoordScopes}}}}
		s.auth.AddBearerHash(hex.EncodeToString(ownerSum[:]), "owner")
	})
	call := func(method, path, token, body string) (int, map[string]any) {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		var reply map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &reply)
		return w.Code, reply
	}
	register := func() string {
		_, sess := call("POST", "/api/v1/coordination/sessions", "desk-tok",
			`{"runtime":"claude-code","repository":"acme/lab","instanceId":"claude-code:1:a"}`)
		return sess["sessionToken"].(string)
	}
	inbox := func(token string) []map[string]any {
		_, reply := call("GET", "/api/v1/coordination/inbox", token, "")
		var out []map[string]any
		for _, m := range reply["messages"].([]any) {
			msg := m.(map[string]any)
			out = append(out, msg)
			call("POST", "/api/v1/coordination/messages/"+msg["messageId"].(string)+"/ack", token, `{}`)
		}
		return out
	}
	sweep := func(at time.Time) []string {
		sent, err := st.SweepApprovals(context.Background(), at)
		if err != nil {
			t.Fatal(err)
		}
		return sent
	}
	token := register()
	_, asked := call("POST", "/api/v1/coordination/approvals", token,
		`{"items":[{"title":"One","options":[{"key":"a","label":"A"}]},{"title":"Two","options":[{"key":"b","label":"B"}]}]}`)
	batchID := asked["id"].(string)
	items := asked["items"].([]any)
	answer := func(item any, body string) {
		if code, reply := call("POST", "/api/approvals/items/"+item.(string)+"/answer", "owner-tok", body); code != http.StatusOK {
			t.Fatalf("answer: %d %v", code, reply)
		}
	}

	answer(items[0], `{"answer":"a"}`)
	if sent := sweep(time.Now().Add(2 * time.Minute)); len(sent) != 0 {
		t.Fatalf("notice sent with a question still open: %v", sent)
	}
	answer(items[1], `{"answer":"b"}`)
	if sent := sweep(time.Now()); len(sent) != 0 {
		t.Fatalf("notice sent before the owner's minute was up: %v", sent)
	}

	// vapulad restarts and the session registers again under the same instance.
	token = register()
	if sent := sweep(time.Now().Add(2 * time.Minute)); len(sent) != 1 || sent[0] != batchID {
		t.Fatalf("sweep sent %v, want [%s]", sent, batchID)
	}
	got := inbox(token)
	if len(got) != 1 {
		t.Fatalf("inbox = %v, want one notice", got)
	}
	from := got[0]["from"].(map[string]any)
	body := got[0]["body"].(string)
	if from["sessionId"] != "" || from["agentId"] != store.ApprovalNoticeSender ||
		!strings.Contains(body, "answered all 2 questions") || !strings.Contains(body, batchID) {
		t.Fatalf("notice = %v", got[0])
	}
	if sent := sweep(time.Now().Add(5 * time.Minute)); len(sent) != 0 {
		t.Fatalf("told twice: %v", sent)
	}

	// The owner changes an answer: the session is told again.
	answer(items[1], `{"note":"also this"}`)
	sweep(time.Now().Add(2 * time.Minute))
	if got := inbox(token); len(got) != 1 || !strings.Contains(got[0]["body"].(string), "changed an answer") {
		t.Fatalf("after a change, inbox = %v", got)
	}

	// A batch nobody answers expires after a day and its session is told.
	_, late := call("POST", "/api/v1/coordination/approvals", token, `{"items":[{"title":"Late"}]}`)
	sweep(time.Now().Add(25 * time.Hour))
	got = inbox(token)
	if len(got) != 1 || !strings.Contains(got[0]["body"].(string), "expired") {
		t.Fatalf("expiry notice = %v", got)
	}
	if _, b := call("GET", "/api/v1/coordination/approvals/"+late["id"].(string), token, ""); b["expired"] != true {
		t.Fatalf("batch after a day = %v", b)
	}

	// A finished batch is deleted a day after it finished (vap-ygek.19): the
	// answered one went in the same sweep, the expired one a day later.
	if code, _ := call("GET", "/api/v1/coordination/approvals/"+batchID, token, ""); code != http.StatusNotFound {
		t.Fatalf("answered batch a day later: GET = %d, want 404", code)
	}
	sweep(time.Now().Add(50 * time.Hour))
	if code, _ := call("GET", "/api/v1/coordination/approvals/"+late["id"].(string), token, ""); code != http.StatusNotFound {
		t.Fatalf("expired batch a day after it expired: GET = %d, want 404", code)
	}

	// The asking session ends before the owner answers: the notice is held
	// for its agent and its next session reads it (vap-ygek.29).
	_, ended := call("POST", "/api/v1/coordination/approvals", token, `{"items":[{"title":"Overnight"}]}`)
	_, sess := call("POST", "/api/v1/coordination/sessions", "desk-tok",
		`{"runtime":"claude-code","repository":"acme/lab","instanceId":"claude-code:1:a"}`)
	token = sess["sessionToken"].(string)
	if code, _ := call("DELETE", "/api/v1/coordination/sessions/"+sess["sessionId"].(string), token, ""); code != http.StatusOK {
		t.Fatalf("end session: %d", code)
	}
	answer(ended["items"].([]any)[0], `{"note":"done"}`)
	sweep(time.Now().Add(2 * time.Minute))
	_, next := call("POST", "/api/v1/coordination/sessions", "desk-tok",
		`{"runtime":"claude-code","repository":"acme/lab","instanceId":"claude-code:2:b"}`)
	if got := inbox(next["sessionToken"].(string)); len(got) != 1 || !strings.Contains(got[0]["body"].(string), ended["id"].(string)) {
		t.Fatalf("next session's inbox = %v; want the held notice", got)
	}
}
