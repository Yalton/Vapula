package scheduler

import (
	"bytes"
	"log"
	"os"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// vap-3m4zc: a marked job is resolved with its mark, and its start is logged
// with the reason; background work is neither.
func TestAMarkedJobIsResolvedAndLogged(t *testing.T) {
	var out bytes.Buffer
	log.SetOutput(&out)
	t.Cleanup(func() { log.SetOutput(os.Stderr) })
	g := GitPipelineExecutor{
		ResolveAgent:  func(string) harnesses.AgentEngine { return harnesses.AgentEngine{Name: "background"} },
		ResolveMarked: func(_, mark string) harnesses.AgentEngine { return harnesses.AgentEngine{Name: mark} },
	}
	for payload, want := range map[string]string{
		`{}`:                                "background",
		`{"basic":true}`:                    store.BasicKey,
		`{"owner_asked":"fix the sign-in"}`: store.OwnerAskedKey,
	} {
		item := &store.WorkItem{ExternalID: "d-1", AgentID: "claude", PayloadJSON: payload}
		if got := g.resolveFor(item, "claude").Name; got != want {
			t.Errorf("%s resolved as %q, want %q", payload, got, want)
		}
		logOwnerAsked(item, "claude")
	}
	want := `usage guard: owner-asked start: reason="fix the sign-in" provider=claude job=d-1 agent=claude`
	if got := out.String(); !strings.Contains(got, want) || strings.Count(got, "owner-asked start") != 1 {
		t.Errorf("log = %q", got)
	}
}
