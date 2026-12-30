package server

import (
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

type mcpClient struct {
	t     *testing.T
	url   string
	token string
	next  int
}

// post sends one JSON-RPC message; notify sends it without an id.
func (c *mcpClient) post(method string, params any, notify bool) (int, map[string]any) {
	c.t.Helper()
	msg := map[string]any{"jsonrpc": "2.0", "method": method}
	if params != nil {
		msg["params"] = params
	}
	if !notify {
		c.next++
		msg["id"] = c.next
	}
	raw, _ := json.Marshal(msg)
	req, _ := http.NewRequest(http.MethodPost, c.url, strings.NewReader(string(raw)))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	if c.token != "" {
		req.Header.Set("Authorization", "Bearer "+c.token)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		c.t.Fatalf("POST %s: %v", method, err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	var out map[string]any
	if len(body) > 0 {
		_ = json.Unmarshal(body, &out)
	}
	return resp.StatusCode, out
}

// call runs tools/call and returns the decoded tool payload and isError.
func (c *mcpClient) call(name string, args map[string]any) (map[string]any, string, bool) {
	c.t.Helper()
	code, out := c.post("tools/call", map[string]any{"name": name, "arguments": args}, false)
	if code != http.StatusOK || out["result"] == nil {
		c.t.Fatalf("tools/call %s: status %d reply %v", name, code, out)
	}
	res := out["result"].(map[string]any)
	text := res["content"].([]any)[0].(map[string]any)["text"].(string)
	isErr, _ := res["isError"].(bool)
	var payload map[string]any
	_ = json.Unmarshal([]byte(text), &payload)
	return payload, text, isErr
}

func writeAgents(t *testing.T, stateDir string) {
	t.Helper()
	settings := `{"version":1,"agents":[{"id":"local","name":"Local","handle":"local","avatar":"","engine":{"runtime":"opencode","provider":"local","model":"m1"},"modes":["direct"],"archived":false,"max_concurrent":1}],"fleet":{}}`
	if err := os.WriteFile(filepath.Join(stateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestJobsMCPOverHTTPWithBearerAuth(t *testing.T) {
	srv, ts, st := newTestServer(t, WithPassword("s3cr3t"))
	srv.auth.AddBearerToken("tok-1", "waygate")
	writeAgents(t, srv.cfg.StateDir)

	// Without the token the endpoint refuses.
	anon := &mcpClient{t: t, url: ts.URL + "/mcp"}
	if code, _ := anon.post("initialize", map[string]any{}, false); code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated initialize = %d, want 401", code)
	}

	c := &mcpClient{t: t, url: ts.URL + "/mcp", token: "tok-1"}
	code, init := c.post("initialize", map[string]any{
		"protocolVersion": "2025-03-26", "capabilities": map[string]any{},
		"clientInfo": map[string]any{"name": "waygate", "version": "0.1.0"},
	}, false)
	if code != http.StatusOK || init["error"] != nil {
		t.Fatalf("initialize: %d %v", code, init)
	}
	res := init["result"].(map[string]any)
	if res["protocolVersion"] != "2025-03-26" || res["serverInfo"].(map[string]any)["name"] != "vapula-jobs" {
		t.Fatalf("initialize result = %v", res)
	}
	if _, ok := res["capabilities"].(map[string]any)["tools"]; !ok {
		t.Fatalf("initialize lacks tools capability: %v", res)
	}
	if code, _ := c.post("notifications/initialized", map[string]any{}, true); code != http.StatusAccepted {
		t.Fatalf("notifications/initialized = %d, want 202", code)
	}
	if code, ping := c.post("ping", nil, false); code != http.StatusOK || ping["result"] == nil {
		t.Fatalf("ping = %d %v", code, ping)
	}

	_, list := c.post("tools/list", nil, false)
	tools := list["result"].(map[string]any)["tools"].([]any)
	names := []string{}
	for _, raw := range tools {
		tool := raw.(map[string]any)
		names = append(names, tool["name"].(string))
		if schema, ok := tool["inputSchema"].(map[string]any); !ok || schema["type"] != "object" {
			t.Fatalf("tool %v lacks an object inputSchema", tool["name"])
		}
	}
	if got := strings.Join(names, ","); got != "submit_job,large_job_budget,job_status,send_message,stop_job,list_jobs,list_beads,show_bead,create_bead,add_label,note_bead,handoff_project,wait_for_job,list_agents" {
		t.Fatalf("tools = %s", got)
	}

	// Refusals come back as isError results, not JSON-RPC errors.
	if _, text, isErr := c.call("submit_job", map[string]any{"repo": "typo", "task": "x"}); !isErr || !strings.Contains(text, "new_repo") {
		t.Fatalf("bare repo name without new_repo: isErr=%v %s", isErr, text)
	}
	if _, text, isErr := c.call("submit_job", map[string]any{"repo": "o/r", "task": "x", "contact": "nobody"}); !isErr || !strings.Contains(text, "local") {
		t.Fatalf("unknown contact: isErr=%v %s", isErr, text)
	}

	job, text, isErr := c.call("submit_job", map[string]any{"repo": "o/r", "task": "Fix the typo in README"})
	if isErr {
		t.Fatalf("submit_job: %s", text)
	}
	id, _ := job["job_id"].(string)
	if id == "" || job["state"] != "queued" || job["contact"] != "local" || job["branch"] != "vapula/"+id || job["created_at"] == "" || job["updated_at"] == "" {
		t.Fatalf("submit_job = %v", job)
	}
	// The job reaches the scheduler: the local agent can claim its work item.
	item, ok, err := st.ClaimNextWorkItem(t.Context(), "test", map[string]int{"local": 1}, time.Minute, time.Now().Add(time.Hour))
	if err != nil || !ok || item.ExternalID != id || item.AgentID != "local" {
		t.Fatalf("claim = (%+v, %v, %v), want the work item for %s", item, ok, err, id)
	}

	// What was kept of unpublished work reaches the tool from the attempt.
	if _, err := st.StartAttempt(t.Context(), store.Attempt{ThreadID: id, WorkItemID: item.ID}, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := st.SetKept(t.Context(), item.ID, "kept in x.", time.Now()); err != nil {
		t.Fatal(err)
	}
	if status, text, isErr := c.call("job_status", map[string]any{"job_id": id}); isErr || status["kept"] != "kept in x." {
		t.Fatalf("job_status without what was kept: %s", text)
	}
	if status, text, isErr := c.call("job_status", map[string]any{"job_id": id}); isErr || status["job_id"] != id || status["done"] != false {
		t.Fatalf("job_status: %s", text)
	}
	if out, text, isErr := c.call("list_jobs", map[string]any{"repo": "o/r"}); isErr || len(out["jobs"].([]any)) != 1 {
		t.Fatalf("list_jobs: %s", text)
	}
	if out, text, isErr := c.call("send_message", map[string]any{"job_id": id, "text": "also fix CHANGELOG"}); isErr || out["ok"] != true {
		t.Fatalf("send_message: %s", text)
	}
	if stopped, text, isErr := c.call("stop_job", map[string]any{"job_id": id}); isErr || stopped["state"] != "stopped" || stopped["done"] != true {
		t.Fatalf("stop_job: %s", text)
	}
	if _, text, isErr := c.call("job_status", map[string]any{"job_id": "d-missing"}); !isErr || !strings.Contains(text, "not found") {
		t.Fatalf("job_status of a missing job: %s", text)
	}

	proj, text, isErr := c.call("handoff_project", map[string]any{"repo": "o/r", "epics": []string{"r-1"}})
	if isErr {
		t.Fatalf("handoff_project: %s", text)
	}
	if p := proj["project"].(map[string]any); p["repo"] != "o/r" || p["state"] != "active" || p["agent"] != "local" {
		t.Fatalf("handoff_project = %v", proj)
	}
	again, text, isErr := c.call("handoff_project", map[string]any{"repo": "o/r", "epics": []string{"r-1"}})
	if isErr || again["existing"] != true || again["project"].(map[string]any)["id"] != proj["project"].(map[string]any)["id"] {
		t.Fatalf("repeated handoff_project made a second project: %s", text)
	}
	enrolled := false
	for _, er := range srv.EnrolledProjectRepos() {
		if er.Repo == "o/r" && len(er.Epics) == 1 && er.Epics[0] == "r-1" {
			enrolled = true
		}
	}
	if !enrolled {
		t.Fatal("handoff_project did not enroll o/r for intake")
	}

	// A cross-site browser Origin is refused; GET has no SSE stream.
	req, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"ping"}`))
	req.Header.Set("Authorization", "Bearer tok-1")
	req.Header.Set("Origin", "http://evil.example")
	if resp, err := http.DefaultClient.Do(req); err != nil || resp.StatusCode != http.StatusForbidden {
		t.Fatalf("cross-site origin: %v %v", err, resp)
	}
	get, _ := http.NewRequest(http.MethodGet, ts.URL+"/mcp", nil)
	get.Header.Set("Authorization", "Bearer tok-1")
	if resp, err := http.DefaultClient.Do(get); err != nil || resp.StatusCode != http.StatusMethodNotAllowed {
		t.Fatalf("GET /mcp: %v %v", err, resp)
	}
}

// vap-q350: job_status says why a queued job has not started, so a
// dispatcher can tell a job waiting for a slot from a broken one.
func TestJobStatusSaysWhyAQueuedJobWaits(t *testing.T) {
	srv, ts, st := newTestServer(t, WithPassword("s3cr3t"))
	srv.auth.AddBearerToken("tok-1", "waygate")
	writeAgents(t, srv.cfg.StateDir)
	c := &mcpClient{t: t, url: ts.URL + "/mcp", token: "tok-1"}
	submit := func(task string) string {
		t.Helper()
		job, text, isErr := c.call("submit_job", map[string]any{"repo": "o/r", "task": task})
		if isErr {
			t.Fatalf("submit_job: %s", text)
		}
		return job["job_id"].(string)
	}
	queue := func(id string) map[string]any {
		t.Helper()
		status, text, isErr := c.call("job_status", map[string]any{"job_id": id})
		if isErr {
			t.Fatalf("job_status: %s", text)
		}
		q, _ := status["queue"].(map[string]any)
		return q
	}

	first := submit("Fix the typo in README")
	if q := queue(first); q == nil || q["blocker"] != "" {
		t.Fatalf("queue of a job nothing blocks = %v", q)
	}
	second := submit("Fix the typo in CHANGELOG")
	// One job takes the local agent's only slot; the other must wait.
	item, ok, err := st.ClaimNextWorkItem(t.Context(), "test", map[string]int{"local": 1}, time.Hour, time.Now())
	if err != nil || !ok {
		t.Fatalf("claim: %v %v", ok, err)
	}
	running, waiting := first, second
	if item.ExternalID == second {
		running, waiting = second, first
	}
	q := queue(waiting)
	if q == nil || q["blocker"] != "slots" || q["running"] != float64(1) || q["slots"] != float64(1) ||
		q["reason"] != "waiting for a slot on agent local: 1 of 1 in use" {
		t.Fatalf("queue of a job waiting for a slot = %v", q)
	}
	if q := queue(running); q != nil {
		t.Fatalf("a claimed job still reports a queue: %v", q)
	}
}

func TestMailMCPMovedToItsOwnPath(t *testing.T) {
	srv, ts, _ := newTestServer(t, WithPassword("s3cr3t"))
	srv.auth.AddBearerToken("tok-1", "agent")
	c := &mcpClient{t: t, url: ts.URL + "/mail-mcp", token: "tok-1"}
	code, init := c.post("initialize", map[string]any{"protocolVersion": "1999-01-01"}, false)
	res, _ := init["result"].(map[string]any)
	if code != http.StatusOK || res["serverInfo"].(map[string]any)["name"] != "vapula-mail" || res["protocolVersion"] != "2025-11-25" {
		t.Fatalf("mail initialize: %d %v", code, init)
	}
	_, list := c.post("tools/list", nil, false)
	if n := len(list["result"].(map[string]any)["tools"].([]any)); n != 7 {
		t.Fatalf("mail tools = %d, want 7", n)
	}
}

// A job is done only once no agent works on it: a publishing job (a running
// job whose work is being checked or pushed) is not (vap-j29d).
func TestJobViewIsDoneOnlyInAFinishedState(t *testing.T) {
	for state, want := range map[string]bool{
		"queued": false, "held": false, "running": false, "publishing": false, "": false,
		"done": true, "merged": true, "needs-you": true, "stalled": true, "failed": true, "cancelled": true,
	} {
		if got := jobView(map[string]any{"id": "d-1", "kind": "direct", "state": state})["done"]; got != want {
			t.Errorf("state %q: done %v, want %v", state, got, want)
		}
	}
}
