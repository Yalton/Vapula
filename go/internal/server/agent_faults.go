package server

import (
	"context"
	"fmt"
	"net/url"
	"strings"

	"vapula.dev/vapula/internal/adapters"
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
// database (scheduler.FaultFiler).
func (s *Server) FileAgentFault(ctx context.Context, f scheduler.AgentFault) error {
	db := s.CanaryConfig().FaultDatabase
	if db == "" {
		return fmt.Errorf("no fault database is set")
	}
	beads := s.faultBeads
	if beads == nil {
		beads = adapters.CLIBeadsClient{}
	}
	title := agentFaultTitle(f)
	label := agentFaultLabel + ":" + f.Phase
	detail := store.CleanAlertText(f.Detail)
	open, err := beads.WithLabel(ctx, db, label, false)
	if err != nil {
		return fmt.Errorf("list agent faults: %w", err)
	}
	for _, b := range open {
		if b.Title == title {
			return beads.Note(ctx, db, b.ID, "Again: "+detail)
		}
	}
	var body strings.Builder
	fmt.Fprintf(&body, "A job in %s stopped for Vapula's own trouble (%s), so the owner was not paged; this bead is for an agent.\n\n", f.Repo, f.Phase)
	if f.JobTitle != "" {
		fmt.Fprintf(&body, "Job: %s\n", f.JobTitle)
	}
	if f.JobURL != "" {
		fmt.Fprintf(&body, "Job page: %s\n", f.JobURL)
	}
	if f.PRURL != "" {
		fmt.Fprintf(&body, "Pull request: %s\n", f.PRURL)
	}
	fmt.Fprintf(&body, "\nError: %s\n\nFind why it failed and fix Vapula. Then press Review again on the job, or rerun it. A repeat while this bead is open adds a note here.", detail)
	p := 1
	_, err = beads.Create(ctx, db, adapters.NewBead{Title: title, Description: body.String(), IssueType: "bug", Priority: &p,
		Labels: []string{"bug", agentFaultLabel, label}})
	return err
}

// agentFaultTitle names the pull request, or the job when it has none.
func agentFaultTitle(f scheduler.AgentFault) string {
	what := "The review"
	if f.Phase != "review_failed" {
		what = "A job"
	}
	switch {
	case f.PRNumber > 0:
		return fmt.Sprintf("%s of %s PR #%d could not finish", what, f.Repo, f.PRNumber)
	case f.JobTitle != "":
		return fmt.Sprintf("%s in %s could not finish: %s", what, f.Repo, f.JobTitle)
	}
	return fmt.Sprintf("%s in %s could not finish", what, f.Repo)
}
