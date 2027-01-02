package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// The owner's login outlives a vapulad restart, so an Inbox answer clicked after a deploy is
// saved instead of bouncing to the sign-in page and being lost (vap-9qjw).
func TestOwnerLoginSurvivesARestart(t *testing.T) {
	dir := t.TempDir()
	st, err := store.Open(filepath.Join(dir, "vapula.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	cfg := config.Config{StateDir: dir}
	before := httptest.NewServer(New(cfg, st, WithPassword("pw")).Handler())
	login, err := http.Post(before.URL+"/login", "application/json", strings.NewReader(`{"password":"pw"}`))
	if err != nil || login.StatusCode != http.StatusOK {
		t.Fatalf("login: %v %v", err, login)
	}
	login.Body.Close()
	before.Close()
	var cookie *http.Cookie
	for _, c := range login.Cookies() {
		if c.Name == sessionCookieName {
			cookie = c
		}
	}
	if cookie == nil || cookie.MaxAge <= 0 {
		t.Fatalf("login cookie = %+v, want one that outlives the browser session", cookie)
	}

	// A new process on the same database: what a deploy does.
	after := httptest.NewServer(New(cfg, st, WithPassword("pw")).Handler())
	defer after.Close()
	get := func(value string) int {
		req, _ := http.NewRequest(http.MethodGet, after.URL+"/api/inbox", nil)
		req.AddCookie(&http.Cookie{Name: sessionCookieName, Value: value})
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}
	if code := get(cookie.Value); code != http.StatusOK {
		t.Fatalf("login after a restart: %d, want 200", code)
	}
	if code := get("forged"); code != http.StatusUnauthorized {
		t.Fatalf("unknown cookie: %d, want 401", code)
	}
	// The database keeps only a hash of the cookie, never the cookie itself.
	if exp, _ := st.WebSessionExpiry(context.Background(), cookie.Value); !exp.IsZero() {
		t.Fatal("the raw cookie value is stored")
	}

	// An expired login is refused, also after a restart.
	sum := sha256.Sum256([]byte("old-cookie"))
	now := time.Now()
	if err := st.SaveWebSession(context.Background(), hex.EncodeToString(sum[:]), now.Add(-48*time.Hour), now.Add(-time.Hour)); err != nil {
		t.Fatal(err)
	}
	if code := get("old-cookie"); code != http.StatusUnauthorized {
		t.Fatalf("expired login: %d, want 401", code)
	}
}

// The Inbox page sends only what the owner changed. Saving a note keeps the picked option and
// picking an option keeps the note; clearing both leaves the question unanswered (vap-9qjw).
func TestInboxAnswerKeepsWhatThePageLeftOut(t *testing.T) {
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
	_, sess := call("POST", "/api/v1/coordination/sessions", "desk-tok",
		`{"runtime":"claude-code","repository":"acme/lab","instanceId":"claude-code:1:a"}`)
	token := sess["sessionToken"].(string)
	code, asked := call("POST", "/api/v1/coordination/approvals", token,
		`{"items":[{"title":"Pick","options":[{"key":"a","label":"A"},{"key":"b","label":"B"}]}]}`)
	if code != http.StatusCreated {
		t.Fatalf("ask: %d %v", code, asked)
	}
	batchID, itemID := asked["id"].(string), asked["items"].([]any)[0].(string)
	answer := func(body string, want int) {
		t.Helper()
		if code, reply := call("POST", "/api/approvals/items/"+itemID+"/answer", "owner-tok", body); code != want {
			t.Fatalf("answer %s: %d %v, want %d", body, code, reply, want)
		}
	}
	check := func(wantAnswer, wantNote string, wantDismissed, wantAnswered bool) {
		t.Helper()
		_, batch := call("GET", "/api/v1/coordination/approvals/"+batchID, token, "")
		item := batch["items"].([]any)[0].(map[string]any)
		if item["answer"] != wantAnswer || item["note"] != wantNote || item["dismissed"] != wantDismissed || batch["answered"] != wantAnswered {
			t.Fatalf("check_answers = %v, want answer %q note %q dismissed %v answered %v",
				batch, wantAnswer, wantNote, wantDismissed, wantAnswered)
		}
	}

	answer(`{"answer":"a"}`, http.StatusOK)
	answer(`{"note":"  and hurry  "}`, http.StatusOK)
	check("a", "and hurry", false, true)
	answer(`{"answer":"b"}`, http.StatusOK)
	check("b", "and hurry", false, true)
	answer(`{"answer":""}`, http.StatusOK)
	answer(`{"note":""}`, http.StatusOK)
	check("", "", false, false)
	answer(`{"answer":"c"}`, http.StatusBadRequest)
	answer(`{"dismissed":true}`, http.StatusOK)
	check("", "", true, true)
	answer(`{"answer":"a"}`, http.StatusOK)
	check("a", "", false, true)
	if code, _ := call("POST", "/api/approvals/items/ai-000000000000/answer", "owner-tok", `{"answer":"a"}`); code != http.StatusNotFound {
		t.Fatalf("unknown question: %d, want 404", code)
	}

	// Once the agent acted on the answer it is locked.
	if code, _ := call("POST", "/api/v1/coordination/approvals/items/"+itemID+"/acted", token, `{"text":"done"}`); code != http.StatusOK {
		t.Fatalf("acted: %d", code)
	}
	answer(`{"answer":"b"}`, http.StatusConflict)
	check("a", "", false, true)

	// A withdrawn batch can no longer be answered.
	code, second := call("POST", "/api/v1/coordination/approvals", token, `{"items":[{"title":"Later","options":[{"key":"y","label":"Y"}]}]}`)
	if code != http.StatusCreated {
		t.Fatalf("ask: %d", code)
	}
	call("POST", "/api/v1/coordination/approvals/"+second["id"].(string)+"/withdraw", token, `{}`)
	itemID = second["items"].([]any)[0].(string)
	answer(`{"answer":"y"}`, http.StatusNotFound)
}

// ask_owner reports a failed save instead of a batch id for questions nobody will see.
func TestAskOwnerReportsAFailedSave(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	principalSum := sha256.Sum256([]byte("desk-tok"))
	srv := New(config.Config{StateDir: t.TempDir()}, st, func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{Coordination: hostconfig.CoordPrincipalsCfg{Enabled: true, Principals: []hostconfig.CoordPrincipalSpec{
			{ID: "desk", TokenSHA256: hex.EncodeToString(principalSum[:]), Scopes: ownerCoordScopes}}}}
	})
	do := func(path, token, body string) (int, map[string]any) {
		req := httptest.NewRequest("POST", path, strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		var reply map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &reply)
		return w.Code, reply
	}
	_, sess := do("/api/v1/coordination/sessions", "desk-tok", `{"runtime":"claude-code","instanceId":"x"}`)
	_ = st.Close()
	if code, reply := do("/api/v1/coordination/approvals", sess["sessionToken"].(string), `{"items":[{"title":"q"}]}`); code != http.StatusInternalServerError || reply["id"] != nil {
		t.Fatalf("ask with a broken store: %d %v, want 500 and no batch id", code, reply)
	}
}
