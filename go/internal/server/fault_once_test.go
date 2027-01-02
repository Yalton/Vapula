package server

import (
	"context"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/scheduler"
)

// slowFaultBeads takes long enough between listing and filing that two callers
// without a lock both file.
type slowFaultBeads struct {
	mu    sync.Mutex
	beads []adapters.SourceBead
}

func (f *slowFaultBeads) WithLabel(context.Context, string, string, bool) ([]adapters.SourceBead, error) {
	f.mu.Lock()
	open := append([]adapters.SourceBead(nil), f.beads...)
	f.mu.Unlock()
	time.Sleep(20 * time.Millisecond)
	return open, nil
}

func (f *slowFaultBeads) Create(_ context.Context, _ string, b adapters.NewBead) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.beads = append(f.beads, adapters.SourceBead{ID: "x-1", Title: b.Title, Labels: b.Labels})
	return "x-1", nil
}

func (f *slowFaultBeads) Note(context.Context, string, string, string) error { return nil }

// Jobs that meet one outage together file one fault.
func TestFaultsFiledTogetherMakeOneBead(t *testing.T) {
	srv, _, _ := newTestServer(t)
	srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
	beads := &slowFaultBeads{}
	srv.faultBeads = beads
	var wg sync.WaitGroup
	for range 4 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			f := scheduler.AgentFault{Title: "one outage", Phase: scheduler.PhaseForgeUnavailable, Detail: "no answer"}
			if err := srv.fileAgentFault(context.Background(), f); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	if len(beads.beads) != 1 {
		t.Fatalf("filed %d beads; want 1", len(beads.beads))
	}
}
