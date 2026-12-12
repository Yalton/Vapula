package server

import (
	"testing"
	"time"
)

// wait_for_job returns once the job is done, and says when it timed out
// instead (vap-ygek.11).
func TestWaitForJobReturnsWhenTheJobIsDone(t *testing.T) {
	old := waitPoll
	waitPoll = 20 * time.Millisecond
	defer func() { waitPoll = old }()
	srv, ts, _ := newTestServer(t, WithPassword("s3cr3t"))
	srv.auth.AddBearerToken("tok-1", "waygate")
	writeAgents(t, srv.cfg.StateDir)
	c := &mcpClient{t: t, url: ts.URL + "/mcp", token: "tok-1"}

	job, text, isErr := c.call("submit_job", map[string]any{"repo": "o/r", "task": "Fix the typo"})
	if isErr {
		t.Fatalf("submit_job: %s", text)
	}
	id := job["job_id"].(string)
	if out, text, isErr := c.call("wait_for_job", map[string]any{"job_id": id, "timeout_seconds": 0}); isErr || out["timed_out"] != true || out["done"] != false {
		t.Fatalf("wait with no time left: %s", text)
	}

	type result struct {
		out   map[string]any
		text  string
		isErr bool
	}
	got := make(chan result, 1)
	go func() {
		w := &mcpClient{t: t, url: ts.URL + "/mcp", token: "tok-1"}
		out, text, isErr := w.call("wait_for_job", map[string]any{"job_id": id, "timeout_seconds": 30})
		got <- result{out, text, isErr}
	}()
	time.Sleep(100 * time.Millisecond)
	if _, text, isErr := c.call("stop_job", map[string]any{"job_id": id}); isErr {
		t.Fatalf("stop_job: %s", text)
	}
	select {
	case r := <-got:
		if r.isErr || r.out["state"] != "stopped" || r.out["done"] != true || r.out["timed_out"] != false {
			t.Fatalf("wait_for_job = %s", r.text)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("wait_for_job did not return after the job stopped")
	}

	if _, text, isErr := c.call("wait_for_job", map[string]any{"job_id": id, "timeout_seconds": 301}); !isErr {
		t.Fatalf("timeout over the limit accepted: %s", text)
	}
	agents, text, isErr := c.call("list_agents", map[string]any{})
	if list, _ := agents["agents"].([]any); isErr || len(list) != 1 || list[0].(map[string]any)["id"] != "local" {
		t.Fatalf("list_agents = %s", text)
	}
}
