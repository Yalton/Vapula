package server

import (
	"context"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/ownertext"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// endsBlocked is an executor whose jobs end blocked with the report each
// thread names, recording it on the thread as the real executor does.
type endsBlocked struct {
	st      *store.Store
	reports map[string]string
}

func (e endsBlocked) ExecuteWorkItem(ctx context.Context, item *store.WorkItem) scheduler.ExecutionOutcome {
	detail := e.reports[item.ExternalID]
	_ = e.st.UpdateThreadResult(ctx, item.ExternalID, store.WorkStateBlocked, detail, 0, "")
	return scheduler.ExecutionOutcome{FinalState: store.WorkStateBlocked, Phase: scheduler.PhaseNoChangeNeeded, ErrorDetail: detail}
}

// stopRouteServer is a server with a scoped API client cibot holding the
// standing mailbox cibot-desk, an owner token ownerbot, and a fault
// database whose beads land in fb.
func stopRouteServer(t *testing.T) (*Server, *httptest.Server, *store.Store, *fakeFaultBeads) {
	t.Helper()
	srv, ts, st := newTestServer(t, WithAPIClients(
		hostconfig.VapulaAPIClient{Name: "cibot", TokenSHA256: tokenHash("tok-ci"), Repos: []string{"acme/*"}, Mailboxes: []string{"cibot-desk"}},
		hostconfig.VapulaAPIClient{Name: "ownerbot", TokenSHA256: tokenHash("tok-owner"), Owner: true},
	))
	fb := &fakeFaultBeads{}
	srv.faultBeads = fb
	srv.vapulaCfg.Canary.FaultDatabase = t.TempDir()
	return srv, ts, st, fb
}

// seedJob queues one direct job on thread id, sent by client ("" for the
// owner).
func seedJob(t *testing.T, st *store.Store, id, client string) {
	t.Helper()
	ctx := context.Background()
	if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "direct", Contact: "local", Repo: "acme/app", Title: "Job " + id,
		Instruction: "Job " + id, State: "queued", Client: client}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:" + id, SourceKind: "direct", Repo: "acme/app", ExternalID: id,
		AgentID: "local", PayloadJSON: `{"thread_id":"` + id + `","instruction":"Job ` + id + `"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
}

func inboxThreads(t *testing.T, url string) map[string]bool {
	t.Helper()
	var reply struct {
		Items []struct {
			Thread map[string]any `json:"thread"`
		} `json:"items"`
	}
	getJSON(t, url+"/api/inbox", &reply)
	out := map[string]bool{}
	for _, it := range reply.Items {
		out[it.Thread["id"].(string)] = true
	}
	return out
}

// End to end (vap-wulp): a job blocked on a missing token goes to an agent
// as a bead, and a no-change job an API client sent goes back to it with a
// mail to its standing mailbox; neither is in the owner's Inbox, and each
// job page says where it went. A stop that needs the owner's yes, and a
// missing token with no fault database to file in, stay in the Inbox.
func TestBlockedStopsGoToAnAgentOrTheSenderNotTheInbox(t *testing.T) {
	srv, ts, st, fb := stopRouteServer(t)
	ctx := context.Background()
	reports := map[string]string{
		"d-token":    "No change made: blocked, no token for the package registry (401).",
		"d-api":      "No change made: the leg is blocked on the next one; status report on the beads.",
		"d-asowner":  "No change made: the leg is blocked on the next one; status report on the beads.",
		"d-approval": "No change made: blocked until the owner says yes to the migration.",
	}
	seedJob(t, st, "d-token", "")
	seedJob(t, st, "d-api", "cibot")
	seedJob(t, st, "d-asowner", "ownerbot") // recorded as an owner token's job would not be; it still stays with the owner
	seedJob(t, st, "d-approval", "cibot")
	sched := &scheduler.Scheduler{OwnerID: "vapulad-1", Store: st, Executor: endsBlocked{st, reports}, AgentSlots: map[string]int{"local": 10},
		LeaseTTL: time.Minute, FileAgentFault: srv.FileAgentFault, SenderOf: srv.StopSender, TellSender: srv.TellSender}
	if _, err := sched.Tick(ctx, 10); err != nil {
		t.Fatal(err)
	}
	sched.Wait()

	inbox := inboxThreads(t, ts.URL)
	if inbox["d-token"] || inbox["d-api"] || !inbox["d-asowner"] || !inbox["d-approval"] {
		t.Fatalf("inbox = %v, want d-asowner and d-approval only", inbox)
	}
	if len(fb.created) != 1 || fb.created[0].Title != "In app, “Job d-token” (job d-token) is missing a token or login" ||
		!strings.Contains(fb.created[0].Description, "it is missing a token or login") {
		t.Fatalf("beads = %+v, want one naming the missing token", fb.created)
	}
	mail, err := st.ListInboxMail(ctx, store.StandingMailboxKey("cibot-desk"), 0, time.Now())
	if err != nil || len(mail) != 1 || !strings.Contains(mail[0].Body, "d-api") || mail[0].SenderPrincipal != stopMailSender {
		t.Fatalf("cibot-desk mail = %+v (%v), want one about d-api", mail, err)
	}

	// A rerun starts its attempts again; its stop is mailed when its report
	// is new, and once when it repeats.
	e := notify.JobEnd{ItemID: "direct:d-api", ExternalID: "d-api", Repo: "acme/app", FinalState: store.WorkStateBlocked,
		Phase: scheduler.PhaseNoChangeNeeded}
	for _, detail := range []string{"No change made: blocked again, a new report.", "No change made: blocked again, a new report."} {
		e.ErrorDetail = detail
		if err := srv.TellSender(ctx, "cibot", e); err != nil {
			t.Fatal(err)
		}
	}
	if mail, _ = st.ListInboxMail(ctx, store.StandingMailboxKey("cibot-desk"), 0, time.Now()); len(mail) != 2 {
		t.Fatalf("cibot-desk has %d mails after a rerun's stop, want 2", len(mail))
	}

	var th map[string]any
	getJSON(t, ts.URL+"/api/threads/d-token", &th)
	route, _ := th["stop_route"].(map[string]any)
	if route["route"] != notify.RouteAgent || !strings.HasPrefix(route["line"].(string), "The job lacks a token or login, and a helper agent will try to supply it.") ||
		th["summary_cue"] != ownertext.CueFYI {
		t.Fatalf("d-token page route = %v cue %v", route, th["summary_cue"])
	}
	th = map[string]any{}
	getJSON(t, ts.URL+"/api/threads/d-api", &th)
	route, _ = th["stop_route"].(map[string]any)
	if route["route"] != notify.RouteSender || !strings.HasPrefix(route["line"].(string), "cibot, the program that sent this job") {
		t.Fatalf("d-api page route = %v", route)
	}
	th = map[string]any{}
	getJSON(t, ts.URL+"/api/threads/d-approval", &th)
	if r, ok := th["stop_route"]; !ok || r != nil {
		t.Fatalf("d-approval page = %v (set %v), want stop_route null", r, ok)
	}

	// No fault database: the bead cannot be filed, so the job is the owner's,
	// and its Inbox entry says the hand-off failed. The owner is not paged:
	// the Inbox already shows it.
	var pages []string
	srv.SetOwnerAlert(func(_ context.Context, key, _, _, _ string) { pages = append(pages, key) })
	srv.vapulaCfg.Canary.FaultDatabase = ""
	seedJob(t, st, "d-token2", "")
	reports["d-token2"] = reports["d-token"]
	if _, err := sched.Tick(ctx, 10); err != nil {
		t.Fatal(err)
	}
	sched.Wait()
	if !inboxThreads(t, ts.URL)["d-token2"] {
		t.Fatal("d-token2 is not in the Inbox after its bead could not be filed")
	}
	var reply struct {
		Items []struct {
			Thread  map[string]any `json:"thread"`
			Summary string         `json:"summary"`
			Cue     string         `json:"cue"`
		} `json:"items"`
	}
	getJSON(t, ts.URL+"/api/inbox", &reply)
	found := false
	for _, it := range reply.Items {
		found = found || it.Thread["id"] == "d-token2"
		if it.Thread["id"] == "d-token2" && (!strings.HasPrefix(it.Summary, notify.RouteFailedLine("a token or login")) || it.Cue != ownertext.CueNeedsYou) {
			t.Fatalf("d-token2 entry = %q (%s), want it to say the hand-off failed", it.Summary, it.Cue)
		}
	}
	if !found || len(pages) != 0 {
		t.Fatalf("found %v, pages = %v, want none for a blocked job the Inbox shows", found, pages)
	}
}

// A routed thread that moved on, retried and stopped in another state, is
// back in the Inbox; one still in the state it was routed at is not.
func TestInboxSkipsOnlyThreadsStillInTheirRoutedState(t *testing.T) {
	_, ts, st, _ := stopRouteServer(t)
	ctx := context.Background()
	for _, id := range []string{"d-routed", "d-moved"} {
		if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "direct", Contact: "local", Repo: "acme/app", Title: "Job",
			State: store.WorkStateBlocked, Reason: "No change made: blocked, no token."}); err != nil {
			t.Fatal(err)
		}
		if err := st.SetThreadStopRoute(ctx, id, store.ThreadStopRoute{Route: notify.RouteAgent, Lacking: "a token or login",
			State: store.WorkStateBlocked}, time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	if err := st.UpdateThreadResult(ctx, "d-moved", "stalled", "stopped making progress", 0, ""); err != nil {
		t.Fatal(err)
	}
	inbox := inboxThreads(t, ts.URL)
	if inbox["d-routed"] || !inbox["d-moved"] {
		t.Fatalf("inbox = %v, want d-moved only", inbox)
	}
}

// StopSender names only a client that is scoped now: an owner token or a
// client no longer configured is not a sender to hand a stop back to.
func TestStopSenderIsOnlyAScopedClient(t *testing.T) {
	srv, _, _, _ := stopRouteServer(t)
	if srv.StopSender("cibot") != "cibot" || srv.StopSender("ownerbot") != "" || srv.StopSender("gone") != "" {
		t.Fatalf("StopSender = %q, %q, %q", srv.StopSender("cibot"), srv.StopSender("ownerbot"), srv.StopSender("gone"))
	}
}

// Review points on PR 909: a stop mail goes only to a mailbox the sender
// holds; a client that cannot sign in, or was removed, is no sender, and a
// stop already sent back to it returns to the owner; a rerun that stops
// with the same report is mailed again.
func TestStopRoutesFollowWhoCanStillRead(t *testing.T) {
	srv, ts, st := newTestServer(t, WithAPIClients(
		hostconfig.VapulaAPIClient{Name: "first", TokenSHA256: tokenHash("tok-1"), Repos: []string{"acme/*"}, Mailboxes: []string{"shared-desk"}},
		hostconfig.VapulaAPIClient{Name: "second", TokenSHA256: tokenHash("tok-2"), Repos: []string{"acme/*"}, Mailboxes: []string{"shared-desk"}},
		hostconfig.VapulaAPIClient{Name: "revoked", Repos: []string{"acme/*"}},
	))
	ctx := context.Background()
	e := notify.JobEnd{ItemID: "direct:d-x", ExternalID: "d-x", Repo: "acme/app", FinalState: store.WorkStateBlocked,
		Phase: scheduler.PhaseNoChangeNeeded, ErrorDetail: "No change made: blocked on the next leg.", EndedAt: 100}
	if err := srv.TellSender(ctx, "second", e); err != nil {
		t.Fatal(err)
	}
	if mail, _ := st.ListInboxMail(ctx, store.StandingMailboxKey("shared-desk"), 0, time.Now()); len(mail) != 0 {
		t.Fatalf("second's report reached first's mailbox: %+v", mail)
	}
	for _, at := range []int64{100, 100, 200} {
		e.EndedAt = at
		if err := srv.TellSender(ctx, "first", e); err != nil {
			t.Fatal(err)
		}
	}
	if mail, _ := st.ListInboxMail(ctx, store.StandingMailboxKey("shared-desk"), 0, time.Now()); len(mail) != 2 {
		t.Fatalf("first has %d mails, want one per end (two)", len(mail))
	}
	if got := srv.StopSender("revoked"); got != "" {
		t.Fatalf("StopSender(revoked) = %q, want none: it has no token", got)
	}

	if err := st.CreateThread(ctx, store.Thread{ID: "d-sent", Kind: "direct", Contact: "local", Repo: "acme/app", Title: "Job",
		State: store.WorkStateBlocked, Reason: "No change made: blocked on the next leg.", Client: "first"}); err != nil {
		t.Fatal(err)
	}
	if err := st.SetThreadStopRoute(ctx, "d-sent", store.ThreadStopRoute{Route: notify.RouteSender, Target: "first",
		State: store.WorkStateBlocked}, time.Now()); err != nil {
		t.Fatal(err)
	}
	if inboxThreads(t, ts.URL)["d-sent"] {
		t.Fatal("d-sent is in the Inbox while first can read it")
	}
	srv.vapulaCfg.APIClients = srv.vapulaCfg.APIClients[1:] // first removed
	if !inboxThreads(t, ts.URL)["d-sent"] {
		t.Fatal("d-sent is not back in the Inbox after its sender was removed")
	}
	var th map[string]any
	getJSON(t, ts.URL+"/api/threads/d-sent", &th)
	if th["stop_route"] != nil {
		t.Fatalf("d-sent page still names its removed sender: %v", th["stop_route"])
	}
}

// "vapula" signs Vapula's own stop mail, so no client may hold a mailbox of
// that name and send mail that looks like Vapula's.
func TestNoClientHoldsVapulasMailboxName(t *testing.T) {
	srv, _, _ := newTestServer(t, WithAPIClients(
		hostconfig.VapulaAPIClient{Name: "sly", TokenSHA256: tokenHash("tok-s"), Repos: []string{"acme/*"}, Mailboxes: []string{stopMailSender, "sly-desk"}},
	))
	boxes := srv.standingMailboxes()
	if _, ok := boxes[stopMailSender]; ok || boxes["sly-desk"] != "sly" {
		t.Fatalf("standing mailboxes = %v, want sly-desk only", boxes)
	}
}
