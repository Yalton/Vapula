package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sort"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// The roster shows a caller only sessions in repositories both principals
// may use; the owner's sessions also see one another anywhere (vap-ygek.39).
func TestCoordRosterShowsOnlySharedRepositories(t *testing.T) {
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
			spec("owner2", ownerCoordScopes, "agents/*"),
			spec("lab", []string{hostconfig.ScopeRegister, hostconfig.ScopeDiscover, hostconfig.ScopeMessage}, "agents/lab"),
			spec("other", []string{hostconfig.ScopeRegister, hostconfig.ScopeMessage}, "agents/other", "agents/lab"),
			spec("quiet", []string{hostconfig.ScopeRegister, hostconfig.ScopeDiscover}, "agents/lab"),
		}}}
	})
	call := func(method, path, token, body string) (int, []byte) {
		req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		return w.Code, w.Body.Bytes()
	}
	register := func(principal, repo string) (string, string) {
		_, raw := call("POST", "/api/v1/coordination/sessions", principal+"-tok",
			`{"agentId":"`+principal+`","runtime":"claude","repository":"`+repo+`","instanceId":"`+principal+repo+`"}`)
		var a map[string]any
		_ = json.Unmarshal(raw, &a)
		id, _ := a["sessionId"].(string)
		tok, _ := a["sessionToken"].(string)
		if tok == "" {
			t.Fatalf("register %s in %s: %s", principal, repo, raw)
		}
		return id, tok
	}
	roster := func(tok string) string {
		code, raw := call("GET", "/api/v1/coordination/agents", tok, "")
		if code != http.StatusOK {
			t.Fatalf("roster: %d %s", code, raw)
		}
		var rows []map[string]any
		_ = json.Unmarshal(raw, &rows)
		var out []string
		for _, r := range rows {
			repo, _ := r["repository"].(string)
			mail := "-"
			if r["mailable"] == true {
				mail = "mail"
			}
			out = append(out, r["agentId"].(string)+"@"+repo+":"+mail)
		}
		sort.Strings(out)
		return strings.Join(out, " ")
	}

	_, ownerTok := register("owner", "agents/lab")
	register("owner2", "agents/secret")
	register("owner2", "")
	_, labTok := register("lab", "agents/lab")
	register("other", "agents/other")
	register("other", "agents/lab")
	_, quietTok := register("quiet", "agents/lab")
	// Rows in the store that vapulad holds no session for, as after a
	// restart before they register again: their principal is unknown, so
	// they are judged on the caller's side, as a send to them would be.
	now := time.Now().Unix()
	for _, cs := range []store.CoordSession{
		{ID: "cs-01", PrincipalID: "ghost", InstanceID: "g", TokenHash: "g", Runtime: "claude", Repo: "agents/lab", Status: "idle", CapabilitiesJSON: "{}", StartedAt: now, LastHeartbeatAt: now, ExpiresAt: now + 120},
		{ID: "cs-02", PrincipalID: "stale", InstanceID: "q", TokenHash: "q", Runtime: "claude", Repo: "agents/other", Status: "idle", CapabilitiesJSON: "{}", StartedAt: now, LastHeartbeatAt: now, ExpiresAt: now + 120},
	} {
		if err := st.UpsertCoordSession(context.Background(), cs); err != nil {
			t.Fatal(err)
		}
	}

	// lab sees only agents/lab sessions; it mails those with message.
	if got, want := roster(labTok), "ghost@agents/lab:mail lab@agents/lab:mail other@agents/lab:mail owner@agents/lab:mail quiet@agents/lab:-"; got != want {
		t.Errorf("lab's roster = %q, want %q", got, want)
	}
	// quiet lacks message, so it can mail no one.
	if got, want := roster(quietTok), "ghost@agents/lab:- lab@agents/lab:- other@agents/lab:- owner@agents/lab:- quiet@agents/lab:-"; got != want {
		t.Errorf("quiet's roster = %q, want %q", got, want)
	}
	// The owner sees everything it may use, and its other sessions anywhere.
	if got, want := roster(ownerTok), "ghost@agents/lab:mail lab@agents/lab:mail other@agents/lab:mail other@agents/other:- owner2@:mail owner2@agents/secret:mail owner@agents/lab:mail quiet@agents/lab:- stale@agents/other:mail"; got != want {
		t.Errorf("owner's roster = %q, want %q", got, want)
	}
}
