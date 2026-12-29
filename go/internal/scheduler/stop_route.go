package scheduler

import (
	"context"
	"fmt"
	"time"

	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/store"
)

// routeStop hands a blocked job's end to whoever can act on it before the
// owner (vap-wulp; notify.StopRouteOf decides who): an agent gets a bead
// naming what the job is missing, and an API client that sent the job is
// told and reads it back. The thread records where it went only once that
// worked, so the owner's Inbox skips it; any other end, or a hand-off that
// failed, clears the record and leaves the job with the owner.
func (s *Scheduler) routeStop(ctx context.Context, item *store.WorkItem, e *notify.JobEnd) {
	if e.FinalState == store.WorkStateBlocked {
		// The owner wrote while this attempt ran: the job runs again with the
		// message, so this end is not one to hand on.
		if pending, err := s.Store.FollowUpPending(ctx, item.ID); err != nil || pending {
			return
		}
	}
	threadID := itemThreadID(item)
	if e.FinalState == store.WorkStateBlocked && s.SenderOf != nil && threadID != "" {
		if th, err := s.Store.GetThread(ctx, threadID); err == nil && th != nil && th.Client != "" {
			e.Sender = s.SenderOf(th.Client)
		}
	}
	r := notify.StopRouteOf(*e)
	routed, failed := false, false
	switch r.To {
	case notify.RouteAgent:
		routed, failed = s.sendStopToAgent(ctx, item, *e, r)
	case notify.RouteSender:
		routed = true // the sender reads the job's state and reason through the API
		if s.TellSender != nil {
			// A mail that could not go (a full mailbox, say) leaves the job
			// with the owner: a sender waiting on its mail would never hear.
			if err := s.TellSender(ctx, e.Sender, *e); err != nil {
				fmt.Printf("vapulad sender not told item=%s sender=%s err=%v\n", item.ID, e.Sender, err)
				routed = false
			}
		}
	}
	if threadID == "" {
		return
	}
	var err error
	switch {
	case routed:
		err = s.Store.SetThreadStopRoute(ctx, threadID, store.ThreadStopRoute{Route: r.To, Target: e.Sender, Lacking: r.Lacking,
			State: store.WorkStateBlocked}, time.Now())
	case failed:
		err = s.Store.SetThreadStopRoute(ctx, threadID, store.ThreadStopRoute{Route: notify.RouteFailed, Lacking: r.Lacking,
			State: store.WorkStateBlocked}, time.Now())
	default:
		err = s.Store.ClearThreadStopRoute(ctx, threadID)
	}
	if err != nil {
		fmt.Printf("vapulad stop route not recorded item=%s err=%v\n", item.ID, err)
	}
}

// sendStopToAgent files the agent bead for a job blocked for missing
// access. It reports whether the bead was filed, and whether filing it
// failed; with no fault filer set there is no agent route, and neither is
// true. A failed filing leaves the job in the owner's Inbox, which says so,
// rather than paging the owner (InboxOnFail).
func (s *Scheduler) sendStopToAgent(ctx context.Context, item *store.WorkItem, e notify.JobEnd, r notify.StopRoute) (filed, failed bool) {
	if s.FileAgentFault == nil {
		return false, false
	}
	f := AgentFault{Title: notify.FaultTitle(e), Repo: e.Repo, JobTitle: e.Title, Phase: e.Phase,
		Detail: e.ErrorDetail, PRURL: e.PRURL, JobURL: e.JobURL, Lacking: r.Lacking, InboxOnFail: true}
	if err := s.FileAgentFault(ctx, f); err != nil {
		fmt.Printf("vapulad blocked job not sent to an agent item=%s err=%v\n", item.ID, err)
		return false, true
	}
	return true, false
}
