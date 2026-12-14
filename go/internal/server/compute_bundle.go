package server

import (
	"os"
	"path/filepath"
	"strings"
)

// The runner bundle is the runner code controller/deploy.sh last shipped to
// this host, with its hashes (runner/vapula_runner/bundle.py, vap-mqap). The
// pool compares each host's reported hashes with them, so a host that runs an
// older runner or older run images shows as stale.
const (
	runnerBundleCodeFile   = "runner.sha256"
	runnerBundleImagesFile = "images.sha256"
)

// Runner and image states in the pool listing.
const (
	runnerCurrent = "current"
	runnerStale   = "stale"
	runnerUnknown = "unknown"
)

// runnerBundleDir is compute.runner_bundle_dir, else ~/agent-fleet/runner-bundle.
func runnerBundleDir(cfg VapulaComputeConfig) string {
	if d := strings.TrimSpace(cfg.RunnerBundleDir); d != "" {
		return d
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return filepath.Join(home, "agent-fleet", "runner-bundle")
}

// wantedRunner reads the deployed bundle's code and images hashes; "" for a
// hash that is not there. Read on each listing, so a deploy needs no restart.
func wantedRunner(dir string) (code, images string) {
	if dir == "" {
		return "", ""
	}
	read := func(name string) string {
		b, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil {
			return ""
		}
		return strings.TrimSpace(string(b))
	}
	return read(runnerBundleCodeFile), read(runnerBundleImagesFile)
}

// staleness compares what a host has with what was deployed.
func staleness(have, want string) string {
	switch {
	case have == "" || want == "":
		return runnerUnknown
	case have == want:
		return runnerCurrent
	default:
		return runnerStale
	}
}
