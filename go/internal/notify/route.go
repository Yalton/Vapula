package notify

import (
	"slices"

	"vapula.dev/vapula/internal/ownertext"
	"vapula.dev/vapula/internal/store"
)

// Who hears about a blocked job (vap-wulp). A job that ended blocked goes
// first to whoever can act on it, and the owner's Inbox shows it only when
// no one else can, or when handing it on failed:
//
//   - A stop that needs an approval, the owner's yes, stays with the owner.
//   - A job another program sent through the API (a scoped API client, not
//     one acting as the owner) goes back to that sender, which reads the
//     job's state and reason through the API and, when it holds a standing
//     mailbox, gets a mail about it.
//   - A job missing a token or login, or access to a host or repository,
//     goes to an agent as a bead (FaultTitle names what is missing).
//   - Anything else stays with the owner.
//
// ownertext decides what kind of stop it is and what was missing; this
// decides who hears about it.

// Stop routes: where a blocked job's end went.
const (
	RouteOwner  = "owner"
	RouteAgent  = "agent"
	RouteSender = "sender"
	// RouteFailed: handing it to an agent failed, so the owner has it.
	RouteFailed = store.StopRouteFailed
	// RouteFault: any other end an agent got as a fault bead (ForAgent),
	// which keeps it out of the owner's Inbox too (vap-i355).
	RouteFault = "fault"
	// RouteDrill: a drill job's end, which only the session that submitted
	// it reads, through the job API (store.DrillKey).
	RouteDrill = "drill"
)

// StopRoute is where a job's end goes, and what it was missing when an
// agent is to find it.
type StopRoute struct {
	To string // RouteOwner, RouteAgent or RouteSender
	// Lacking names what the job is missing ("a token or login"); "" when
	// the report names nothing.
	Lacking string
}

// StopRouteOf decides where e goes. Only a blocked end is routed away from
// the owner; every other end is RouteOwner here (ForAgent and JobEnded
// handle those).
func StopRouteOf(e JobEnd) StopRoute {
	if e.FinalState != store.WorkStateBlocked {
		return StopRoute{To: RouteOwner}
	}
	f := ownertext.Facts{Repo: e.Repo, Title: e.Title, State: e.FinalState, Phase: e.Phase, ErrorKind: e.ErrorKind, Detail: e.ErrorDetail}
	lack := ownertext.Lacking(f)
	if slices.Contains(lack, ownertext.LackApproval) || ownertext.AsksOwner(e.ErrorDetail) || ownertext.Kind(f) == ownertext.KindOwnerQuestion {
		return StopRoute{To: RouteOwner, Lacking: ownertext.JoinLacking(lack)}
	}
	if e.Sender != "" {
		return StopRoute{To: RouteSender, Lacking: ownertext.JoinLacking(lack)}
	}
	if len(lack) > 0 {
		return StopRoute{To: RouteAgent, Lacking: ownertext.JoinLacking(lack)}
	}
	if ownertext.Kind(f) == ownertext.KindNoAccess {
		// A refusal before the worker started is always missing access,
		// even when its words name none of the kinds.
		return StopRoute{To: RouteAgent}
	}
	return StopRoute{To: RouteOwner}
}

// lackingPhrase is what a routed job is missing, for a sentence.
func lackingPhrase(lacking string) string {
	if lacking == "" {
		return "access it needs"
	}
	return lacking
}

// RouteLine is the plain sentence the job page shows for a stop that went
// to route (RouteAgent or RouteSender) rather than to the owner: where it
// went and why, so an owner who opens the job is not left wondering whether
// to act. sender names the API client for RouteSender. "" for RouteOwner.
func RouteLine(route, sender, lacking string) string {
	switch route {
	case RouteAgent:
		if lacking == "" {
			return "The job lacks access it needs, and a helper agent will try to supply it. You hear about it only if no helper can."
		}
		return "The job lacks " + lacking + ", and a helper agent will try to supply it. You hear about it only if no helper can."
	case RouteSender:
		return sender + ", the program that sent this job, has the outcome and handles it."
	case RouteFault:
		return "An agent has this as a fault to fix. You hear about it only if it needs you."
	case RouteDrill:
		return "This was a test run. The session that started it reads the result; nothing here needs you."
	}
	return ""
}

// RouteFailedLine leads the owner's Inbox entry for a blocked job Vapula
// could not hand to an agent, so the owner knows no one else has it.
func RouteFailedLine(lacking string) string {
	return "Vapula could not hand this to an agent, so no one else is on it. It is missing " + lackingPhrase(lacking) + "."
}
