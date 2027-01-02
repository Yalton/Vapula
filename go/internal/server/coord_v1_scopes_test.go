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

// ownerCoordScopes are the scopes the owner's own presence principals hold
// in config.json.
var ownerCoordScopes = []string{hostconfig.ScopeRegister, hostconfig.ScopeDiscover, hostconfig.ScopeMessage, hostconfig.ScopeMessageAny}

// A principal's token is held to its scopes and repos (vap-ygek.38): the
// handoff-pilot principals, with register only, cannot read or send mail,
// list agents or ask the owner, and stay in their repositories.
func TestCoordinationHoldsAPrincipalToItsScopesAndRepos(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	spec := func(id string, scopes []string, repos ...string) hostconfig.CoordPrincipalSpec {
		sum := sha256.Sum256([]byte(id + "-tok"))
		return hostconfig.CoordPrincipalSpec{ID: id, TokenSHA256: hex.EncodeToString(sum[:]), Scopes: scopes, Repos: repos}
	}
	srv := New(config.Config{StateDir: t.TempDir()}, st, func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{Coordination: hostconfig.CoordPrincipalsCfg{Enabled: true, Principals: []hostconfig.CoordPrincipalSpec{
			spec("owner", ownerCoordScopes, "agents/*"),
			spec("pilot", []string{hostconfig.ScopeRegister}, "agents/lab"),
			spec("lab", []string{hostconfig.ScopeRegister, hostconfig.ScopeMessage}, "agents/lab", "agents/other"),
			spec("mute", nil, "agents/*"),
		}}}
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
	register := func(principal, repo string) (int, string, string) {
		code, a := call("POST", "/api/v1/coordination/sessions", principal+"-tok",
			`{"agentId":"`+principal+`","runtime":"claude","repository":"`+repo+`","instanceId":"`+principal+repo+`"}`)
		id, _ := a["sessionId"].(string)
		tok, _ := a["sessionToken"].(string)
		return code, id, tok
	}
	send := func(tok, to string) int {
		raw, _ := json.Marshal(map[string]any{"to": map[string]string{"sessionId": to}, "body": "hi"})
		code, _ := call("POST", "/api/v1/coordination/messages", tok, string(raw))
		return code
	}

	if code, _, _ := register("mute", "agents/lab"); code != http.StatusForbidden {
		t.Fatalf("register without the register scope: %d, want 403", code)
	}
	if code, _, _ := register("pilot", "agents/Vapula"); code != http.StatusForbidden {
		t.Fatalf("register outside the principal's repos: %d, want 403", code)
	}
	_, ownerID, ownerTok := register("owner", "agents/lab")
	_, pilotID, pilotTok := register("pilot", "agents/lab")
	_, labID, labTok := register("lab", "agents/lab")
	if _, _, tok := register("owner", "github.com/someone/else"); tok == "" {
		t.Fatal("the owner's message:any-repo principal could not register in an outside repository")
	}

	for _, r := range []struct{ method, path string }{
		{"GET", "/api/v1/coordination/inbox"},
		{"GET", "/api/v1/coordination/approvals"},
		{"POST", "/api/v1/coordination/approvals"},
		{"GET", "/api/v1/coordination/agents"},
	} {
		if code, _ := call(r.method, r.path, pilotTok, `{}`); code != http.StatusForbidden {
			t.Fatalf("%s %s with register only: %d, want 403", r.method, r.path, code)
		}
	}
	if code := send(pilotTok, ownerID); code != http.StatusForbidden {
		t.Fatalf("send with register only: %d, want 403", code)
	}
	if code := send(ownerTok, pilotID); code != http.StatusForbidden {
		t.Fatalf("send to a session whose principal lacks message: %d, want 403", code)
	}
	if code := send(labTok, ownerID); code != http.StatusCreated {
		t.Fatalf("send within one repository with message: %d, want 201", code)
	}
	if code, _ := call("POST", "/api/v1/coordination/sessions/"+labID+"/heartbeat", labTok, `{"repository":"agents/Vapula"}`); code != http.StatusForbidden {
		t.Fatalf("heartbeat moving outside the principal's repos: %d, want 403", code)
	}
	if code, _ := call("POST", "/api/v1/coordination/sessions/"+labID+"/heartbeat", labTok, `{"repository":"agents/other"}`); code != http.StatusOK {
		t.Fatalf("heartbeat moving within the principal's repos: %d, want 200", code)
	}
	// lab is now in agents/other and owner in agents/lab: lab has no
	// message:any-repo, so it cannot mail across.
	if code := send(labTok, ownerID); code != http.StatusForbidden {
		t.Fatalf("send across repositories without message:any-repo: %d, want 403", code)
	}
	if code, _ := call("GET", "/api/v1/coordination/agents", ownerTok, ""); code != http.StatusOK {
		t.Fatalf("agents for the owner's session: %d, want 200", code)
	}
}
