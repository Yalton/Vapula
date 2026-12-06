package main

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/server"
	"vapula.dev/vapula/internal/store"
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
	go func() {
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = httpSrv.Shutdown(shutCtx)
	}()

	fmt.Printf("vapulad listening on %s\n", cfg.ListenAddr)
	if err := httpSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		fmt.Fprintf(os.Stderr, "vapulad serve error: %v\n", err)
		os.Exit(1)
	}
}
