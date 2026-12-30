package scheduler

import (
	"context"
	"errors"
	"testing"

	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/store"
)

const envStop = "The verify command needs a Docker daemon (the worker has no Docker socket), which the worker lacks; it fails that way on `main` too, so Vapula stopped repairing."

// A job stop handed to an agent as a fault bead is out of the owner's Inbox
// too: its thread records the fault route at the state it ended in
// (vap-i355).
func TestAFaultForAnAgentLeavesTheOwnersInbox(t *testing.T) {
	fx := newStopRouteFixture(t, "", nil, nil)
	ctx := context.Background()
	if err := fx.st.UpdateThreadResult(ctx, "d-job", store.WorkStateNeedsOwner, envStop, 20, "https://forge.invalid/acme/app/pulls/20"); err != nil {
		t.Fatal(err)
	}
	r := fx.end(t, store.WorkStateNeedsOwner, "verify_failed_pr_open", envStop)
	if len(fx.faults) != 1 || r == nil || r.Route != notify.RouteFault || r.State != store.WorkStateNeedsOwner {
		t.Fatalf("faults %d, route %+v; want a bead and the fault route", len(fx.faults), r)
	}
	th, _ := fx.st.GetThread(ctx, "d-job")
	if !store.RoutedNow(r, *th) {
		t.Fatalf("route %+v does not keep thread %s out of the Inbox", r, th.State)
	}
}

// A fault bead that could not be filed leaves the job with the owner.
func TestAFaultThatCouldNotBeFiledStaysWithTheOwner(t *testing.T) {
	fx := newStopRouteFixture(t, "", nil, errors.New("no fault database"))
	_ = fx.st.UpdateThreadResult(context.Background(), "d-job", store.WorkStateNeedsOwner, envStop, 0, "")
	if r := fx.end(t, store.WorkStateNeedsOwner, "verify_failed_pr_open", envStop); r != nil {
		t.Fatalf("route = %+v, want the owner's", r)
	}
}

// A drill job's end reaches no bead, no sender mail and no Inbox: the
// session that submitted it reads it through the job API.
func TestADrillEndsQuietly(t *testing.T) {
	fx := newStopRouteFixture(t, "cibot", map[string]bool{"cibot": true}, nil)
	fx.item.PayloadJSON = `{"thread_id":"d-job","instruction":"Ship it","drill":true}`
	_ = fx.st.UpdateThreadResult(context.Background(), "d-job", store.WorkStateNeedsOwner, envStop, 0, "")
	r := fx.end(t, store.WorkStateNeedsOwner, "verify_failed_pr_open", envStop)
	if len(fx.faults) != 0 || len(fx.told) != 0 || r == nil || r.Route != notify.RouteDrill {
		t.Fatalf("faults %d told %v route %+v; want nothing sent and the drill route", len(fx.faults), fx.told, r)
	}
}
