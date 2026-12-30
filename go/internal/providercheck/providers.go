// Package providercheck runs one author turn on each real provider program a
// change could have broken, with the new build, before that build goes live.
package providercheck

import (
	"slices"
	"strings"
)

// Local is the provider that needs no subscription allowance.
const Local = "local"

// Paid are the providers whose runs use a subscription's allowance.
var Paid = []string{"claude", "codex", "antigravity"}

// harnessDir holds the code that runs the provider programs.
const harnessDir = "go/internal/harnesses/"

// Providers names the providers to check for a change: the paid ones whose
// code or program changed, all of them when the image, the routing or the
// shared part changed, and the local model whenever any check runs. changed
// are repository paths. An empty result means the change cannot touch how
// Vapula drives a provider.
func Providers(changed []string, imageChanged bool) []string {
	want := map[string]bool{}
	all := imageChanged
	for _, path := range changed {
		name, inHarness := strings.CutPrefix(path, harnessDir)
		switch {
		case strings.HasSuffix(path, "_test.go") || strings.Contains(path, "/testdata/"):
		case inHarness && name == "docker_backend.go":
			want["claude"], want["antigravity"] = true, true
		case inHarness && strings.HasPrefix(name, "acp_"):
			want["codex"] = true
		case inHarness && strings.HasPrefix(name, "agy_"):
			want["antigravity"] = true
		case inHarness, // the shared part and the routing
			strings.HasPrefix(path, "go/internal/broker/"),
			strings.HasPrefix(path, "go/cmd/vapula-broker/"),
			strings.HasPrefix(path, "go/internal/providercheck/"),
			strings.HasPrefix(path, "go/cmd/vapula-providercheck/"),
			path == "go/go.mod",
			path == "go/internal/config/model_tiers.yaml": // the default review models
			all = true
		}
	}
	var out []string
	for _, p := range Paid {
		if all || want[p] {
			out = append(out, p)
		}
	}
	if len(out) > 0 {
		out = append(out, Local)
	}
	return out
}

// Targets is one "provider/model" per provider, with the first model named for
// it: an agent's before a review default. One run per provider is what the
// owner's daily cap was priced on. No job runs on a provider nothing names a
// model for.
func Targets(providers []string, models map[string][]string) []string {
	var out []string
	for _, p := range providers {
		if len(models[p]) > 0 {
			out = append(out, p+"/"+models[p][0])
		}
	}
	return out
}

// HasPaid reports whether checking providers uses any allowance.
func HasPaid(providers []string) bool {
	return slices.ContainsFunc(providers, func(p string) bool { return p != Local })
}
