package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/netip"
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
// which the LAN reaches: the catalog has no login. A missing or refused
// setting, or no token, leaves the catalog off and vapulad running. The
// address is bound in the background (serveCatalog), so start never waits
// (vap-y6sk).
func startCatalog(ctx context.Context, cfg config.Config) string {
	if cfg.CatalogListen == "" {
		return ""
	}
	off := func(why string) string {
		fmt.Fprintf(os.Stderr, "vapulad: catalog off: %s\n", why)
		return ""
	}
	ip, err := config.CheckCatalogListen(cfg.CatalogListen)
	if err != nil {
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
	go serveCatalog(ctx, cfg, ip, handler)
	return "http://" + cfg.CatalogListen
}

var errNotBridge = errors.New("not the bridge's address")

// interfaceAddrs lists a network interface's addresses; ok is false while
// it does not exist (the docker bridge at boot). Tests replace it.
var interfaceAddrs = func(name string) ([]netip.Addr, bool) {
	iface, err := net.InterfaceByName(name)
	if err != nil {
		return nil, false
	}
	addrs, err := iface.Addrs()
	if err != nil {
		return nil, false
	}
	var out []netip.Addr
	for _, a := range addrs {
		if p, err := netip.ParsePrefix(a.String()); err == nil {
			out = append(out, p.Addr().Unmap())
		}
	}
	return out, true
}

// onTheBridge is nil for a loopback address or one of bridge's own,
// errNotBridge for any other once bridge exists, and an error to retry
// while it does not exist yet.
func onTheBridge(ip netip.Addr, bridge string) error {
	if ip.IsLoopback() {
		return nil
	}
	addrs, ok := interfaceAddrs(bridge)
	if !ok {
		return fmt.Errorf("no interface %s yet", bridge)
	}
	for _, a := range addrs {
		if a == ip {
			return nil
		}
	}
	return errNotBridge
}

// catalogBindEvery and catalogBindFor are how often and how long vapulad
// tries to bind the catalog address: the docker bridge it listens on can
// come up after vapulad at boot.
var (
	catalogBindEvery = 5 * time.Second
	catalogBindFor   = 5 * time.Minute
)

// serveCatalog binds the catalog address in the background, retrying, so
// vapulad's start never waits for it; a job given the URL meanwhile finds
// the catalog not answering yet, as the search-first skill allows.
func serveCatalog(ctx context.Context, cfg config.Config, ip netip.Addr, handler http.Handler) {
	var ln net.Listener
	var err error
	for deadline := time.Now().Add(catalogBindFor); ; {
		if err = onTheBridge(ip, cfg.CatalogBridge); err == errNotBridge {
			fmt.Fprintf(os.Stderr, "vapulad: catalog off: %s is not an address of %s; the catalog has no login\n", ip, cfg.CatalogBridge)
			return
		}
		if err == nil {
			if ln, err = net.Listen("tcp", cfg.CatalogListen); err == nil {
				break
			}
		}
		if time.Now().After(deadline) {
			fmt.Fprintf(os.Stderr, "vapulad: catalog off: could not listen on %s: %v\n", cfg.CatalogListen, err)
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(catalogBindEvery):
		}
	}
	srv := &http.Server{Handler: handler, ReadHeaderTimeout: 15 * time.Second, IdleTimeout: time.Minute}
	go func() {
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutCtx)
	}()
	fmt.Printf("vapulad: catalog listening on %s, owners %s\n", cfg.CatalogListen, strings.Join(cfg.CatalogOwners, ", "))
	_ = srv.Serve(ln)
}
