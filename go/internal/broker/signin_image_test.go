package broker

import (
	"os"
	"regexp"
	"testing"
)

// The page's Gemini sign-in runs the same agy as the jobs: a sign-in made by
// one build was one another build could not use (vap-mcxm). The worker image
// must name one agy build and install it once.
func TestTheWorkerImageCarriesOneAgy(t *testing.T) {
	b, err := os.ReadFile("../../../controller/worker-image/Dockerfile")
	if err != nil {
		t.Fatal(err)
	}
	builds := map[string]bool{}
	for _, m := range regexp.MustCompile(`antigravity-cli/([0-9][^/]*)/`).FindAllStringSubmatch(string(b), -1) {
		builds[m[1]] = true
	}
	if len(builds) != 1 {
		t.Fatalf("the worker image names %d agy builds, want 1: %v", len(builds), builds)
	}
	if n := len(regexp.MustCompile(`(?m)install -m 0755 .* /usr/local/bin/agy[\w-]*;`).FindAllIndex(b, -1)); n != 1 {
		t.Fatalf("the worker image installs agy %d times, want 1", n)
	}
}
