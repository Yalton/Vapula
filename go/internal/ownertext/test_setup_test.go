package ownertext

import (
	"strings"
	"testing"
)

// A job whose tests cannot run on the workers reads plainly for the owner:
// what stopped, that nothing is broken, and the one thing to do, with no
// file, branch or socket in it (vap-i355).
func TestATestSetupStopReadsPlainly(t *testing.T) {
	f := Facts{Repo: "agents/tally", Title: "Add a line to the README", State: "needs_owner", Phase: "verify_failed_pr_open",
		Detail: "The verify command needs a Docker daemon (the worker has no Docker socket), which the worker lacks; it fails that way on `main` too, so Vapula stopped repairing. Fix the repository's verify command (verify_command in .fleet.json on `main`) so it runs without it, or give the workers it. PR #20 is open and will not be merged."}
	got := Fallback(f)
	for _, want := range []string{"could not run the project's tests", "they need Docker", "nothing in the project is broken", "change the project's test command"} {
		if !strings.Contains(got, want) {
			t.Fatalf("summary = %q, want %q", got, want)
		}
	}
	for _, bad := range []string{".fleet.json", "socket", "`main`", "verify_command"} {
		if strings.Contains(got, bad) {
			t.Fatalf("summary = %q names %q", got, bad)
		}
	}
}
