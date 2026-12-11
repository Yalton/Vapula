package scheduler

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/verify"
)

// RepoPolicy is what a repository's .fleet.json (and, for the verify
// command, its top-level files) tells the pipeline to do. The pipeline and
// the effective-configuration view both read it from here, so the view
// cannot say something the pipeline does not do.
type RepoPolicy struct {
	// VerifyCommand is run in the worker; nil when the repo has none.
	VerifyCommand []string
	// VerifySource says where VerifyCommand came from: ".fleet.json",
	// "detected: tests/", "detected: go.mod" or "" when there is none.
	VerifySource string
	GitAuthority adapters.GitAuthority
	// AutoMerge is true when Vapula merges a green PR itself.
	AutoMerge bool
	// SmokeCheck is the read-only probe run after a PR opens, if any;
	// SmokeCheckError says why a smoke_check block was refused.
	SmokeCheck      *verify.SmokeCheckSpec
	SmokeCheckError string
	// Invalid is set when .fleet.json is present but is not valid JSON; the
	// pipeline then ignores it.
	Invalid bool
}

// ReadRepoPolicy derives the policy from a .fleet.json body (nil when the
// repo has none) and has, which reports whether a top-level name exists.
func ReadRepoPolicy(fleetJSON []byte, has func(name string) bool) RepoPolicy {
	var p RepoPolicy
	var fj struct {
		VerifyCommand string                `json:"verify_command"`
		GitAuthority  adapters.GitAuthority `json:"git_authority"`
	}
	if fleetJSON != nil {
		if err := json.Unmarshal(fleetJSON, &fj); err != nil {
			p.Invalid = true
			fj.VerifyCommand, fj.GitAuthority = "", adapters.GitAuthority{}
		} else if sc, err := verify.ParseSmokeCheck(fleetJSON); err != nil {
			p.SmokeCheckError = err.Error()
		} else {
			p.SmokeCheck = sc
		}
	}
	switch {
	case strings.TrimSpace(fj.VerifyCommand) != "":
		p.VerifyCommand, p.VerifySource = []string{"sh", "-c", fj.VerifyCommand}, ".fleet.json"
	case has("tests"):
		p.VerifyCommand, p.VerifySource = []string{"python3", "-m", "pytest", "-q"}, "detected: tests/"
	case has("go.mod"):
		p.VerifyCommand, p.VerifySource = []string{"go", "test", "./..."}, "detected: go.mod"
	}
	p.GitAuthority = fj.GitAuthority
	p.AutoMerge = canAutoMerge(fj.GitAuthority)
	return p
}

// readRepoPolicyFromDir reads the policy of a checkout.
func readRepoPolicyFromDir(repoDir string) RepoPolicy {
	raw, err := os.ReadFile(filepath.Join(repoDir, ".fleet.json"))
	if err != nil {
		raw = nil
	}
	return ReadRepoPolicy(raw, func(name string) bool {
		_, err := os.Stat(filepath.Join(repoDir, name))
		return err == nil
	})
}
