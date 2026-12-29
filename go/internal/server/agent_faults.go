package server

import (
	"context"
	"fmt"
	"net/url"
	"strings"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// Jobs that stop for Vapula's own trouble, such as a review that could not
// finish, go to an agent as a bead in Vapula's fault database instead of to
// the owner's phone (vap-i6ch). One bead per pull request (or job); a repeat
// while it is open adds a note.

// agentFaultLabel marks the beads FileAgentFault files; the phase is added
// after a colon.
const agentFaultLabel = "agent-fault"

// faultBeads is what FileAgentFault needs of a beads client.
type faultBeads interface {
	WithLabel(ctx context.Context, database, label string, all bool) ([]adapters.SourceBead, error)
	Create(ctx context.Context, database string, b adapters.NewBead) (string, error)
	Note(ctx context.Context, database, beadID, text string) error
}

// JobLink is the address of a job's thread on Vapula's web page, or "" with
// no public URL or no such thread (scheduler.Scheduler.JobLink).
func (s *Server) JobLink(threadID string) string {
	if s.cfg.PublicURL == "" || threadID == "" {
		return ""
	}
	th, err := s.store.GetThread(context.Background(), threadID)
	if err != nil || th == nil {
		return ""
	}
	return s.threadURL(*th)
}

// threadURL is the address of th on Vapula's web page, or "" with no
// public URL.
func (s *Server) threadURL(th store.Thread) string {
	if s.cfg.PublicURL == "" {
		return ""
	}
	return strings.TrimRight(s.cfg.PublicURL, "/") + "/?contact=" + url.QueryEscape(th.Contact) + "&thread=" + url.QueryEscape(th.ID)
}

// FileAgentFault files a bead for an agent about f in Vapula's fault
// database (scheduler.FaultFiler). One bead per title: jobs one cause stops
// share it, and a repeat while it is open adds a note.
//
// When the bead cannot be filed, for one because the beads server is down,
// the owner is paged instead, so the trouble is not lost (vap-i6ch).
func (s *Server) FileAgentFault(ctx context.Context, f scheduler.AgentFault) error {
	err := s.fileAgentFault(ctx, f)
	if err != nil && s.ownerAlert != nil {
		s.ownerAlert(ctx, "fault-unfiled:"+f.Title, "Vapula: a problem needs a look",
			notify.FaultLine(f.Title, nil)+"\nVapula could not hand it to an agent, so no one is looking at it yet.\n"+
				"Ask "+s.SignalsConfig().Helper()+" to look at it.", "")
	}
	return err
}

// SetOwnerAlert sets how the server pages the owner: the fallback for a
// fault bead it cannot file, and fault beads no agent picks up.
func (s *Server) SetOwnerAlert(alert OwnerAlerter) {
	s.ownerAlert = alert
}

func (s *Server) fileAgentFault(ctx context.Context, f scheduler.AgentFault) error {
	db := s.CanaryConfig().FaultDatabase
	if db == "" {
		return fmt.Errorf("no fault database is set")
	}
	beads := s.faultBeads
	if beads == nil {
		beads = adapters.CLIBeadsClient{}
	}
	label := agentFaultLabel + ":" + f.Phase
	open, err := beads.WithLabel(ctx, db, label, false)
	if err != nil {
		return fmt.Errorf("list agent faults: %w", err)
	}
	where := f.JobURL
	if f.PRURL != "" {
		where = f.PRURL
	}
	for _, b := range open {
		if b.Title == f.Title {
			note := "Again"
			if f.JobTitle != "" {
				note += ", for " + f.JobTitle
			}
			if where != "" {
				note += " (" + where + ")"
			}
			return beads.Note(ctx, db, b.ID, note+": "+store.CleanAlertText(f.Detail))
		}
	}
	p := 1
	_, err = beads.Create(ctx, db, adapters.NewBead{Title: f.Title, Description: agentFaultBody(f), IssueType: "bug", Priority: &p,
		Labels: []string{"bug", agentFaultLabel, label}})
	return err
}

// agentFaultBody says which job stopped, where to look and what to do.
func agentFaultBody(f scheduler.AgentFault) string {
	var body strings.Builder
	switch {
	case f.Repo == "":
		fmt.Fprintf(&body, "Vapula found this outside any job (%s). An agent can deal with it, so the owner was not paged; this bead is for an agent.\n\n", f.Phase)
	case f.Phase == "default_branch_red":
		fmt.Fprintf(&body, "The checks fail on the head of %s's default branch (%s). An agent can look into this, so the owner was not paged; this bead is for an agent.\n\n", f.Repo, f.Phase)
	default:
		fmt.Fprintf(&body, "A job in %s stopped (%s). An agent can look into this, so the owner was not paged; this bead is for an agent.\n\n", f.Repo, f.Phase)
	}
	if f.JobTitle != "" {
		fmt.Fprintf(&body, "Job: %s\n", f.JobTitle)
	}
	if f.JobURL != "" {
		fmt.Fprintf(&body, "Job page: %s\n", f.JobURL)
	}
	if f.PRURL != "" {
		fmt.Fprintf(&body, "Pull request: %s\n", f.PRURL)
	}
	label := "Error"
	if f.Phase == "review_changes_requested" {
		label = "Open review points"
	}
	fmt.Fprintf(&body, "\n%s: %s\n", label, store.CleanAlertText(f.Detail))
	if len(f.Failures) > 0 {
		body.WriteString("\nChecks failing:\n")
		for _, line := range f.Failures {
			fmt.Fprintf(&body, "- %s\n", line)
		}
	}
	body.WriteString("\n")
	switch f.Phase {
	case "review_changes_requested":
		body.WriteString("The reviewer still asks for changes after every repair round. In a fresh session, on another provider than the author's where possible, " +
			"fix the open review points on the pull request, or show on it why they are wrong. ")
	case "disk_full":
		body.WriteString("Free space on the disk that holds Vapula's state: old job checkouts, worker images and caches first. Delete nothing that has no backup. ")
	case "default_branch_red":
		body.WriteString("Find out why these checks fail on the default branch's head commit and fix the cause there. Vapula adds a note when the branch is red at a new " +
			"commit, and notes here when it is green again; whoever fixes it closes this bead. ")
	default:
		body.WriteString("Find out why it stopped and fix the cause, in Vapula or in the job's repository. Then rerun the job, or press Review again on a review. ")
	}
	body.WriteString("Claim this bead before you start. If only the owner can decide something, tell whoever dispatched you, in plain words; " +
		"only when no one did, ask the owner in the Vapula Inbox with ask_owner. Say on this bead what you asked. " +
		"Repeats add notes here while the bead is open.")
	return body.String()
}
