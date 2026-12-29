package ownertext

import "testing"

// What a blocked job lacked comes back one kind at a time, and the outcome
// sentence for a stop someone else acts on asks nothing of the owner
// (vap-wulp).
func TestLackingAndOutcome(t *testing.T) {
	f := Facts{Repo: "acme/app", Title: "Ship it", State: "blocked", Phase: "no_change_needed",
		Detail: "No change made: blocked, no token and the build host is unreachable."}
	if got := Lacking(f); len(got) != 2 || got[0] != LackLogin || got[1] != LackHost {
		t.Fatalf("Lacking = %q", got)
	}
	if got := JoinLacking(Lacking(f)); got != "a token or login and access to a host or repository" {
		t.Fatalf("JoinLacking = %q", got)
	}
	if got := Outcome(f); got != "The job “Ship it” in app changed nothing, because it is missing a token or login and access to a host or repository." {
		t.Fatalf("Outcome = %q", got)
	}
	if err := Check(Outcome(f)); err != nil {
		t.Fatal(err)
	}
	if Lacking(Facts{State: "needs_owner", Phase: "verify_failed", Detail: "no token"}) != nil {
		t.Fatal("a failed check lacks nothing here")
	}
}
