package notify

import (
	"strconv"
	"strings"

	"vapula.dev/vapula/internal/store"
)

// Who hears about a job that stopped (vap-i6ch). The owner's phone rings
// only when the owner is really needed: when agents have tried and cannot
// go on, and only the owner can act or decide. Everything an agent can look
// into, such as a failing test, a review that could not finish or the forge
// being down, goes to an agent as a bead instead (scheduler.FaultFiler), and
// the feed still posts it. A job that waits for provider usage or a sign-in
// stays queued and starts by itself; a signed-out provider pages once, with
// its sign-in link, from the server.
//
// A page is read on a phone, by an owner who must understand it without
// opening anything: what happened, what that means for the work and what
// only the owner can do, in that order, as whole sentences. It carries no
// bead or job ids, no phase codes and no raw error text; those stay in the
// job and in the feed post. Only the job's title may be shortened, and it
// is shortened at a word, never mid-sentence.

// maxPageTitle bounds the job title quoted in a page.
const maxPageTitle = 80

// plain is one page's three sentences.
type plain struct{ happened, means, do string }

func (p plain) text() string {
	return p.happened + "\n" + p.means + "\n" + p.do
}

// ownerPages are the needs_owner phases that page: agents tried and only
// the owner can go on. The last sentence says what only the owner can do.
var ownerPages = map[string]func(job string) plain{
	"review_changes_requested": func(job string) plain {
		return plain{"The reviewer still asks for changes to " + job + " after every repair round.",
			"Agents have tried; the pull request stays open and is not merged.",
			"Decide on the pull request: merge it as it is, close it, or write on it what to change."}
	},
}

// silentPhases are needs_owner phases that are neither the owner's nor an
// agent's to act on: someone closed the job's pull request on purpose. The
// feed still posts them.
var silentPhases = map[string]bool{"pr_closed": true}

// PagesOwner reports whether a needs_owner phase pages the owner.
func PagesOwner(phase string) bool {
	return ownerPages[phase] != nil
}

// ForAgent reports whether a job's end goes to an agent as a bead: it
// stopped for the owner in a phase that is not the owner's to act on, or a
// priority-1 bead failed. quiet are the operator's own stops (QuietPhases).
func ForAgent(e JobEnd, quiet map[string]bool) bool {
	switch e.FinalState {
	case store.WorkStateNeedsOwner:
		return !quiet[e.Phase] && !PagesOwner(e.Phase) && !silentPhases[e.Phase]
	case store.WorkStateFailed:
		return e.SourceKind == "bead" && e.Priority <= 1
	}
	return false
}

// pageText is the title and message of a job's page.
func pageText(e JobEnd) (title, message string) {
	return "Vapula: " + shortRepo(e.Repo) + " needs you", ownerPages[e.Phase](quoted(e.Title)).text()
}

// FaultTitle is the title of the agent bead for a job's end. A cause
// outside the job (systemic) names no job or repository, so every job it
// stops shares one bead; any other names the pull request, or the job.
func FaultTitle(e JobEnd) string {
	if e.FinalState == store.WorkStateNeedsOwner && systemic(e.Phase) {
		return systemicFault(e.Phase)
	}
	what := quoted(e.Title)
	if e.PRNumber > 0 {
		what = "pull request #" + strconv.Itoa(e.PRNumber)
	}
	repo := shortRepo(e.Repo)
	if e.FinalState == store.WorkStateFailed {
		return repo + ": the priority-1 job " + what + " failed"
	}
	switch phase := e.Phase; {
	case phase == "review_failed":
		return repo + ": the review of " + what + " could not finish"
	case phase == "verify_failed":
		return repo + ": the tests for " + what + " do not pass"
	case phase == "smoke_failed" || phase == "verify_failed_pr_open" || phase == "ci_failed" ||
		phase == "ci_wait_failed" || strings.HasSuffix(phase, "_repair_failed"):
		return repo + ": the checks on " + what + " do not pass"
	case phase == "merge_failed" || phase == "rebase_conflict" || phase == "ci_repair_push" || phase == "pr_check":
		return repo + ": Vapula could not update or merge " + what
	case phase == "credential_check":
		return repo + ": the change for " + what + " holds a credential, or could not be checked for one"
	case phase == "tamper_check":
		return repo + ": the tests for " + what + " fake the standard library, or could not be checked"
	case phase == "worker_oom":
		return repo + ": " + what + " ran out of memory"
	}
	return repo + ": " + what + " stopped (" + e.Phase + ")"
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

// quoted is a job's title for a page, in quotes and cut at a word to
// maxPageTitle runes; "A job" when it has none.
func quoted(title string) string {
	t := strings.Join(strings.Fields(title), " ")
	if t == "" {
		return "A job"
	}
	if r := []rune(t); len(r) > maxPageTitle {
		cut := string(r[:maxPageTitle])
		if i := strings.LastIndex(cut, " "); i > maxPageTitle/2 {
			cut = cut[:i]
		}
		t = strings.TrimRight(cut, " ,.;:") + "…"
	}
	return "“" + t + "”"
}
