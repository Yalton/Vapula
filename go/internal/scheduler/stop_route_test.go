package scheduler

import (
	"context"
	"errors"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/store"
)

// stopRouteFixture is a scheduler with one direct job's thread, sent by
// client ("" for the owner), and recorders for the beads it files and the
// senders it tells.
type stopRouteFixture struct {
	sched  *Scheduler
	st     *store.Store
	item   *store.WorkItem
	faults []AgentFault
	told   []string
}

func newStopRouteFixture(t *testing.T, client string, scoped map[string]bool, fileErr error) *stopRouteFixture {
	t.Helper()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	ctx := context.Background()
	if err := st.CreateThread(ctx, store.Thread{ID: "d-job", Kind: "direct", Contact: "local", Repo: "acme/app",
		Title: "Ship it", Instruction: "Ship it", State: store.WorkStateBlocked, Client: client}); err != nil {
		t.Fatal(err)
	}
	fx := &stopRouteFixture{st: st, item: &store.WorkItem{ID: "direct:d-job", SourceKind: "direct", Repo: "acme/app", ExternalID: "d-job",
		PayloadJSON: `{"thread_id":"d-job","instruction":"Ship it"}`}}
	fx.sched = &Scheduler{Store: st,
		FileAgentFault: func(_ context.Context, f AgentFault) error {
			if fileErr != nil {
				return fileErr
			}
			fx.faults = append(fx.faults, f)
			return nil
		},
		SenderOf: func(c string) string {
			if scoped[c] {
				return c
			}
			return ""
		},
		TellSender: func(_ context.Context, sender string, _ notify.JobEnd) error {
			fx.told = append(fx.told, sender)
			return nil
		}}
	return fx
}

func (fx *stopRouteFixture) end(t *testing.T, state, phase, detail string) *store.ThreadStopRoute {
	t.Helper()
	fx.sched.signalEnd(context.Background(), fx.item, ExecutionOutcome{FinalState: state, Phase: phase, ErrorDetail: detail})
	r, err := fx.st.ThreadStopRouteOf(context.Background(), "d-job")
	if err != nil {
		t.Fatal(err)
	}
	return r
}

const (
	missingToken = "No change made: blocked, no token for the package registry (401)."
	missingHost  = "No change made: blocked, the build host is unreachable over ssh."
	needsYes     = "No change made: blocked until the owner says yes to the migration."
	statusReport = "No change made: the leg is blocked on the next one; status report on the beads."
)

// A job an API client sent that ended blocked goes back to that client: no
// bead, the sender is told, and the thread records it (vap-wulp).
func TestBlockedJobFromAnAPIClientGoesBackToIt(t *testing.T) {
	fx := newStopRouteFixture(t, "cibot", map[string]bool{"cibot": true}, nil)
	r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, statusReport)
	if r == nil || r.Route != notify.RouteSender || r.Target != "cibot" || r.State != store.WorkStateBlocked {
		t.Fatalf("route = %+v, want sent back to cibot", r)
	}
	if len(fx.faults) != 0 || len(fx.told) != 1 || fx.told[0] != "cibot" {
		t.Fatalf("faults %v, told %v; want no bead and cibot told", fx.faults, fx.told)
	}
}

// A client that acts as the owner (or one no longer configured) is not a
// sender to hand back to: its stop goes on as the owner's own would.
func TestBlockedJobFromAClientActingAsOwnerIsNotSentBack(t *testing.T) {
	fx := newStopRouteFixture(t, "ownerbot", map[string]bool{}, nil)
	if r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, statusReport); r != nil {
		t.Fatalf("route = %+v, want the owner's", r)
	}
	if r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, missingToken); r == nil || r.Route != notify.RouteAgent {
		t.Fatalf("route = %+v, want an agent for the missing token", r)
	}
	if len(fx.told) != 0 {
		t.Fatalf("told %v, want no sender told", fx.told)
	}
}

// A job blocked for a missing token, or a host it cannot reach, goes to an
// agent as a bead naming what is missing.
func TestBlockedJobMissingAccessGoesToAnAgent(t *testing.T) {
	for _, c := range []struct{ detail, lacking string }{
		{missingToken, "a token or login"},
		{missingHost, "access to a host or repository"},
	} {
		fx := newStopRouteFixture(t, "", nil, nil)
		r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, c.detail)
		if r == nil || r.Route != notify.RouteAgent || r.Lacking != c.lacking {
			t.Fatalf("%s: route = %+v, want an agent, lacking %q", c.detail, r, c.lacking)
		}
		if len(fx.faults) != 1 || fx.faults[0].Title != "In app, “Ship it” (job d-job) is missing "+c.lacking ||
			fx.faults[0].Lacking != c.lacking || fx.faults[0].Phase != PhaseNoChangeNeeded || fx.faults[0].Detail != c.detail {
			t.Fatalf("%s: faults = %+v", c.detail, fx.faults)
		}
	}
}

// A stop that needs the owner's yes stays with the owner, even from an API
// client: no bead, no sender told, nothing recorded.
func TestBlockedJobNeedingApprovalStaysWithTheOwner(t *testing.T) {
	fx := newStopRouteFixture(t, "cibot", map[string]bool{"cibot": true}, nil)
	if r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, needsYes); r != nil {
		t.Fatalf("route = %+v, want the owner's", r)
	}
	if len(fx.faults) != 0 || len(fx.told) != 0 {
		t.Fatalf("faults %v, told %v; want neither", fx.faults, fx.told)
	}
}

// A bead that could not be filed leaves the job with the owner, and so does
// a scheduler with no way to file one.
func TestBlockedJobStaysWithTheOwnerWhenNoBeadIsFiled(t *testing.T) {
	fx := newStopRouteFixture(t, "", nil, errors.New("no fault database is set"))
	if r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, missingToken); r == nil || r.Route != notify.RouteFailed ||
		r.Lacking != "a token or login" || store.RoutedNow(r, store.Thread{State: store.WorkStateBlocked}) {
		t.Fatalf("route = %+v, want a failed hand-off the owner's Inbox shows", r)
	}
	fx = newStopRouteFixture(t, "", nil, nil)
	fx.sched.FileAgentFault = nil
	if r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, missingToken); r != nil {
		t.Fatalf("route = %+v, want the owner's with no filer", r)
	}
}

// A routed job that runs again and then stops for the owner is the owner's:
// its newest end clears the record.
func TestALaterOwnerStopClearsTheRoute(t *testing.T) {
	fx := newStopRouteFixture(t, "", nil, nil)
	if r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, missingToken); r == nil {
		t.Fatal("want the first stop sent to an agent")
	}
	if r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, needsYes); r != nil {
		t.Fatalf("route = %+v after an approval stop, want cleared", r)
	}
	if r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, missingHost); r == nil {
		t.Fatal("want the third stop sent to an agent")
	}
	// An operator's stop files no fault bead, so it is the owner's. (A
	// needs-owner end filed as a fault bead is an agent's: RouteFault.)
	if r := fx.end(t, store.WorkStateNeedsOwner, "stopped", "stopped by the operator"); r != nil {
		t.Fatalf("route = %+v after a needs-owner end, want cleared", r)
	}
	// RoutedNow holds only while the thread is still in the routed state.
	th := store.Thread{ID: "d-job", State: "queued"}
	if store.RoutedNow(&store.ThreadStopRoute{Route: notify.RouteAgent, State: store.WorkStateBlocked}, th) {
		t.Fatal("a requeued thread is not routed")
	}
}

// A sender whose stop mail could not go (a full mailbox) never hears of the
// job, so the job stays with the owner; and an attempt the owner wrote to
// while it ran runs again with the message, so its end is not handed on.
func TestBlockedJobStaysWithTheOwnerWhenTheSenderIsNotToldOrItRunsAgain(t *testing.T) {
	fx := newStopRouteFixture(t, "cibot", map[string]bool{"cibot": true}, nil)
	fx.sched.TellSender = func(context.Context, string, notify.JobEnd) error { return errors.New("mailbox full") }
	if r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, statusReport); r != nil {
		t.Fatalf("route = %+v, want the owner's when the sender's mail failed", r)
	}

	fx = newStopRouteFixture(t, "", nil, nil)
	fx.item.PayloadJSON = `{"thread_id":"d-job","instruction":"Ship it","follow_up_pending":true}`
	if err := fx.st.EnqueueWorkItem(context.Background(), *fx.item, time.Now()); err != nil {
		t.Fatal(err)
	}
	if r := fx.end(t, store.WorkStateBlocked, PhaseNoChangeNeeded, missingToken); r != nil || len(fx.faults) != 0 {
		t.Fatalf("route = %+v, faults %d: want nothing handed on for an attempt that runs again", r, len(fx.faults))
	}
}
