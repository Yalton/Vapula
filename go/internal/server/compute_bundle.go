package server

import (
	"net/http"
	"os"
	"path/filepath"
	"strings"

	"vapula.dev/vapula/internal/hostconfig"
)

// The runner bundle is the runner code controller/deploy.sh last shipped to
// this host, with its hashes (runner/vapula_runner/bundle.py, vap-mqap). The
// pool compares each host's reported hashes with them, so a host that runs an
// older runner or older run images shows as stale.
const (
	runnerBundleCodeFile   = "runner.sha256"
	runnerBundleImagesFile = "images.sha256"
	runnerBundleFile       = "runner.tar.gz"
)

// Runner and image states in the pool listing.
const (
	runnerCurrent = "current"
	runnerStale   = "stale"
	runnerUnknown = "unknown"
)

// runnerBundleDir is compute.runner_bundle_dir, else ~/agent-fleet/runner-bundle.
func runnerBundleDir(cfg hostconfig.VapulaComputeConfig) string {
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

// serveRunnerBundle sends the deployed runner.tar.gz to a runner that updates
// itself. A runner names the code_hash it was told to fetch; when a deploy has
// replaced it since, the answer is 409, and the runner tries again later. The
// runner checks the unpacked code against the hash in any case.
func serveRunnerBundle(w http.ResponseWriter, r *http.Request, dir string) {
	if dir == "" {
		writeError(w, r, http.StatusNotFound, "no runner bundle is deployed", "", nil)
		return
	}
	if asked := r.URL.Query().Get("code_hash"); asked != "" {
		if code, _ := wantedRunner(dir); code != asked {
			writeError(w, r, http.StatusConflict, "the deployed runner bundle is another one now", "", nil)
			return
		}
	}
	f, err := os.Open(filepath.Join(dir, runnerBundleFile))
	if err != nil {
		writeError(w, r, http.StatusNotFound, "no runner bundle is deployed", "", nil)
		return
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		writeError(w, r, http.StatusNotFound, "no runner bundle is deployed", "", nil)
		return
	}
	w.Header().Set("Content-Type", "application/gzip")
	http.ServeContent(w, r, runnerBundleFile, info.ModTime(), f)
}
