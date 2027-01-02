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

// The opening words of the line a filed bead's description carries: the
// project and phase the job stopped in. The waiting page reads it back off
// the bead (fault_watch.go), so the body is written from this name alone.
// What the bead carries for the watch to read beyond that — its cause and
// the addresses of its work — goes in the fault data section (adapters.
// FaultDataSection), which only the watch parses.
const faultJobLine = "A job in " // "A job in <repo> stopped (<phase>). …"

// faultBranchLine starts a red default branch's bead: "The checks fail on
// the head of <repo>'s default branch (<phase>). …"
const faultBranchLine = "The checks fail on the head of "

// faultUnreadLine starts an unreadable default branch's bead: "Vapula cannot
// read <repo>'s default branch (<phase>). …"
const faultUnreadLine = "Vapula cannot read "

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
// job's words, which stay in the job; what a review failure means for the
// work follows it, before what to do. The page is deduplicated by the
// fault's cause, not by its bead title: several failures with one cause —
// two pull requests one reviewer refusal stopped, say — page once.
func (s *Server) FileAgentFault(ctx context.Context, f scheduler.AgentFault) error {
	err := s.fileAgentFault(ctx, f)
	if err != nil && s.ownerAlert != nil && !f.InboxOnFail {
		link := f.PRURL
		if link == "" {
			link = f.JobURL
		}
		text := notify.FaultPhone(f.Repo, f.Phase)
		if impact := notify.FaultImpact(f.Phase); impact != "" {
			text += "\n" + impact
		}
		s.ownerAlert(ctx, faultAlertKey(f), "Vapula: a problem needs a look",
			text+"\nVapula could not hand it to an agent, so no one is looking at it yet.\n"+
				"Ask "+s.SignalsConfig().Helper()+" to look at it.", link)
	}
	return err
}

// faultAlertKey names the condition an unfiled fault pages for: its cause
// (faultCause), on the pager's channel. The key names the cause, not its
// current numbers, so the pager's dedup window holds a repeat of one
// condition back however its text changes; it never reaches the phone.
func faultAlertKey(f scheduler.AgentFault) string {
	return "fault-unfiled:" + faultCause(f)
}

// faultCause is the stable name of the condition f stands for on the
// phone and on its bead, shared by every failure of one cause: a cause
// outside any job is one whatever the repository; a review that could not
// finish is one per its stable category — a refusal, Vapula's own machinery
// or no usable verdict — and the provider a refusal ended on when it names
// one, so one reviewer refusal pages once across repositories while a
// checkout that could not be put back is never held back as a refusal; any
// other job's trouble is one per project and phase, never per pull request.
func faultCause(f scheduler.AgentFault) string {
	switch {
	case f.Repo == "" || notify.Systemic(f.Phase):
		return f.Phase
	case f.Cause != "":
		if f.Provider != "" {
			return f.Phase + ":" + f.Cause + "@" + f.Provider
		}
		return f.Phase + ":" + f.Cause
	default:
		return f.Phase + "@" + f.Repo
	}
}

// faultBeadCause is the cause a filed bead carries in its fault data
// section for the waiting watch to hold repeats of one trouble back across
// checks (fault_watch.go): faultCause when the cause is shared beyond the
// bead itself — a review failure by its category, or a cause outside any
// job — and "" otherwise, where each of a project's own troubles holds its
// repeat back by the bead's id alone. Beads that come due together share
// one page however their causes key.
func faultBeadCause(f scheduler.AgentFault) string {
	if f.Cause != "" || notify.Systemic(f.Phase) {
		return faultCause(f)
	}
	return ""
}

// SetOwnerAlert sets how the server pages the owner: the fallback for a
// fault bead it cannot file, and fault beads no agent picks up.
func (s *Server) SetOwnerAlert(alert OwnerAlerter) {
	s.ownerAlert = alert
}

func (s *Server) fileAgentFault(ctx context.Context, f scheduler.AgentFault) error {
	db, beads := s.faultStore()
	if db == "" {
		return fmt.Errorf("no fault database is set")
	}
	label := agentFaultLabel + ":" + f.Phase
	s.faultFiling.Lock()
	defer s.faultFiling.Unlock()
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
			return beads.Note(ctx, db, b.ID, note+": "+store.CleanDetailText(f.Detail, maxFaultDetail))
		}
	}
	p := 1
	_, err = beads.Create(ctx, db, adapters.NewBead{Title: f.Title, Description: agentFaultBody(f), IssueType: "bug", Priority: &p,
		Labels: []string{"bug", agentFaultLabel, label}})
	return err
}

// faultStore is the fault database and the client that reaches it.
func (s *Server) faultStore() (string, faultBeads) {
	db := s.CanaryConfig().FaultDatabase
	if s.faultBeads != nil {
		return db, s.faultBeads
	}
	return db, adapters.CLIBeadsClient{}
}

// maxFaultDetail bounds the error text on an agent bead: room for the end of
// a failing command's output, which an alert's one line has no space for.
const maxFaultDetail = 1200

// agentFaultBody says which job stopped, where to look and what to do. Its
// first line and its fault data section are read back off the bead by the
// waiting page (faultBeadRepo, adapters.ParseFaultData), from those names
// alone; the section is all the watch reads of the addresses, so error
// output around it can never hand the owner a click target (vap-i6ch).
func agentFaultBody(f scheduler.AgentFault) string {
	var body strings.Builder
	switch {
	case f.Repo == "":
		fmt.Fprintf(&body, "Vapula found this outside any job (%s). An agent can deal with it, so the owner was not paged; this bead is for an agent.\n\n", f.Phase)
	case f.Phase == "default_branch_red":
		fmt.Fprintf(&body, "%s%s's default branch (%s). An agent can look into this, so the owner was not paged; this bead is for an agent.\n\n", faultBranchLine, f.Repo, f.Phase)
	case f.Phase == defaultBranchUnreadPhase:
		fmt.Fprintf(&body, "%s%s's default branch (%s). An agent can look into this, so the owner was not paged; this bead is for an agent.\n\n", faultUnreadLine, f.Repo, f.Phase)
	default:
		fmt.Fprintf(&body, "%s%s stopped (%s). An agent can look into this, so the owner was not paged; this bead is for an agent.\n\n", faultJobLine, f.Repo, f.Phase)
	}
	if f.JobTitle != "" {
		// One line whatever the job's title holds: the body's lines are read
		// back off the bead (faultBeadRepo), structure and all.
		fmt.Fprintf(&body, "Job: %s\n", strings.Join(strings.Fields(f.JobTitle), " "))
	}
	if section := adapters.FaultDataSection(adapters.FaultData{Cause: faultBeadCause(f), PRURL: f.PRURL, JobPage: f.JobURL}); section != "" {
		body.WriteString("\n" + section + "\n")
	}
	label := "Error"
	if f.Phase == "review_changes_requested" {
		label = "Open review points"
	}
	fmt.Fprintf(&body, "\n%s: %s\n", label, store.CleanDetailText(f.Detail, maxFaultDetail))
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
	case "no_change_needed", "preflight_access":
		what := f.Lacking
		if what == "" {
			what = "access it needs"
		}
		body.WriteString("The job is blocked: it is missing " + what + ". Find out what exactly it needs from its report, and provide it where the job's worker " +
			"can use it, such as a token in Vapula's credentials or access on the host or repository, then rerun the job. " +
			"If no agent can grant it, it is the owner's: ask as below. ")
	case mailboxUnreadPhase:
		body.WriteString("The program that holds this mailbox stopped reading it, so do not leave this to that program or mail it there: " +
			"another agent must take this. Find out why its scheduled check no longer runs and get it running again. " +
			"Vapula notes here when the mailbox is read again; whoever fixes it closes this bead. ")
	case "default_branch_red":
		body.WriteString("Find out why these checks fail on the default branch's head commit and fix the cause there. Vapula adds a note when the branch is red at a new " +
			"commit, and notes here when it is green again; whoever fixes it closes this bead. ")
	case defaultBranchUnreadPhase:
		body.WriteString("Failing checks there go unseen until this is fixed. Find out why the repository, its head commit or its checks cannot be read " +
			"(the token's access, a renamed or removed repository, the forge) and fix that; close this bead once it reads again. ")
	default:
		body.WriteString("Find out why it stopped and fix the cause, in Vapula or in the job's repository. Then rerun the job, or press Review again on a review. ")
	}
	body.WriteString("Claim this bead before you start. To ask the owner a question: " +
		"a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator. " +
		"Say on this bead what you asked. Repeats add notes here while the bead is open.")
	return body.String()
}

// faultBeadRepo is the project a filed bead's description names on its
// first line ("A job in <repo> stopped", or "The checks fail on the head of
// <repo>'s default branch"), or "" when it names none: a cause outside any
// job.
func faultBeadRepo(desc string) string {
	for _, line := range strings.Split(desc, "\n") {
		if rest, ok := strings.CutPrefix(line, faultJobLine); ok {
			if repo, _, ok := strings.Cut(rest, " stopped"); ok {
				return strings.TrimSpace(repo)
			}
		}
		for _, prefix := range []string{faultBranchLine, faultUnreadLine} {
			if rest, ok := strings.CutPrefix(line, prefix); ok {
				if repo, _, ok := strings.Cut(rest, "'s default branch"); ok {
					return strings.TrimSpace(repo)
				}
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
