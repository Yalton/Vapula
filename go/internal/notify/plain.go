package notify

import (
	"strings"

	"vapula.dev/vapula/internal/store"
)

// Plain page text (vap-i6ch). A page is read on a phone by the owner, who
// must understand it without opening anything: it says what happened, what
// that means for the work and what to do, in that order, as whole
// sentences. It carries no bead or job ids, no phase codes and no raw error
// text; those stay in the job and in the feed post. Only the job's title
// may be shortened, and it is shortened at a word, never mid-sentence.

// maxPageTitle bounds the job title quoted in a page.
const maxPageTitle = 80

// plain is one page's three sentences.
type plain struct{ happened, means, do string }

func (p plain) text() string {
	return p.happened + "\n" + p.means + "\n" + p.do
}

// AgentPhases are needs_owner phases that are Vapula's own trouble, not an
// owner decision: they never page. The scheduler files a bead for an agent
// instead (scheduler.FaultFiler), and the feed still posts them.
var AgentPhases = map[string]bool{"review_failed": true}

// pageText is the title and message of a job's page.
func pageText(e JobEnd) (title, message string) {
	job := quoted(e.Title)
	repo := e.Repo
	if _, name, ok := strings.Cut(repo, "/"); ok && name != "" {
		repo = name
	}
	if e.FinalState == store.WorkStateFailed {
		return "Vapula: a priority-1 job failed in " + repo, plain{
			happened: "The priority-1 job " + job + " failed.",
			means:    "Vapula does not try it again by itself.",
			do:       "Open the job to read why, then retry it or change the bead.",
		}.text()
	}
	return "Vapula: " + repo + " needs you", ownerText(e.Phase, job).text()
}

// ownerText is what a needs_owner phase means for the owner. Families of
// phases share one text; an unknown phase gets the general one.
func ownerText(phase, job string) plain {
	switch {
	case phase == "review_changes_requested":
		return plain{"The reviewer still asks for changes to " + job + " after every repair round.",
			"Its pull request stays open and is not merged.",
			"Read the review on the pull request, then fix, merge or close it."}
	case phase == "review_failed":
		return plain{"The review of " + job + " could not finish.",
			"Its pull request stays open and is not merged until a review passes.",
			"Nothing for now: an agent is looking into why the review failed."}
	case phase == "forge_unavailable_exhausted":
		return plain{"Vapula could not reach the code forge for a while.",
			"Jobs that push code or open pull requests wait.",
			"Check that the forge is up. The jobs go on once it answers."}
	case phase == "model_unavailable_exhausted":
		return plain{"The local model server kept failing.",
			"Jobs on the local model wait.",
			"Check that the model server is running."}
	case phase == "broker_refused_exhausted":
		return plain{"The sign-in service kept refusing jobs.",
			"Jobs on the providers it signs in wait.",
			"Open Settings, then Providers, to see which provider needs a new sign-in."}
	case phase == "usage_limit_exhausted" || phase == "no_frontier_exhausted":
		return plain{"Every provider " + job + " may use is out of usage or signed out.",
			"The job waits.",
			"Open Settings, then Providers, to see each provider's state."}
	case phase == "provider_failed_exhausted":
		return plain{"Every provider " + job + " may use failed.",
			"The job waits.",
			"Open the job to read each provider's reason."}
	case phase == "launch_failed_exhausted":
		return plain{"Vapula could not start a worker for " + job + ", several times in a row.",
			"The job waits, and others may fail to start the same way.",
			"Open the job to read the error."}
	case phase == "credential_check":
		return plain{job + " did not start: a credential it needs is missing or refused.",
			"The job waits until the credential works.",
			"Open the job to see which credential."}
	case phase == "env_blocked" || phase == "integration_branch":
		return plain{job + " could not start: Vapula is missing something it needs to run it.",
			"The job waits.",
			"Open the job to see what is missing."}
	case phase == "worker_oom":
		return plain{job + " ran out of memory.",
			"The job stopped; its work so far is kept.",
			"Open the job, then give it more memory or split the work."}
	case phase == "tamper_check":
		return plain{job + " changed files it must not change.",
			"Its work is held back and not published.",
			"Open the job to look at the change."}
	case phase == "verify_failed":
		return plain{"The tests for " + job + " do not pass.",
			"The job stopped before opening a pull request; its work so far is kept.",
			"Open the job to read the failing test."}
	case phase == "smoke_failed" || phase == "verify_failed_pr_open" || phase == "ci_failed" ||
		phase == "ci_wait_failed" || strings.HasSuffix(phase, "_repair_failed"):
		return plain{"The checks on " + job + " do not pass.",
			"Its pull request stays open and is not merged.",
			"Open the pull request to see the failing check."}
	case phase == "merge_failed" || phase == "rebase_conflict" || phase == "ci_repair_push" || phase == "pr_check":
		return plain{"Vapula could not update or merge the pull request for " + job + ".",
			"The pull request stays open.",
			"Open the pull request and merge or fix it by hand."}
	case phase == "pr_closed":
		return plain{"The pull request for " + job + " was closed.",
			"The job stopped.",
			"Reopen the pull request, or close the job's bead."}
	}
	return plain{job + " stopped and needs you.",
		"The job waits until you act.",
		"Open the job to read what happened."}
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
