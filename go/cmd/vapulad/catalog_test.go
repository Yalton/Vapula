package main

import (
	"context"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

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
		"public":    {CatalogListen: "192.0.2.10:8794", CatalogOwners: full.CatalogOwners, ForgeURL: full.ForgeURL, CatalogTokenFile: token},
		"hostname":  {CatalogListen: "localhost:8794", CatalogOwners: full.CatalogOwners, ForgeURL: full.ForgeURL, CatalogTokenFile: token},
	} {
		if url := startCatalog(context.Background(), cfg); url != "" {
			t.Errorf("%s: catalog on at %s", name, url)
		}
	}
}

// vapulad's start does not wait for the catalog address: it is bound in the
// background, retried while taken, and served once free (vap-y6sk review).
func TestCatalogBindsInTheBackground(t *testing.T) {
	oldEvery, oldFor := catalogBindEvery, catalogBindFor
	catalogBindEvery, catalogBindFor = 20*time.Millisecond, 30*time.Second
	t.Cleanup(func() { catalogBindEvery, catalogBindFor = oldEvery, oldFor })
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/v1/users/alice" {
			_, _ = io.WriteString(w, `{"id":1}`)
			return
		}
		_, _ = io.WriteString(w, `{"data":[{"full_name":"alice/tool"}]}`)
	}))
	defer forge.Close()
	taken, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := taken.Addr().String()
	token := filepath.Join(t.TempDir(), "catalog-token")
	if err := os.WriteFile(token, []byte("read-token\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	start := time.Now()
	url := startCatalog(ctx, config.Config{CatalogListen: addr, CatalogOwners: []string{"alice"}, ForgeURL: forge.URL, CatalogTokenFile: token})
	if url != "http://"+addr || time.Since(start) > time.Second {
		t.Fatalf("url %q after %s", url, time.Since(start))
	}
	taken.Close() // the address comes free, as docker0 does at boot
	var resp *http.Response
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		if resp, err = http.Get(url + "/search?q=tool"); err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("catalog never answered: %v", err)
		}
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 || !strings.Contains(string(body), "alice/tool") || strings.Contains(string(body), "read-token") {
		t.Fatalf("%d %s", resp.StatusCode, body)
	}
}

// A private address is served only when it is the bridge's own: a LAN
// address is never bound, and the bridge not existing yet is waited for.
func TestCatalogListensOnlyOnTheBridgesOwnAddress(t *testing.T) {
	old := interfaceAddrs
	t.Cleanup(func() { interfaceAddrs = old })
	bridge := netip.MustParseAddr("172.17.0.1")
	exists := false
	interfaceAddrs = func(name string) ([]netip.Addr, bool) {
		if name != "docker0" || !exists {
			return nil, false
		}
		return []netip.Addr{bridge}, true
	}
	if err := onTheBridge(bridge, "docker0"); err == nil || err == errNotBridge {
		t.Errorf("bridge missing: %v, want retry", err)
	}
	exists = true
	if err := onTheBridge(bridge, "docker0"); err != nil {
		t.Errorf("bridge address: %v", err)
	}
	if err := onTheBridge(netip.MustParseAddr("10.1.2.3"), "docker0"); err != errNotBridge {
		t.Errorf("LAN address: %v, want refused", err)
	}
	if err := onTheBridge(netip.MustParseAddr("127.0.0.1"), "docker0"); err != nil {
		t.Errorf("loopback: %v", err)
	}
}
