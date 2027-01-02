package notify

import (
	"strconv"
	"strings"

	"vapula.dev/vapula/internal/store"
)

// Who hears about a job that stopped (vap-i6ch). The owner's phone rings
// only when the owner is really needed, and no job end is that by itself:
// everything an agent can look into, such as a failing test, a review that
// could not finish, a reviewer who still asks for changes or the forge being
// down, goes to an agent as a bead (scheduler.FaultFiler), and the feed
// still posts it. An agent that finds only the owner can decide asks in the
// Vapula Inbox. A job that waits for provider usage or a sign-in stays
// queued and starts by itself; a signed-out provider pages once, with its
// sign-in link, from the server.
//
// A page vapulad does send (an owner alert) is read on a phone, by an owner
// who must understand it without opening anything: what happened, what that
// means for the work and what only the owner can do, in that order, as whole
// sentences, with no ids, codes or raw error text.

// maxQuotedTitle bounds a job title quoted in a bead title.
const maxQuotedTitle = 80

// silentPhases are needs_owner phases that are neither the owner's nor an
// agent's to act on: someone closed the job's pull request on purpose. The
// feed still posts them.
var silentPhases = map[string]bool{"pr_closed": true}

// ForAgent reports whether a job's end goes to an agent as a bead: it
// stopped for the owner, or a priority-1 bead failed. quiet are the
// operator's own stops (QuietPhases).
func ForAgent(e JobEnd, quiet map[string]bool) bool {
	switch e.FinalState {
	case store.WorkStateNeedsOwner:
		return !quiet[e.Phase] && !silentPhases[e.Phase]
	case store.WorkStateFailed:
		return e.SourceKind == "bead" && e.Priority <= 1
	}
	return false
}

// FaultTitle is the title of the agent bead for a job's end, written as a
// plain sentence without its full stop. A cause outside the job (systemic)
// names no job or repository, so every job it stops shares one bead; any
// other names the project and the pull request, or the job. The title is
// for the agent's bead: it may carry a pull request number or quote the
// job. The owner's phone gets FaultPhone instead, which carries neither.
func FaultTitle(e JobEnd) string {
	if e.FinalState == store.WorkStateNeedsOwner && Systemic(e.Phase) {
		return systemicFault(e.Phase)
	}
	what := quoted(e.Title)
	if e.PRNumber > 0 {
		what = "pull request #" + strconv.Itoa(e.PRNumber)
	}
	repo := shortRepo(e.Repo)
	if e.FinalState == store.WorkStateFailed {
		return "In " + repo + ", the priority-1 job " + what + " failed"
	}
	if e.FinalState == store.WorkStateBlocked {
		// A job blocked for missing access (StopRouteOf, vap-wulp).
		// The job's id keeps two jobs with one title on beads of their own.
		if e.ExternalID != "" {
			what += " (job " + e.ExternalID + ")"
		}
		return "In " + repo + ", " + what + " is missing " + lackingPhrase(StopRouteOf(e).Lacking)
	}
	switch phase := e.Phase; {
	case phase == "review_changes_requested":
		return "In " + repo + ", the reviewer still asks for changes on " + what + " after every repair round"
	case phase == "review_failed":
		return "In " + repo + ", the review of " + what + " could not finish"
	case phase == "verify_failed":
		return "In " + repo + ", the tests for " + what + " do not pass"
	case phase == "smoke_failed" || phase == "verify_failed_pr_open" || phase == "ci_failed" ||
		phase == "ci_wait_failed" || strings.HasSuffix(phase, "_repair_failed"):
		return "In " + repo + ", the checks on " + what + " do not pass"
	case phase == "merge_failed" || phase == "rebase_conflict" || phase == "ci_repair_push" || phase == "pr_check":
		return "In " + repo + ", Vapula could not update or merge " + what
	case phase == "credential_check":
		return "In " + repo + ", the change for " + what + " holds a credential, or could not be checked for one"
	case phase == "tamper_check":
		return "In " + repo + ", the tests for " + what + " fake the standard library, or could not be checked"
	case phase == "worker_oom":
		return "In " + repo + ", " + what + " ran out of memory"
	}
	return "In " + repo + ", " + what + " stopped and needs a look"
}

// systemicFault is the shared bead title of a cause outside the job.
func systemicFault(phase string) string {
	switch phase {
	case "forge_unavailable_exhausted":
		return "Vapula could not reach the code forge, and jobs stopped"
	case "model_unavailable_exhausted":
		return "The local model server kept failing, and jobs stopped"
	case "broker_refused_exhausted":
		return "The credential broker kept refusing jobs, and they stopped"
	case "usage_limit_exhausted", "no_frontier_exhausted":
		return "Jobs stopped for want of a provider, though not every provider was out"
	case "provider_failed_exhausted":
		return "Every provider failed some jobs, and they stopped"
	case "launch_failed_exhausted":
		return "Vapula could not start workers, and jobs stopped"
	case "env_blocked":
		return "Jobs could not start: Vapula is missing something it needs"
	}
	return "Jobs stopped: " + phase
}

func shortRepo(repo string) string {
	if _, name, ok := strings.Cut(repo, "/"); ok && name != "" {
		return name
	}
	return repo
}

// quoted is a job's title for a bead title, in quotes and cut at a word to
// maxQuotedTitle runes; "a job" when it has none.
func quoted(title string) string {
	t := strings.Join(strings.Fields(title), " ")
	if t == "" {
		return "a job"
	}
	if r := []rune(t); len(r) > maxQuotedTitle {
		cut := string(r[:maxQuotedTitle])
		if i := strings.LastIndex(cut, " "); i > maxQuotedTitle/2 {
			cut = cut[:i]
		}
		t = strings.TrimRight(cut, " ,.;:") + "…"
	}
	return "“" + t + "”"
}

// FaultPhone is the plain sentence an owner's page says about a fault: what
// failed, and in which project when the fault names one (repo). It is
// written from the project and the phase alone, never from the bead's title
// or the job's words: a pull request number, a job id and raw job text stay
// off the phone and in the job, where the agent's bead carries them
// (vap-i6ch). A cause outside the job says what stopped, as its shared bead
// title does; a phase with no plain form here says only that a job stopped.
func FaultPhone(repo, phase string) string {
	if Systemic(phase) {
		return systemicFault(phase) + "."
	}
	if phase == "disk_full" {
		return "Vapula's state disk is almost full."
	}
	if phase == "watch_panicked" || phase == "job_panicked" {
		return "Part of Vapula crashed."
	}
	if phase == "config_mistake" {
		return "Vapula's settings file has a mistake."
	}
	if phase == "mailbox_unread" {
		return "A scheduled agent check has stopped."
	}
	if repo == "" {
		return "A job stopped and needs a look."
	}
	var what string
	switch {
	case phase == "review_changes_requested":
		what = "the reviewer still asks for changes after every repair round"
	case phase == "review_failed":
		what = "a review could not finish"
	case phase == "verify_failed":
		what = "the tests do not pass"
	case phase == "smoke_failed" || phase == "verify_failed_pr_open" || phase == "ci_failed" ||
		phase == "ci_wait_failed" || strings.HasSuffix(phase, "_repair_failed"):
		what = "the checks do not pass"
	case phase == "merge_failed" || phase == "rebase_conflict" || phase == "ci_repair_push" || phase == "pr_check":
		what = "Vapula could not update or merge a change"
	case phase == "credential_check":
		what = "a change holds a credential, or could not be checked for one"
	case phase == "tamper_check":
		what = "the tests fake the standard library, or could not be checked"
	case phase == "worker_oom":
		what = "a job ran out of memory"
	case phase == "default_branch_unread":
		what = "Vapula cannot read the default branch, so failing checks go unseen"
	case phase == "no_change_needed" || phase == "preflight_access":
		what = "a job is missing access it needs"
	default:
		what = "a job stopped and needs a look"
	}
	return "In " + shortRepo(repo) + ", " + what + "."
}

// FaultImpact says what a fault means for the owner's work, in plain
// words, or "" when the phase needs nothing said beyond its own line: a
// review that could not finish blocks its pull request from merging until
// the review succeeds, and the owner hears that after the failure and
// before what to do (vap-i6ch). It is written for the phone like
// FaultPhone: whole sentences, no ids or raw error text.
func FaultImpact(phase string) string {
	if phase == "review_failed" {
		return "The pull request cannot be merged until the review succeeds."
	}
	return ""
}

// Systemic reports a phase whose cause is outside the job: the forge, the
// model server, the credential broker, worker launches or the providers
// kept failing, or something Vapula needs to run jobs is missing. One agent
// bead covers every job it stops (FaultTitle), and one owner alert covers
// them all however their numbers differ.
func Systemic(phase string) bool {
	return phase == "env_blocked" || strings.HasSuffix(phase, "_exhausted")
}
