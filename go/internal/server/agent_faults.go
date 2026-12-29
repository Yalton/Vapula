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

// The opening words of the lines a filed bead's description carries, one
// per fact: the project and phase the job stopped in, and where to look.
// The waiting page reads them back off the bead (fault_watch.go), so the
// body is written from these names alone.
const (
	faultJobLine     = "A job in "      // "A job in <repo> stopped (<phase>). …"
	faultPRLine      = "Pull request: " // the pull request's address, when there is one
	faultJobPageLine = "Job page: "     // the job's page on Vapula's web site
)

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
// the owner is paged instead, so the trouble is not lost (vap-i6ch). The
// page links the pull request, or the job's page when the trouble has no
// pull request, so the owner can open it from the phone. Its plain line
// names the project and the trouble, never a pull request number or the
// job's words, which stay in the job. The page is deduplicated by the
// fault's cause, not by its bead title: several failures with one cause —
// two pull requests one reviewer refusal stopped, say — page once.
func (s *Server) FileAgentFault(ctx context.Context, f scheduler.AgentFault) error {
	err := s.fileAgentFault(ctx, f)
	if err != nil && s.ownerAlert != nil {
		link := f.PRURL
		if link == "" {
			link = f.JobURL
		}
		s.ownerAlert(ctx, faultAlertKey(f), "Vapula: a problem needs a look",
			notify.FaultPhone(f.Repo, f.Phase)+"\nVapula could not hand it to an agent, so no one is looking at it yet.\n"+
				"Ask "+s.SignalsConfig().Helper()+" to look at it.", link)
	}
	return err
}

// faultAlertKey names the condition an unfiled fault pages for: a cause
// outside any job is one condition whatever the repository, and a job's
// trouble is one condition per project and phase, never per pull request.
// The key names the cause, not its current numbers, so the pager's dedup
// window holds a repeat of one condition back however its text changes; it
// never reaches the phone.
func faultAlertKey(f scheduler.AgentFault) string {
	if f.Repo == "" || notify.Systemic(f.Phase) {
		return "fault-unfiled:" + f.Phase
	}
	return "fault-unfiled:" + f.Phase + "@" + f.Repo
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

// agentFaultBody says which job stopped, where to look and what to do. Its
// first line and its two address lines are read back off the bead by the
// waiting page (faultBeadRepo, beadField), from the names above.
func agentFaultBody(f scheduler.AgentFault) string {
	var body strings.Builder
	if f.Repo == "" {
		fmt.Fprintf(&body, "Vapula found this outside any job (%s). An agent can deal with it, so the owner was not paged; this bead is for an agent.\n\n", f.Phase)
	} else {
		fmt.Fprintf(&body, "%s%s stopped (%s). An agent can look into this, so the owner was not paged; this bead is for an agent.\n\n", faultJobLine, f.Repo, f.Phase)
	}
	if f.JobTitle != "" {
		// One line whatever the job's title holds: the body's lines are read
		// back off the bead (beadField, faultBeadRepo), structure and all.
		fmt.Fprintf(&body, "Job: %s\n", strings.Join(strings.Fields(f.JobTitle), " "))
	}
	if f.JobURL != "" {
		fmt.Fprintf(&body, "%s%s\n", faultJobPageLine, f.JobURL)
	}
	if f.PRURL != "" {
		fmt.Fprintf(&body, "%s%s\n", faultPRLine, f.PRURL)
	}
	label := "Error"
	if f.Phase == "review_changes_requested" {
		label = "Open review points"
	}
	fmt.Fprintf(&body, "\n%s: %s\n\n", label, store.CleanAlertText(f.Detail))
	switch f.Phase {
	case "review_changes_requested":
		body.WriteString("The reviewer still asks for changes after every repair round. In a fresh session, on another provider than the author's where possible, " +
			"fix the open review points on the pull request, or show on it why they are wrong. ")
	case "disk_full":
		body.WriteString("Free space on the disk that holds Vapula's state: old job checkouts, worker images and caches first. Delete nothing that has no backup. ")
	default:
		body.WriteString("Find out why it stopped and fix the cause, in Vapula or in the job's repository. Then rerun the job, or press Review again on a review. ")
	}
	body.WriteString("Claim this bead before you start. If only the owner can decide something, tell whoever dispatched you, in plain words; " +
		"only when no one did, ask the owner in the Vapula Inbox with ask_owner. Say on this bead what you asked. " +
		"Repeats add notes here while the bead is open.")
	return body.String()
}

// beadField is the value of a "Label: value" line in a filed bead's
// description — its pull request or job page address, say — or "" when the
// bead carries no such line.
func beadField(desc, label string) string {
	for _, line := range strings.Split(desc, "\n") {
		if v, ok := strings.CutPrefix(line, label); ok {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

// faultBeadRepo is the project a filed bead's description names on its
// first line ("A job in <repo> stopped"), or "" when it names none: a cause
// outside any job.
func faultBeadRepo(desc string) string {
	for _, line := range strings.Split(desc, "\n") {
		if rest, ok := strings.CutPrefix(line, faultJobLine); ok {
			if repo, _, ok := strings.Cut(rest, " stopped"); ok {
				return strings.TrimSpace(repo)
			}
		}
	}
	return ""
}

// faultBeadPhase is the phase a filed bead's labels carry after
// agentFaultLabel and a colon, or "" when they carry none.
func faultBeadPhase(labels []string) string {
	for _, l := range labels {
		if p, ok := strings.CutPrefix(l, agentFaultLabel+":"); ok {
			return p
		}
	}
	return ""
}
