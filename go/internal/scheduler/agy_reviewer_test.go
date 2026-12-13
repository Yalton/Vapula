package scheduler

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// The PR reviewer runs in the author's container, so a job whose reviewer
// may run on Antigravity gets the Antigravity login even when its author
// runs elsewhere; other jobs do not (vap-isog).
func TestTheAntigravityLoginFollowsTheReviewer(t *testing.T) {
	home := t.TempDir()
	auth := filepath.Join(home, "agent-fleet", "antigravity", ".gemini")
	if err := os.MkdirAll(auth, 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOME", home)
	engines := map[string]harnesses.AgentEngine{
		"qwen":   {AgentID: "qwen", Name: "qwen", Runtime: "opencode", Provider: "local"},
		"nova":   {AgentID: "nova", Name: "nova", Runtime: "auto", Models: map[string]string{"claude": "opus", "antigravity": "gem"}},
		"claude": {AgentID: "claude", Name: "claude", Runtime: "claude-code", Provider: "claude"},
	}
	for reviewer, want := range map[string]bool{"nova": true, "claude": false} {
		g := GitPipelineExecutor{
			ResolveAgent: func(id string) harnesses.AgentEngine { return engines[id] },
			ReviewAgent:  func(string) string { return reviewer },
		}
		item := &store.WorkItem{ID: "w-1", AgentID: "qwen", ExternalID: "d-1"}
		rt, cleanup, err := g.prepareAgentRuntime(context.Background(), item, "img", t.TempDir(), "d-1")
		if err != nil {
			t.Fatal(err)
		}
		cleanup()
		if got := rt.workerEnv["VAPULA_AGY_AUTH_DIR"] == auth; got != want {
			t.Errorf("reviewer %s: login mounted = %v, want %v", reviewer, got, want)
		}
	}
}
