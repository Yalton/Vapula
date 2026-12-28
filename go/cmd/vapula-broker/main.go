package main

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"vapula.dev/vapula/internal/broker"
	"vapula.dev/vapula/internal/config"
)

func main() {
	cfg, err := config.LoadFromOS()
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker config error: %v\n", err)
		os.Exit(1)
	}
	if len(os.Args) > 1 && os.Args[1] == "login" {
		os.Exit(runLogin(os.Args[2:], cfg, runInteractive))
	}
	if err := ensureBrokerDirs(cfg.BrokerHome); err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker dir error: %v\n", err)
		os.Exit(1)
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	grants := broker.NewGrantTable(filepath.Join(cfg.BrokerHome, "usage"), time.Now)
	// Running jobs keep their grants across a broker restart.
	if err := grants.Persist(filepath.Join(cfg.BrokerHome, "grants.json")); err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker: saved grants not loaded: %v\n", err)
	}
	creds := broker.NewCredentialStore(filepath.Join(cfg.BrokerHome, "credentials"), 2*time.Minute)

	sockPath := filepath.Join(cfg.BrokerHome, "admin.sock")
	// Sign-ins from the page (vap-c4f8): first remove what an attempt
	// interrupted by a restart left behind.
	signIns := broker.NewSignIns(cfg.BrokerHome, filepath.Join(cfg.BrokerHome, "credentials"), cfg.WorkerImage)
	signIns.Installed = creds.ForgetUsage
	signIns.Sweep(broker.SignInContainers())
	admin := broker.Admin{Grants: grants, Creds: creds, SignIns: signIns, Upstream: cfg.BrokerUpstream}
	if _, err := admin.ServeAdmin(ctx, sockPath); err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker admin socket error: %v\n", err)
		os.Exit(1)
	}

	handler, err := broker.NewProxyHandler(grants, creds, cfg.BrokerUpstream)
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapula-broker proxy error: %v\n", err)
		os.Exit(1)
	}
	srv := &http.Server{
		Addr:              cfg.BrokerListen,
		Handler:           handler,
		ReadHeaderTimeout: 15 * time.Second,
	}
	// On SIGTERM, open requests get shutdownGrace to finish before the broker
	// exits; their grants are saved, so a worker's next request after the
	// restart is still admitted.
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), shutdownGrace)
		defer cancel()
		_ = srv.Shutdown(shutCtx)
	}()

	fmt.Printf("vapula-broker listening on %s, upstream %s\n", cfg.BrokerListen, cfg.BrokerUpstream)
	if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		fmt.Fprintf(os.Stderr, "vapula-broker serve error: %v\n", err)
		os.Exit(1)
	}
	<-stopped
}

// shutdownGrace stays under systemd's default 90 s stop timeout.
const shutdownGrace = 60 * time.Second

func ensureBrokerDirs(home string) error {
	for _, sub := range []string{"", "credentials", "credentials/claude", "credentials/codex", "credentials/waygate", "usage"} {
		dir := filepath.Join(home, sub)
		if err := os.MkdirAll(dir, 0o700); err != nil {
			return err
		}
		if err := os.Chmod(dir, 0o700); err != nil {
			return err
		}
	}
	return nil
}
