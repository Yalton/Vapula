package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

func tokenHash(tok string) string {
	sum := sha256.Sum256([]byte(tok))
	return hex.EncodeToString(sum[:])
}

// scopeFixture: a server with the owner's token, a scoped client
// "paperclip" and another scoped client, and one job of each plus a bead
// job nobody submitted.
func scopeFixture(t *testing.T) (*Server, string, *store.Store) {
	t.Helper()
	yes := true
	srv, ts, st := newTestServer(t, WithPassword("s3cr3t"), WithAPIClients(
		hostconfig.VapulaAPIClient{Name: "me", TokenSHA256: tokenHash("tok-owner"), Owner: true},
		hostconfig.VapulaAPIClient{Name: "paperclip", TokenSHA256: tokenHash("tok-pc"), Contacts: []string{"local"},
			Repos: []string{"vapula-bot/*"}, MaySubmitJobs: &yes, MaxOpenJobs: 2},
		hostconfig.VapulaAPIClient{Name: "other", TokenSHA256: tokenHash("tok-other"), Contacts: []string{"local"}, Repos: []string{"*/*"}},
	))
	writeAgents(t, srv.cfg.StateDir)
	ctx := context.Background()
	for _, th := range []store.Thread{
		{ID: "d-own", Kind: "direct", Contact: "local", Repo: "vapula-bot/scratch", Client: "paperclip"},
		{ID: "d-other", Kind: "direct", Contact: "local", Repo: "yalt/x", Client: "other"},
		{ID: "bead-x-1", Kind: "bead", Contact: "local", Repo: "yalt/x"},
	} {
		if err := st.CreateThread(ctx, th); err != nil {
			t.Fatal(err)
		}
	}
	return srv, ts.URL, st
}

func doReq(t *testing.T, method, url, token, body string) int {
	t.Helper()
	req, _ := http.NewRequest(method, url, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	return resp.StatusCode
}

// A scoped client reaches none of another client's or the fleet's jobs, by
// any thread route.
func TestScopedClientSeesOnlyItsOwnThreads(t *testing.T) {
	_, url, _ := scopeFixture(t)
	routes := []struct{ method, path, body string }{
		{"GET", "", ""},
		{"GET", "/events", ""},
		{"POST", "/stop", "{}"},
		{"POST", "/retry", "{}"},
		{"POST", "/review-again", "{}"},
		{"POST", "/handoff", `{"to":"local"}`},
		{"POST", "/messages", `{"text":"hi"}`},
		{"POST", "/agent-messages", `{"text":"hi"}`},
		{"PUT", "/usage-gate", `{"past_usage_gate":"off"}`},
		{"POST", "/dismiss", "{}"},
		{"DELETE", "", ""},
	}
	for _, id := range []string{"d-other", "bead-x-1", "nope"} {
		for _, rt := range routes {
			if code := doReq(t, rt.method, url+"/api/threads/"+id+rt.path, "tok-pc", rt.body); code != http.StatusNotFound {
				t.Errorf("paperclip %s /api/threads/%s%s = %d, want 404", rt.method, id, rt.path, code)
			}
		}
	}
	if code := doReq(t, "GET", url+"/api/threads/d-own", "tok-pc", ""); code != http.StatusOK {
		t.Errorf("paperclip GET its own thread = %d", code)
	}
	if code := doReq(t, "GET", url+"/api/v1/bench/suites", "tok-owner", ""); code != http.StatusOK {
		t.Errorf("owner GET bench suites = %d", code)
	}
	if code := doReq(t, "GET", url+"/api/threads/d-other", "tok-owner", ""); code != http.StatusOK {
		t.Errorf("owner GET another client's thread = %d", code)
	}
	for _, rt := range []struct{ method, path string }{
		{"GET", "/api/contacts/local/threads"}, {"POST", "/api/threads"},
		{"GET", "/api/projects"}, {"POST", "/api/projects"}, {"DELETE", "/api/projects/p-1"},
		{"GET", "/api/v1/bench/suites"}, {"GET", "/api/v1/bench/runs"}, {"POST", "/api/v1/bench/runs"},
		{"GET", "/api/inbox"}, {"POST", "/api/approvals/items/a-1/answer"},
	} {
		if code := doReq(t, rt.method, url+rt.path, "tok-pc", `{"repo":"vapula-bot/a"}`); code != http.StatusForbidden {
			t.Errorf("paperclip %s %s = %d, want 403", rt.method, rt.path, code)
		}
	}
}

// Outside its jobs a scoped client reaches only the jobs MCP and the agent
// and model lists; settings, agents, maintenance, alerts, mail and compute
// are the owner's (vap-pb5u).
func TestScopedClientCannotUseOwnerRoutes(t *testing.T) {
	_, url, _ := scopeFixture(t)
	for _, rt := range []struct{ method, path string }{
		{"GET", "/api/settings"}, {"GET", "/api/model-substitutes"}, {"PUT", "/api/settings"}, {"DELETE", "/api/agents/local"},
		{"GET", "/api/alerts"}, {"POST", "/api/alerts/dismiss"}, {"GET", "/api/v1/config/effective"},
		{"GET", "/api/maintenance/repos"}, {"POST", "/api/maintenance/repos"},
		{"POST", "/api/v1/compute/runs"}, {"GET", "/api/v1/compute/pool"},
		{"POST", "/mail-mcp"}, {"GET", "/api/operator-credentials"}, {"POST", "/api/coordination/sessions"},
		{"GET", "/api/provider-sign-ins"}, {"POST", "/api/provider-sign-ins/claude"}, {"GET", "/api/sign-ins/x"},
		{"POST", "/api/sign-ins/x/code"}, {"POST", "/api/sign-ins/x/cancel"},
	} {
		if code := doReq(t, rt.method, url+rt.path, "tok-pc", `{}`); code != http.StatusForbidden {
			t.Errorf("paperclip %s %s = %d, want 403", rt.method, rt.path, code)
		}
	}
	for _, rt := range []struct{ method, path, body string }{
		{"GET", "/api/contacts", ""}, {"GET", "/api/models", ""},
		{"POST", "/mcp", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`},
	} {
		if code := doReq(t, rt.method, url+rt.path, "tok-pc", rt.body); code != http.StatusOK {
			t.Errorf("paperclip %s %s = %d, want 200", rt.method, rt.path, code)
		}
	}
	if code := doReq(t, "GET", url+"/api/settings", "tok-owner", ""); code != http.StatusOK {
		t.Errorf("owner token GET settings = %d", code)
	}
	// A sign-in is the owner's web session's alone, not even an owner token's.
	if code := doReq(t, "POST", url+"/api/provider-sign-ins/claude", "tok-owner", "{}"); code != http.StatusForbidden {
		t.Errorf("owner token starts a sign-in: %d", code)
	}
}

// A scoped client with max_open_jobs queued or running jobs gets 429 with
// Retry-After and nothing is created; a job that ends frees its slot. The
// owner has no cap (vap-n1ap).
func TestScopedClientIsHeldToMaxOpenJobs(t *testing.T) {
	_, url, st := scopeFixture(t)
	submit := func(token string) (int, string) {
		req, _ := http.NewRequest("POST", url+"/api/contacts/local/threads", strings.NewReader(`{"repo":"vapula-bot/a","instruction":"x"}`))
		req.Header.Set("Authorization", "Bearer "+token)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode, resp.Header.Get("Retry-After")
	}
	// d-own is queued: one more fills paperclip's cap of 2.
	if code, _ := submit("tok-pc"); code != http.StatusOK {
		t.Fatalf("second open job = %d, want 200", code)
	}
	ids, _ := st.ThreadIDsOfClient(context.Background(), "paperclip")
	if code, retry := submit("tok-pc"); code != http.StatusTooManyRequests || retry != "60" {
		t.Fatalf("third open job = %d Retry-After %q, want 429 and 60", code, retry)
	}
	// The refusal says what happened and what to do, with the counts as
	// fields; over MCP the tool error carries the same message.
	req, _ := http.NewRequest("POST", url+"/api/contacts/local/threads", strings.NewReader(`{"repo":"vapula-bot/a","instruction":"x"}`))
	req.Header.Set("Authorization", "Bearer tok-pc")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	var refusal map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&refusal)
	resp.Body.Close()
	msg, _ := refusal["error"].(string)
	if refusal["code"] != "too_many_open_jobs" || refusal["open_jobs"] != float64(2) || refusal["max_open_jobs"] != float64(2) ||
		refusal["retry_after_seconds"] != float64(60) || !strings.HasPrefix(msg, "Not submitted: paperclip already has 2 jobs") {
		t.Fatalf("refusal body = %v", refusal)
	}
	pc := &mcpClient{t: t, url: url + "/mcp", token: "tok-pc"}
	if _, text, isErr := pc.call("submit_job", map[string]any{"repo": "vapula-bot/a", "task": "x"}); !isErr || text != msg {
		t.Fatalf("submit_job at the cap = %q (error %v), want the error %q", text, isErr, msg)
	}
	if after, _ := st.ThreadIDsOfClient(context.Background(), "paperclip"); len(after) != len(ids) {
		t.Fatalf("a refused submission created a thread: %d then %d", len(ids), len(after))
	}
	if err := st.UpdateThreadResult(context.Background(), "d-own", "pr", "", 7, ""); err != nil {
		t.Fatal(err)
	}
	if code, _ := submit("tok-pc"); code != http.StatusOK {
		t.Fatalf("after a job ended = %d, want 200", code)
	}
	for range 3 {
		if code, _ := submit("tok-owner"); code != http.StatusOK {
			t.Fatalf("owner submission = %d, want 200 (no cap)", code)
		}
	}
}

// Submissions outside the client's agents, repos or grants are refused
// before anything is created; an allowed one is recorded as the client's.
func TestScopedClientSubmitsOnlyWithinItsLimits(t *testing.T) {
	_, url, st := scopeFixture(t)
	for _, c := range []struct{ contact, body string }{
		{"claude", `{"repo":"vapula-bot/scratch","instruction":"x"}`},
		{"local", `{"repo":"yalt/x","instruction":"x"}`},
		{"local", `{"repo":"brand-new","instruction":"x"}`},
	} {
		if code := doReq(t, "POST", url+"/api/contacts/"+c.contact+"/threads", "tok-pc", c.body); code != http.StatusForbidden {
			t.Errorf("paperclip submit %s %s = %d, want 403", c.contact, c.body, code)
		}
	}
	if code := doReq(t, "POST", url+"/api/contacts/local/threads", "tok-pc", `{"repo":"vapula-bot/scratch","instruction":"x"}`); code != http.StatusOK {
		t.Fatalf("paperclip allowed submit = %d", code)
	}
	own, err := st.ThreadIDsOfClient(context.Background(), "paperclip")
	if err != nil || len(own) != 2 {
		t.Fatalf("paperclip's threads = %v, %v; want d-own and the new one", own, err)
	}
}

// Through the jobs MCP, a scoped client lists only its own jobs and cannot
// read or stop another's; the owner's token lists every job.
func TestJobsMCPScopesClients(t *testing.T) {
	_, url, _ := scopeFixture(t)
	pc := &mcpClient{t: t, url: url + "/mcp", token: "tok-pc"}
	out, _, isErr := pc.call("list_jobs", map[string]any{})
	jobs, _ := out["jobs"].([]any)
	if isErr || len(jobs) != 1 || jobs[0].(map[string]any)["job_id"] != "d-own" {
		t.Fatalf("paperclip list_jobs = %v (err %v); want only d-own", out, isErr)
	}
	for _, tool := range []string{"job_status", "stop_job"} {
		if _, text, isErr := pc.call(tool, map[string]any{"job_id": "d-other"}); !isErr || !strings.Contains(text, "not found") {
			t.Errorf("paperclip %s on another client's job = %q (err %v); want a not-found error", tool, text, isErr)
		}
	}
	if _, text, isErr := pc.call("submit_job", map[string]any{"repo": "yalt/x", "task": "x"}); !isErr || !strings.Contains(text, "may not work in yalt/x") {
		t.Errorf("paperclip submit_job outside its repos = %q (err %v)", text, isErr)
	}
	owner := &mcpClient{t: t, url: url + "/mcp", token: "tok-owner"}
	out, _, _ = owner.call("list_jobs", map[string]any{})
	if jobs, _ := out["jobs"].([]any); len(jobs) != 3 {
		t.Fatalf("owner list_jobs = %v; want all 3 jobs", out)
	}
}
