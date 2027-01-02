// Package config is the single configuration loader for Vapula Go binaries.
// All environment variable reads live here so downstream packages receive
// explicit typed Config values instead of scattering os.Getenv calls.
package config

import (
	"fmt"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// Config holds runtime configuration shared by vapulad, vapula-broker,
// vapula-runner, and operator CLI entrypoints.
type Config struct {
	ListenAddr   string
	StateDir     string
	DBPath       string
	BrokerListen string
	BrokerHome   string
	// BrokerLoginHome is where `vapula-broker login` stores a login: the
	// installed broker's home (VAPULA_BROKER_HOME, which its unit sets, else
	// ~/agent-fleet/broker), not a test or dev state dir.
	BrokerLoginHome string
	BrokerUpstream  string
	RunnerListen    string
	UIDir           string
	PublicURL       string
	ForgeURL        string
	ForgeTokenFile  string
	// OwnerForgeTokenFile holds the owner's forge token, used only to give
	// the bot write access on the owner's new repositories.
	OwnerForgeTokenFile string
	GitHubToken         string
	GitHubTokenFile     string
	ModelBaseURL        string
	ModelID             string
	// DefaultModels is the model a new agent starts with, per provider
	// (VAPULA_DEFAULT_MODELS="claude=<model>,codex=<model>"). A provider with
	// none starts blank and the owner picks one from its list.
	DefaultModels map[string]string
	ModelAPIKey   string
	WorkerImage   string
	RequireAuth   bool
	// CommitName and CommitEmail are the author and committer of the commits
	// vapulad makes (VAPULA_COMMIT_NAME, VAPULA_COMMIT_EMAIL).
	CommitName  string
	CommitEmail string
	// ModelTiersFile replaces the model tier table Vapula ships
	// (model_tiers.yaml) when set (VAPULA_MODEL_TIERS).
	ModelTiersFile string
	// CatalogListen is where the workers' read-only forge catalog listens
	// (VAPULA_CATALOG_LISTEN, such as the docker bridge's address and a
	// port); empty or "off" leaves the catalog off. vapulad serves it only
	// on a loopback address or the docker bridge's (CheckCatalogListen,
	// CatalogBridge): the catalog has no login, so it must not reach the LAN.
	CatalogListen string
	// CatalogOwners are the forge owners whose repositories the catalog
	// serves (VAPULA_CATALOG_OWNERS, else the install configuration's
	// FLEET_CATALOG_OWNERS). None means no catalog, never every owner.
	CatalogOwners []string
	// CatalogTokenFile holds the catalog's read-only forge token
	// (VAPULA_CATALOG_TOKEN_FILE, else ~/.config/agent-fleet/catalog-token).
	CatalogTokenFile string
	// CatalogBridge is the network interface whose own address the catalog
	// may listen on besides loopback (VAPULA_CATALOG_BRIDGE, default
	// docker0, the bridge the workers are on).
	CatalogBridge string
	// FromEnv names the environment variables that were set; the others
	// took their default. The effective-configuration view reads it.
	FromEnv map[string]bool
}

// The author and committer of Vapula's commits unless the install sets one.
const (
	DefaultCommitName  = "Vapula Bot"
	DefaultCommitEmail = "vapula@localhost"
)

// LoadFromOS loads Config from the current process environment.
func LoadFromOS() (Config, error) {
	return Load(os.LookupEnv)
}

// Load resolves Config using the provided lookup function and validates
// address and path fields.
func Load(lookup func(string) (string, bool)) (Config, error) {
	fromEnv := map[string]bool{}
	get := func(key, fallback string) string {
		if v, ok := lookup(key); ok {
			if trimmed := strings.TrimSpace(v); trimmed != "" {
				fromEnv[key] = true
				return trimmed
			}
		}
		return fallback
	}

	defaultStateDir := filepath.Join(userStateHome(), "vapula")
	stateDir := get("VAPULA_STATE_DIR", defaultStateDir)

	cfg := Config{
		ListenAddr: get("VAPULA_LISTEN_ADDR", "127.0.0.1:8800"),
		StateDir:   stateDir,
		DBPath:     get("VAPULA_DB_PATH", filepath.Join(stateDir, "vapula.db")),
		// The FLEET_ names are the install configuration's (install.env,
		// which vapula-broker.service reads).
		BrokerListen:        get("VAPULA_BROKER_LISTEN", get("FLEET_BROKER_LISTEN", "127.0.0.1:8790")),
		BrokerHome:          get("VAPULA_BROKER_HOME", filepath.Join(stateDir, "broker")),
		BrokerLoginHome:     get("VAPULA_BROKER_HOME", installedBrokerHome()),
		BrokerUpstream:      get("VAPULA_BROKER_UPSTREAM", get("FLEET_BROKER_UPSTREAM", "http://127.0.0.1:8787")),
		RunnerListen:        get("VAPULA_RUNNER_LISTEN", "127.0.0.1:8795"),
		UIDir:               get("VAPULA_UI_DIR", filepath.Join("controller", "vapula-ui", "dist")),
		PublicURL:           get("VAPULA_PUBLIC_URL", ""),
		ForgeURL:            get("VAPULA_FORGE_URL", ""),
		ForgeTokenFile:      get("VAPULA_FORGE_TOKEN_FILE", ""),
		OwnerForgeTokenFile: get("VAPULA_OWNER_FORGE_TOKEN_FILE", ownerForgeTokenFile()),
		GitHubToken:         get("GITHUB_TOKEN", ""),
		GitHubTokenFile:     get("VAPULA_GITHUB_TOKEN_FILE", ""),
		ModelBaseURL:        get("VAPULA_MODEL_BASE_URL", ""),
		ModelID:             get("VAPULA_MODEL_ID", "deep"),
		ModelAPIKey:         get("VAPULA_MODEL_API_KEY", ""),
		DefaultModels:       providerModels(get("VAPULA_DEFAULT_MODELS", "")),
		WorkerImage:         get("VAPULA_WORKER_IMAGE", "fleet-worker:latest"),
		ModelTiersFile:      get("VAPULA_MODEL_TIERS", ""),
		CommitName:          get("VAPULA_COMMIT_NAME", DefaultCommitName),
		CommitEmail:         get("VAPULA_COMMIT_EMAIL", DefaultCommitEmail),
		CatalogListen:       catalogListen(get("VAPULA_CATALOG_LISTEN", "")),
		CatalogOwners:       listValues(get("VAPULA_CATALOG_OWNERS", get("FLEET_CATALOG_OWNERS", ""))),
		CatalogTokenFile:    get("VAPULA_CATALOG_TOKEN_FILE", agentFleetConfigFile("catalog-token")),
		CatalogBridge:       get("VAPULA_CATALOG_BRIDGE", "docker0"),
		RequireAuth:         strings.EqualFold(get("VAPULA_REQUIRE_AUTH", ""), "true") || get("VAPULA_REQUIRE_AUTH", "") == "1",
	}

	cfg.FromEnv = fromEnv
	if err := cfg.Validate(); err != nil {
		return Config{}, err
	}
	return cfg, nil
}

// Validate checks that listen addresses are syntactically valid host:port pairs.
func (c Config) Validate() error {
	for name, addr := range map[string]string{
		"VAPULA_LISTEN_ADDR":   c.ListenAddr,
		"VAPULA_BROKER_LISTEN": c.BrokerListen,
		"VAPULA_RUNNER_LISTEN": c.RunnerListen,
	} {
		host, port, err := net.SplitHostPort(addr)
		if err != nil || port == "" {
			return fmt.Errorf("invalid %s %q: must be host:port", name, addr)
		}
		_ = host
	}
	return nil
}

func userStateHome() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return filepath.Join(os.TempDir(), "vapula-state")
	}
	return filepath.Join(home, ".local", "state")
}

// installedBrokerHome is the broker home deploy.sh installs
// (controller/systemd/vapula-broker.service).
func installedBrokerHome() string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return filepath.Join(os.TempDir(), "agent-fleet", "broker")
	}
	return filepath.Join(home, "agent-fleet", "broker")
}

// ownerForgeTokenFile is where the install keeps the owner's forge token.
func ownerForgeTokenFile() string {
	return agentFleetConfigFile("owner-gitea-token")
}

// agentFleetConfigFile is name in the install's ~/.config/agent-fleet, or ""
// without a home directory.
func agentFleetConfigFile(name string) string {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return ""
	}
	return filepath.Join(home, ".config", "agent-fleet", name)
}

// catalogListen reads VAPULA_CATALOG_LISTEN: "off" is the same as unset.
func catalogListen(raw string) string {
	if strings.EqualFold(raw, "off") {
		return ""
	}
	return raw
}

// CheckCatalogListen accepts only a literal IP with a port that is loopback
// or private, never a wildcard or a host name, which could resolve to any
// address. The catalog has no login, so vapulad also binds a private
// address only when it is the docker bridge's own (CatalogBridge), never a
// LAN one. vapulad checks this when starting the catalog, so a bad value
// turns the catalog off and stops no binary; deploy.sh's
// scripts/catalog-env.sh applies the same rule.
func CheckCatalogListen(addr string) (netip.Addr, error) {
	host, port, err := net.SplitHostPort(addr)
	if err != nil || port == "" {
		return netip.Addr{}, fmt.Errorf("invalid VAPULA_CATALOG_LISTEN %q: must be host:port", addr)
	}
	if n, err := strconv.Atoi(port); err != nil || n < 1 || n > 65535 {
		return netip.Addr{}, fmt.Errorf("invalid VAPULA_CATALOG_LISTEN %q: bad port", addr)
	}
	ip, err := netip.ParseAddr(host)
	if err == nil {
		ip = ip.Unmap()
	}
	if err != nil || ip.Zone() != "" || !(ip.IsLoopback() || ip.IsPrivate()) {
		return netip.Addr{}, fmt.Errorf("invalid VAPULA_CATALOG_LISTEN %q: must be a loopback address or the docker bridge's; the catalog has no login", addr)
	}
	return ip, nil
}

// listValues splits a comma- or space-separated list, dropping empty items.
func listValues(raw string) []string {
	return strings.Fields(strings.ReplaceAll(raw, ",", " "))
}

// providerModels reads "provider=model,provider=model"; malformed pairs are skipped.
func providerModels(raw string) map[string]string {
	out := map[string]string{}
	for _, pair := range strings.Split(raw, ",") {
		provider, model, ok := strings.Cut(strings.TrimSpace(pair), "=")
		if provider, model = strings.TrimSpace(provider), strings.TrimSpace(model); ok && provider != "" && model != "" {
			out[provider] = model
		}
	}
	return out
}
