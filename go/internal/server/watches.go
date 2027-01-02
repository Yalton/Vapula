package server

import (
	"context"
	"fmt"
	"os"
	"slices"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/scheduler"
)

// A background watch that panics would end the whole process, and with it
// every job's supervision (vap-p7g43). Watch recovers it, logs it with its
// stack, files one agent fault and starts it again after a pause that doubles
// up to watchRestartMax, so the others run on. While a watch waits to start
// again /healthz answers 503 (vap-gjcs8).
var (
	watchRestartFirst = time.Minute
	watchRestartMax   = time.Hour
)

const watchPanicPhase = "watch_panicked"

// stoppedWatches are the watches that panicked and have not started again.
type stoppedWatches struct {
	mu    sync.Mutex
	names []string
}

func (w *stoppedWatches) set(name string, stopped bool) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.names = slices.DeleteFunc(w.names, func(n string) bool { return n == name })
	if stopped {
		w.names = append(w.names, name)
		slices.Sort(w.names)
	}
}

func (w *stoppedWatches) list() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return strings.Join(w.names, ", ")
}

// Watch runs run in the background until it returns. name is what the log,
// the fault and /healthz call it.
func (s *Server) Watch(ctx context.Context, name string, run func(context.Context)) {
	go func() {
		delay, filed := watchRestartFirst, false
		for {
			started := time.Now()
			problem := scheduler.Recovered(name, func() { run(ctx) })
			if problem == "" || ctx.Err() != nil {
				return
			}
			s.stopped.set(name, true)
			if !filed {
				// Filing is guarded too: it must not end what this protects.
				scheduler.Recovered(name+" fault report", func() {
					err := s.FileAgentFault(ctx, scheduler.AgentFault{
						Title:  fmt.Sprintf("Vapula's %s watch crashed", name),
						Phase:  watchPanicPhase,
						Detail: problem,
					})
					if filed = err == nil; err != nil {
						fmt.Fprintf(os.Stderr, "vapulad: %s watch: fault not filed: %v\n", name, err)
					}
				})
			}
			if time.Since(started) > watchRestartMax {
				delay = watchRestartFirst
			}
			select {
			case <-ctx.Done():
				return
			case <-time.After(delay):
			}
			delay = min(2*delay, watchRestartMax)
			s.stopped.set(name, false)
		}
	}()
}
