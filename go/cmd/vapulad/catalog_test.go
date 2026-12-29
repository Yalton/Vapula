package main

import (
	"context"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/config"
)

// The catalog stays off, and jobs get no URL, unless its address, owners,
// forge and read-only token are all there; a write-capable token file is
// never read in place of the missing one (vap-y6sk).
func TestCatalogIsOffUntilFullyConfigured(t *testing.T) {
	dir := t.TempDir()
	token := filepath.Join(dir, "catalog-token")
	full := config.Config{CatalogListen: "127.0.0.1:0", CatalogOwners: []string{"alice"}, ForgeURL: "http://forge.invalid", CatalogTokenFile: token}
	if err := os.WriteFile(filepath.Join(dir, "gitea-token"), []byte("bot-write-token"), 0o600); err != nil {
		t.Fatal(err)
	}
	for name, cfg := range map[string]config.Config{
		"no listen": {CatalogOwners: full.CatalogOwners, ForgeURL: full.ForgeURL, CatalogTokenFile: token},
		"no owners": {CatalogListen: full.CatalogListen, ForgeURL: full.ForgeURL, CatalogTokenFile: token},
		"no forge":  {CatalogListen: full.CatalogListen, CatalogOwners: full.CatalogOwners, CatalogTokenFile: token},
		"no token":  full,
		"wildcard":  {CatalogListen: "0.0.0.0:8794", CatalogOwners: full.CatalogOwners, ForgeURL: full.ForgeURL, CatalogTokenFile: token},
	} {
		if url := startCatalog(context.Background(), cfg); url != "" {
			t.Errorf("%s: catalog on at %s", name, url)
		}
	}
}

func TestCatalogServesOnItsOwnListener(t *testing.T) {
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, `{"data":[{"full_name":"alice/tool"}]}`)
	}))
	defer forge.Close()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := ln.Addr().String()
	ln.Close()
	token := filepath.Join(t.TempDir(), "catalog-token")
	if err := os.WriteFile(token, []byte("read-token\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	url := startCatalog(ctx, config.Config{CatalogListen: addr, CatalogOwners: []string{"alice"}, ForgeURL: forge.URL, CatalogTokenFile: token})
	if url != "http://"+addr {
		t.Fatalf("url %q", url)
	}
	resp, err := http.Get(url + "/search?q=tool")
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 || !strings.Contains(string(body), "alice/tool") || strings.Contains(string(body), "read-token") {
		t.Fatalf("%d %s", resp.StatusCode, body)
	}
}
