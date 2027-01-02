package server

import (
	"context"
	"sync/atomic"
	"testing"
	"time"
)

// A watch that panics starts again after a growing pause, never at once, and
// is no longer reported stopped.
func TestWatchStartsAgainAfterAPause(t *testing.T) {
	first, most := watchRestartFirst, watchRestartMax
	watchRestartFirst, watchRestartMax = 50*time.Millisecond, time.Second
	t.Cleanup(func() { watchRestartFirst, watchRestartMax = first, most })

	s := &Server{}
	var runs atomic.Int32
	starts := make(chan time.Time, 8)
	running := make(chan struct{})
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	s.Watch(ctx, "flaky", func(ctx context.Context) {
		starts <- time.Now()
		if runs.Add(1) < 3 {
			panic("boom")
		}
		close(running)
		<-ctx.Done()
	})
	select {
	case <-running:
	case <-time.After(5 * time.Second):
		t.Fatalf("runs = %d; want a third start", runs.Load())
	}
	a, b, c := <-starts, <-starts, <-starts
	if b.Sub(a) < 50*time.Millisecond || c.Sub(b) < 100*time.Millisecond {
		t.Errorf("pauses = %s, %s; want at least 50ms then 100ms", b.Sub(a), c.Sub(b))
	}
	if names := s.stopped.list(); names != "" {
		t.Errorf("stopped = %q after the restart", names)
	}
}
