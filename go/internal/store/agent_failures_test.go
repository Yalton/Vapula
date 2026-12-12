package store

import (
	"context"
	"path/filepath"
	"testing"
	"time"
)

func TestBumpAgentFailuresCountsPerAgent(t *testing.T) {
	ctx := context.Background()
	st, err := Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	if err := st.EnqueueWorkItem(ctx, WorkItem{ID: "bead:o/r:b-1", SourceKind: "bead", ExternalID: "b-1", Repo: "o/r", AgentID: "local", PayloadJSON: `{"title":"t"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	for i, want := range []struct {
		agent string
		n     int
	}{{"local", 1}, {"local", 2}, {"local-coder", 1}, {"local", 3}} {
		n, err := st.BumpAgentFailures(ctx, "bead:o/r:b-1", want.agent)
		if err != nil || n != want.n {
			t.Fatalf("bump %d (%s) = %d, %v; want %d", i, want.agent, n, err, want.n)
		}
	}
}
