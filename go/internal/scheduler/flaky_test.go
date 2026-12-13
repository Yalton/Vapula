package scheduler

import (
	"context"
	"fmt"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

const flakyGoOutput = "=== RUN   TestJourneyHTTP\n--- FAIL: TestJourneyHTTP (10.02s)\n" +
	"    journey_test.go:88: context deadline exceeded\n    --- FAIL: TestJourneyHTTP/deck (10.00s)\n" +
	"--- FAIL: TestOther (0.10s)\nFAIL\nFAIL\tgit.example/a/internal/web\t151.203s\n" +
	"ok  \tgit.example/a/internal/deck\t3.1s\nFAIL\n"

func TestFlakyRerunOfGoTests(t *testing.T) {
	rerun, tests := flakyRerun("go vet ./... && go test ./...", flakyGoOutput)
	if want := "go test -count=1 -run '^(TestJourneyHTTP|TestOther)$' 'git.example/a/internal/web'"; rerun != want {
		t.Fatalf("rerun = %q; want %q", rerun, want)
	}
	if !reflect.DeepEqual(tests, []string{"TestJourneyHTTP", "TestOther"}) {
		t.Fatalf("tests = %v", tests)
	}
	if rerun, _ := flakyRerun("cd server && go vet ./... && go test -race ./...", flakyGoOutput); !strings.HasPrefix(rerun, "cd server && go test -count=1 -run ") {
		t.Fatalf("rerun = %q; want the cd step kept", rerun)
	}
	var many strings.Builder
	for n := 0; n < 25; n++ {
		fmt.Fprintf(&many, "--- FAIL: Test%d (0.0s)\n", n)
	}
	for name, output := range map[string]string{
		"build":         "FAIL\tgit.example/a/web [build failed]\nFAIL\n",
		"setup":         flakyGoOutput + "FAIL\tgit.example/a/x [setup failed]\n",
		"vet":           "# git.example/a/web\n./x.go:3:2: unreachable code\n",
		"no test named": "FAIL\tgit.example/a/web\t1.0s\n",
		"too many":      many.String() + "FAIL\tgit.example/a/web\t1s\n",
		"a second package fails with no test named": flakyGoOutput + "panic: test timed out after 10m0s\nFAIL\tgit.example/a/internal/store\t600.1s\n",
		"a package's failure follows an ok package": "--- FAIL: TestA (0.1s)\nFAIL\tgit.example/a/x\t1s\nok  \tgit.example/a/y\t1s\nFAIL\tgit.example/a/z\t1s\n",
	} {
		if rerun, _ := flakyRerun("go test ./...", output); rerun != "" {
			t.Errorf("%s: rerun = %q; want none", name, rerun)
		}
	}
	for _, command := range []string{"go test ./... && npm test", "go test ./... || true", "go test ./...; echo",
		"go test $(go list ./...)", "go test ./... | tee log", "make test"} {
		if rerun, _ := flakyRerun(command, flakyGoOutput); rerun != "" {
			t.Errorf("%q: rerun = %q; want none", command, rerun)
		}
	}
}

func TestFlakyRerunOfPytest(t *testing.T) {
	out := "FAILED tests/test_web.py::test_journey[chromium] - TimeoutError\nFAILED tests/test_web.py::test_other - assert 1 == 2\n2 failed, 40 passed\n"
	rerun, tests := flakyRerun("pip check && python -m pytest -q tests -x", out)
	if want := "python -m pytest -q 'tests/test_web.py::test_journey[chromium]' 'tests/test_web.py::test_other'"; rerun != want {
		t.Fatalf("rerun = %q; want %q", rerun, want)
	}
	if len(tests) != 2 {
		t.Fatalf("tests = %v", tests)
	}
	if rerun, _ := flakyRerun("python3 -m pytest -q", out); !strings.HasPrefix(rerun, "python3 -m pytest -q 'tests/") {
		t.Fatalf("rerun = %q; want the detected command's invocation", rerun)
	}
	if rerun, _ := flakyRerun("pytest", out+"ERROR tests/test_x.py - ImportError\n"); rerun != "" {
		t.Fatalf("rerun = %q; errors are never rerun", rerun)
	}
}

// flakyJob runs a bead on a Go repository whose one test fails the first
// time it runs on this host and passes after (marker outside the checkout).
func flakyJob(t *testing.T, alwaysFail bool) (ExecutionOutcome, *fakePublishForge) {
	t.Helper()
	marker := filepath.Join(t.TempDir(), "ran-once")
	cond := fmt.Sprintf(`_, err := os.Stat(%q); first := err != nil; _ = os.WriteFile(%q, nil, 0o644)`, marker, marker)
	if alwaysFail {
		cond = "first := true"
	}
	root, _ := seedRepo(t, `{"verify_command": "go vet ./... && go test ./...", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	d := &ciDriver{files: map[string]map[string]string{"": {
		"go.mod":    "module example.test/flaky\n\ngo 1.21\n",
		"x_test.go": "package flaky\n\nimport (\n\t\"os\"\n\t\"testing\"\n)\n\nfunc TestTiming(t *testing.T) {\n\t" + cond + "\n\tif first {\n\t\tt.Fatal(\"timed out\")\n\t}\n}\n",
		"work.txt":  "x\n",
	}}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add timing","description":"Add it."}`,
	})
	return out, forge.fakePublishForge
}

// A test that fails once and passes rerun alone does not fail the job.
func TestAFlakyTestPassesOnItsRerunAndTheJobMerges(t *testing.T) {
	out, forge := flakyJob(t, false)
	if out.Phase != "merged" {
		t.Fatalf("outcome = %+v; want merged", out)
	}
	if len(forge.prBodies) != 1 || !strings.Contains(forge.prBodies[0], "taken as flaky: `TestTiming`") {
		t.Fatalf("PR bodies = %q; want the flaky test named", forge.prBodies)
	}
}

// A test that fails on its rerun too stays a failure.
func TestATestThatFailsOnItsRerunStillFails(t *testing.T) {
	out, forge := flakyJob(t, true)
	if out.Phase == "merged" || len(forge.mergeReqs) != 0 {
		t.Fatalf("outcome = %+v; want no merge", out)
	}
}
