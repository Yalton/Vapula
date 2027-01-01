package adapters

import (
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
)

// BeadsServerHost is the shared beads server Vapula was set up with:
// BEADS_SERVER_HOST from the environment, else from the install configuration
// deploy.sh writes. "" when there is none.
func BeadsServerHost() string {
	if host := os.Getenv("BEADS_SERVER_HOST"); host != "" {
		return host
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	raw, _ := os.ReadFile(filepath.Join(home, ".config", "agent-fleet", "install.env"))
	for _, line := range strings.Split(string(raw), "\n") {
		if value, ok := strings.CutPrefix(strings.TrimSpace(line), "BEADS_SERVER_HOST="); ok {
			return strings.Trim(value, `"'`)
		}
	}
	return ""
}

// BDCommand builds every bd call Vapula makes, run in dir; bin "" is
// ResolveBDBinary. bd 1.4 sends no password to a server address that only a
// folder's metadata.json names, so a server folder gets the configured host in
// BEADS_DOLT_SERVER_HOST, which bd then uses and confirms whatever the folder
// says. Other folders must not get it: bd would take a local database for a
// server one.
func BDCommand(ctx context.Context, bin, dir string, args ...string) *exec.Cmd {
	if bin == "" {
		bin = ResolveBDBinary()
	}
	cmd := exec.CommandContext(ctx, bin, args...)
	cmd.Dir = dir
	host := BeadsServerHost()
	if host == "" {
		return cmd
	}
	for _, kv := range os.Environ() {
		if !strings.HasPrefix(kv, "BEADS_DOLT_SERVER_HOST=") {
			cmd.Env = append(cmd.Env, kv)
		}
	}
	if serverFolder(dir) {
		cmd.Env = append(cmd.Env, "BEADS_DOLT_SERVER_HOST="+host)
	}
	return cmd
}

func serverFolder(dir string) bool {
	if dir == "" {
		return false
	}
	raw, err := os.ReadFile(filepath.Join(dir, ".beads", "metadata.json"))
	if err != nil {
		return false
	}
	var meta struct {
		Mode string `json:"dolt_mode"`
	}
	return json.Unmarshal(raw, &meta) == nil && meta.Mode == "server"
}
