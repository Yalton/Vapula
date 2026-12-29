package scheduler

import (
	"context"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// A job's container gets FLEET_CATALOG_URL while the catalog is on, and no
// such variable while it is off (vap-y6sk).
func TestAJobGetsTheCatalogURLOnlyWhenTheCatalogIsOn(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	engine := harnesses.AgentEngine{AgentID: "qwen", Name: "qwen", Runtime: "opencode", Provider: "local"}
	for _, url := range []string{"http://10.0.0.1:8794", ""} {
		g := GitPipelineExecutor{
			CatalogURL:   url,
			ResolveAgent: func(string) harnesses.AgentEngine { return engine },
		}
		item := &store.WorkItem{ID: "w-1", AgentID: "qwen", ExternalID: "d-1"}
		rt, cleanup, err := g.prepareAgentRuntime(context.Background(), item, "img", t.TempDir(), "d-1")
		if err != nil {
			t.Fatal(err)
		}
		cleanup()
		got, set := rt.workerEnv["FLEET_CATALOG_URL"]
		if url == "" && set {
			t.Errorf("catalog off: FLEET_CATALOG_URL = %q, want unset", got)
		}
		if url != "" && got != url {
			t.Errorf("catalog on: FLEET_CATALOG_URL = %q, want %q", got, url)
		}
	}
}
