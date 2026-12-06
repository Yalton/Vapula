package main

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/server"
	"vapula.dev/vapula/internal/store"
	"vapula.dev/vapula/internal/verify"
)

func main() {
	cfg, err := config.LoadFromOS()
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapulad config error: %v\n", err)
		os.Exit(1)
	}
	st, err := store.Open(cfg.DBPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapulad store error: %v\n", err)
		os.Exit(1)
	}
	defer st.Close()

	srv := server.New(cfg, st)
	httpSrv := &http.Server{
		Addr:              cfg.ListenAddr,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 15 * time.Second,
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	sched := &scheduler.Scheduler{
		OwnerID: "vapulad",
		Store:   st,
		Beads:   adapters.CLIBeadsClient{},
		Executor: scheduler.PipelineExecutor{
			Driver:   harnesses.ClaudeDriver{Backend: harnesses.DockerCLIBackend{}},
			Verifier: verify.Verifier{Executor: runner.DockerExecutor{}, Store: st},
		},
		AgentSlots: map[string]int{"local": 4, "claude": 2, "codex": 2, "antigravity": 2},
		LeaseTTL:   5 * time.Minute,
	}
	go func() {
		ticker := time.NewTicker(5 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				_, _ = sched.Tick(ctx, 4)
			}
		}
	}()

	go func() {
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = httpSrv.Shutdown(shutCtx)
	}()

	fmt.Printf("vapulad listening on %s (ui=%s, db=%s)\n", cfg.ListenAddr, cfg.UIDir, cfg.DBPath)
	if err := httpSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		fmt.Fprintf(os.Stderr, "vapulad serve error: %v\n", err)
		os.Exit(1)
	}
	sched.Wait()
}
