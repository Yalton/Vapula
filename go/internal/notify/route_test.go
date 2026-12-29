package notify

import (
	"testing"

	"vapula.dev/vapula/internal/store"
)

// A blocked job goes to whoever can act on it before the owner (vap-wulp):
// an approval stays with the owner, a job an API client sent goes back to
// it, missing access goes to an agent, and anything else is the owner's.
func TestStopRouteOfBlockedEnds(t *testing.T) {
	blocked := func(phase, detail, sender string) JobEnd {
		return JobEnd{Repo: "acme/app", Title: "Ship it", FinalState: store.WorkStateBlocked, Phase: phase, ErrorDetail: detail, Sender: sender}
	}
	cases := []struct {
		name    string
		e       JobEnd
		to      string
		lacking string
	}{
		{"status report from an API client", blocked("no_change_needed", "No change made: blocked on the next leg; status report attached.", "cibot"), RouteSender, ""},
		{"no change from an API client", blocked("no_change_needed", "No change made: nothing to do.", "cibot"), RouteSender, ""},
		{"missing token", blocked("no_change_needed", "No change made: blocked, no token for the registry (401).", ""), RouteAgent, "a token or login"},
		{"missing host", blocked("no_change_needed", "No change made: blocked, the build host is unreachable.", ""), RouteAgent, "access to a host or repository"},
		{"missing token and host", blocked("no_change_needed", "No change made: blocked, no token and the host is unreachable.", ""), RouteAgent, "a token or login and access to a host or repository"},
		{"preflight refusal naming nothing", blocked("preflight_access", "Vapula did not start this job: the access check failed.", ""), RouteAgent, ""},
		{"approval", blocked("no_change_needed", "No change made: blocked until the owner says yes to the migration.", ""), RouteOwner, "an approval"},
		{"approval and a token", blocked("no_change_needed", "No change made: blocked, needs approval and a token.", ""), RouteOwner, "an approval"},
		{"approval asked in a plain no-change answer stays with the owner", blocked("no_change_needed", "No change made: I need the owner's approval before deploying", "cibot"), RouteOwner, ""},
		{"owner's yes to rotate a token stays with the owner", blocked("no_change_needed", "No change made: blocked — this needs the owner's yes to rotate the deploy token", ""), RouteOwner, "an approval"},
		{"owner to decide, from an API client", blocked("no_change_needed", "No change made: blocked, waiting for the owner to decide which region.", "cibot"), RouteOwner, "an approval"},
		{"a token and localhost only mentioned", blocked("no_change_needed", "No change made: blocked, cannot verify the token refresh flow without a running localhost:5432 DB", ""), RouteOwner, ""},
		{"approval from an API client stays with the owner", blocked("no_change_needed", "No change made: blocked until the owner says yes.", "cibot"), RouteOwner, "an approval"},
		{"plain no change", blocked("no_change_needed", "No change made: the tests already pass.", ""), RouteOwner, ""},
		{"blocked naming nothing", blocked("no_change_needed", "No change made: blocked by something odd.", ""), RouteOwner, ""},
		{"needs owner is not routed here", JobEnd{Repo: "acme/app", FinalState: store.WorkStateNeedsOwner, Phase: "verify_failed", ErrorDetail: "no token", Sender: "cibot"}, RouteOwner, ""},
	}
	for _, c := range cases {
		if got := StopRouteOf(c.e); got.To != c.to || got.Lacking != c.lacking {
			t.Errorf("%s: StopRouteOf = %+v, want to %q lacking %q", c.name, got, c.to, c.lacking)
		}
	}
}

// An agent's bead for a blocked job names what it is missing; the job page
// says where the stop went in plain words.
func TestBlockedFaultTitleAndRouteLine(t *testing.T) {
	e := JobEnd{Repo: "acme/app", Title: "Ship it", FinalState: store.WorkStateBlocked, Phase: "no_change_needed",
		ErrorDetail: "No change made: blocked, no token for the registry."}
	if got := FaultTitle(e); got != "In app, “Ship it” is missing a token or login" {
		t.Fatalf("FaultTitle = %q", got)
	}
	if got := FaultPhone("acme/app", "no_change_needed"); got != "In app, a job is missing access it needs." {
		t.Fatalf("FaultPhone = %q", got)
	}
	if got := RouteLine(RouteAgent, "", "a token or login"); got != "The job lacks a token or login, and a helper agent will try to supply it. You hear about it only if no helper can." {
		t.Fatalf("agent line = %q", got)
	}
	if got := RouteLine(RouteSender, "cibot", ""); got != "cibot, the program that sent this job, has the outcome and handles it." {
		t.Fatalf("sender line = %q", got)
	}
	if RouteLine(RouteOwner, "", "") != "" {
		t.Fatal("an owner's stop has no route line")
	}
}
