package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"regexp"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// The clients (mail_mcp.py, approvals.js) take a question id as ai-<hex> and a batch as ab-<hex>.
var clientItemID = regexp.MustCompile(`^ai-[0-9a-f]+$`)

// An agent asks the owner, reconnects under a new session id, reads the answers, marks them
// acted on and withdraws the batch (vap-fc8t, vap-quw8). Another repository's session cannot.
func TestApprovalsSurviveAReconnectAndUseIDsTheClientsTake(t *testing.T) {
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
		var answer map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &answer)
		return w.Code, answer
	}
	session := func(repo, instance string) string {
		code, answer := call("POST", "/api/v1/coordination/sessions", "desk-tok",
			`{"agentId":"claude-local","runtime":"claude-code","repository":"`+repo+`","instanceId":"`+instance+`"}`)
		if code != http.StatusCreated {
			t.Fatalf("register: %d %v", code, answer)
		}
		return answer["sessionToken"].(string)
	}
	first := session("agents/Vapula", "claude-code:100:a")

	questions := `{"items":[` + func() string {
		out := ""
		for i := 0; i < 11; i++ {
			if i > 0 {
				out += ","
			}
			out += `{"title":"q","options":[{"key":"a","label":"A"}]}`
		}
		return out
	}() + `]}`
	code, asked := call("POST", "/api/v1/coordination/approvals", first, questions)
	if code != http.StatusCreated {
		t.Fatalf("ask: %d %v", code, asked)
	}
	batchID := asked["id"].(string)
	seen := map[string]bool{}
	for _, raw := range asked["items"].([]any) {
		id := raw.(string)
		if !clientItemID.MatchString(id) || seen[id] {
			t.Fatalf("item id %q is not a unique ai-<hex> id; items: %v", id, asked["items"])
		}
		seen[id] = true
	}
	itemID := asked["items"].([]any)[0].(string)
	if code, answer := call("POST", "/api/approvals/items/"+itemID+"/answer", "owner-tok", `{"answer":"a"}`); code != http.StatusOK {
		t.Fatalf("owner answers: %d %v", code, answer)
	}

	// The session reconnects: same agent and repository, new session id and token.
	again := session("agents/Vapula", "claude-code:200:b")
	code, batch := call("GET", "/api/v1/coordination/approvals/"+batchID, again, "")
	if code != http.StatusOK {
		t.Fatalf("check_answers by batch id after a reconnect: %d %v", code, batch)
	}
	got := batch["items"].([]any)[0].(map[string]any)
	if got["id"] != itemID || got["answer"] != "a" {
		t.Fatalf("first item = %v", got)
	}
	if code, answer := call("POST", "/api/v1/coordination/approvals/items/"+itemID+"/acted", again, `{"text":"done"}`); code != http.StatusOK {
		t.Fatalf("mark_acted on the id check_answers gave: %d %v", code, answer)
	}

	// Another repository's session of the same agent sees none of it.
	other := session("yalt/map", "claude-code:300:c")
	if code, _ := call("GET", "/api/v1/coordination/approvals/"+batchID, other, ""); code != http.StatusNotFound {
		t.Fatalf("other repository reads the batch: %d", code)
	}
	if code, _ := call("POST", "/api/v1/coordination/approvals/"+batchID+"/withdraw", other, `{}`); code != http.StatusNotFound {
		t.Fatalf("other repository withdraws the batch: %d", code)
	}
	if code, _ := call("POST", "/api/v1/coordination/approvals/items/"+itemID+"/acted", other, `{"text":"x"}`); code != http.StatusNotFound {
		t.Fatalf("other repository marks an item acted: %d", code)
	}
	if code, list := call("GET", "/api/v1/coordination/approvals", other, ""); code != http.StatusOK || len(list["batches"].([]any)) != 0 {
		t.Fatalf("other repository lists batches: %d %v", code, list)
	}

	if code, answer := call("POST", "/api/v1/coordination/approvals/"+batchID+"/withdraw", again, `{}`); code != http.StatusOK {
		t.Fatalf("withdraw after a reconnect: %d %v", code, answer)
	}
	code, batch = call("GET", "/api/v1/coordination/approvals/"+batchID, again, "")
	if code != http.StatusOK || batch["withdrawn"] != true || batch["items"].([]any)[0].(map[string]any)["acted"] != "done" {
		t.Fatalf("after withdraw: %d %v", code, batch)
	}
	if code, list := call("GET", "/api/v1/coordination/approvals", again, ""); code != http.StatusOK || len(list["batches"].([]any)) != 0 {
		t.Fatalf("a withdrawn batch is still listed: %d %v", code, list)
	}
	if code, _ := call("GET", "/api/v1/coordination/approvals/ab-000000000000", again, ""); code != http.StatusNotFound {
		t.Fatalf("unknown batch: %d", code)
	}
}
