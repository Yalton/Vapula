package main

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/runner"
)

func main() {
	cfg, err := config.LoadFromOS()
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapula-runner config error: %v\n", err)
		os.Exit(1)
	}
	secretBytes, err := os.ReadFile(filepath.Join(cfg.StateDir, "runner-ticket.secret"))
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapula-runner secret error: %v\n", err)
		os.Exit(1)
	}
	secret := strings.TrimSpace(string(secretBytes))
	if _, err := runner.CheckSecret(secret); err != nil {
		fmt.Fprintf(os.Stderr, "vapula-runner secret invalid: %v\n", err)
		os.Exit(1)
	}

	srv := runner.NewServer(secret, runner.DockerExecutor{})
	httpSrv := &http.Server{
		Addr:              cfg.RunnerListen,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 15 * time.Second,
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	go func() {
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = httpSrv.Shutdown(shutCtx)
	}()

	fmt.Printf("vapula-runner listening on %s\n", cfg.RunnerListen)
	if err := httpSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		fmt.Fprintf(os.Stderr, "vapula-runner serve error: %v\n", err)
		os.Exit(1)
	}
}
