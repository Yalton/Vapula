package main

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"os"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/catalog"
	"vapula.dev/vapula/internal/config"
)

// startCatalog serves the workers' read-only forge catalog on its own
// listener, VAPULA_CATALOG_LISTEN, and returns the URL jobs get as
// FLEET_CATALOG_URL; "" when it is off. It is not on vapulad's main port,
// which the LAN reaches: the catalog has no login. A missing setting or
// token, or an address that cannot be bound, leaves the catalog off and
// vapulad running (vap-y6sk).
func startCatalog(ctx context.Context, cfg config.Config) string {
	if cfg.CatalogListen == "" {
		return ""
	}
	off := func(why string) string {
		fmt.Fprintf(os.Stderr, "vapulad: catalog off: %s\n", why)
		return ""
	}
	if err := config.CheckCatalogListen(cfg.CatalogListen); err != nil {
		return off(err.Error())
	}
	if len(cfg.CatalogOwners) == 0 {
		return off("no owners (VAPULA_CATALOG_OWNERS or FLEET_CATALOG_OWNERS)")
	}
	if cfg.ForgeURL == "" {
		return off("no VAPULA_FORGE_URL")
	}
	// Only the catalog's own read-only token: never the bot's, which can write.
	raw, err := os.ReadFile(cfg.CatalogTokenFile)
	token := strings.TrimSpace(string(raw))
	if err != nil || token == "" {
		return off("no read-only token in " + cfg.CatalogTokenFile)
	}
	handler, err := catalog.New(adapters.NewForgejoCatalog(cfg.ForgeURL, token), cfg.CatalogOwners, catalog.DefaultLimits())
	if err != nil {
		return off(err.Error())
	}
	handler.Log = func(line string) { fmt.Println(line) }
	ln, err := listenRetrying(ctx, cfg.CatalogListen, 10)
	if err != nil {
		return off(err.Error())
	}
	srv := &http.Server{Handler: handler, ReadHeaderTimeout: 15 * time.Second, IdleTimeout: time.Minute}
	go func() { _ = srv.Serve(ln) }()
	go func() {
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutCtx)
	}()
	fmt.Printf("vapulad: catalog listening on %s, owners %s\n", cfg.CatalogListen, strings.Join(cfg.CatalogOwners, ", "))
	return "http://" + cfg.CatalogListen
}

// listenRetrying binds addr, trying once a second: the docker bridge the
// catalog listens on can come up just after vapulad at boot.
func listenRetrying(ctx context.Context, addr string, tries int) (net.Listener, error) {
	var err error
	for i := 0; i < tries; i++ {
		var ln net.Listener
		if ln, err = net.Listen("tcp", addr); err == nil {
			return ln, nil
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(time.Second):
		}
	}
	return nil, err
}
