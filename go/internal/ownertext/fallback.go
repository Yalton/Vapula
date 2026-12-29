package ownertext

import (
	"regexp"
	"strings"
)

// Kinds of stop, each with its fixed sentences.
const (
	KindNoChange      = "no_change"
	KindConflict      = "conflict"
	KindChecks        = "checks"
	KindReview        = "review"
	KindNoAccess      = "no_access"
	KindCannotStart   = "cannot_start"
	KindProviders     = "providers"
	KindUsageWait     = "usage_wait"
	KindStalled       = "stalled"
	KindOwnerQuestion = "owner_question"
	KindOther         = "other"
)

// Kind is the kind of stop f describes, from its phase and error kind, and
// from the opening words Vapula itself writes when the phase is unknown.
func Kind(f Facts) string {
	phase, detail := f.Phase, strings.ToLower(strings.TrimSpace(f.Detail))
	switch {
	case f.State == "usage-wait" || phase == "usage_wait" || phase == "usage_handover":
		return KindUsageWait
	case f.State == "stalled":
		return KindStalled
	case phase == "no_change_needed" || strings.HasPrefix(detail, "no change made"):
		return KindNoChange
	case phase == "rebase_conflict" || phase == "merge_failed" || phase == "ci_repair_push" ||
		(strings.Contains(detail, "rebase") && strings.Contains(detail, "conflict")):
		return KindConflict
	case phase == "review_changes_requested" || phase == "review_failed":
		return KindReview
	case phase == "verify_failed" || phase == "smoke_failed" || phase == "verify_failed_pr_open" || phase == "ci_failed" ||
		phase == "ci_wait_failed" || strings.HasSuffix(phase, "_repair_failed"):
		return KindChecks
	case strings.HasPrefix(phase, "preflight") || strings.HasPrefix(detail, "vapula did not start this job"):
		return KindNoAccess
	case phase == "env_blocked" || phase == "launch_failed_exhausted" || phase == "worker_oom" ||
		strings.HasPrefix(detail, "harness startup environment error"):
		return KindCannotStart
	case phase == "provider_failed_exhausted" || phase == "usage_limit_exhausted" || phase == "no_frontier_exhausted":
		return KindProviders
	case strings.Contains(detail, "waiting for the owner") || strings.Contains(detail, "owner's yes") || f.ErrorKind == "owner_question":
		return KindOwnerQuestion
	}
	return KindOther
}

// NothingForOwner reports whether f is a stop Vapula moves on from by
// itself, so it stays out of the owner's Inbox: a job waiting for provider
// usage starts again when usage comes back. It is decided from the kind of
// stop, never from a model's words.
func NothingForOwner(f Facts) bool {
	return Kind(f) == KindUsageWait
}

var kindText = map[string][2]string{
	KindNoChange:      {"stopped without changing anything, because the agent decided no change is needed.", "Read its answer under Details, then dismiss it or say what to change."},
	KindConflict:      {"made a change that clashes with newer work on the main branch.", "Have an agent resolve the clash, or dismiss the job if the work is no longer wanted."},
	KindChecks:        {"made a change whose tests or checks do not pass.", "See what failed under Details, then retry it or hand it to an agent."},
	KindReview:        {"made a change the reviewer did not accept after every repair round.", "Read the review under Details and decide whether to merge, fix or drop it."},
	KindNoAccess:      {"was not started, because the worker lacks access the task needs.", "Give it to an agent that has that access, or dismiss it."},
	KindCannotStart:   {"could not start, because Vapula could not set up a worker for it.", "Retry it once the cause under Details is fixed."},
	KindProviders:     {"stopped because every provider failed or was out of usage.", "Retry it later, or check the providers on the settings page."},
	KindUsageWait:     {"is waiting for provider usage and starts again by itself.", "Nothing for you to do."},
	KindStalled:       {"stopped making progress.", "Look under Details, then stop or retry it."},
	KindOwnerQuestion: {"is waiting for your answer before it goes on.", "Read the question under Details and answer it."},
	KindOther:         {"stopped and needs a look.", "Read what the agent reported under Details."},
}

// Fallback is the fixed summary for f's kind of stop: what the job was for,
// what happened, and what to do. It always passes Check.
func Fallback(f Facts) string {
	t := kindText[Kind(f)]
	text := subject(f) + " " + t[0] + " " + t[1]
	if Check(text) != nil {
		text = "This job " + t[0] + " " + t[1]
	}
	return text
}

var (
	// A leading id or label in a title, such as "CIT-609 leg 1:" or "[vap-x]".
	titleLabel = regexp.MustCompile(`^\s*(\[[^\]]*\]\s*|[A-Za-z][A-Za-z0-9]*-[A-Za-z0-9]+(\s+leg\s+\d+)?\s*[:—-]\s*|leg\s+\d+\s*[:—-]\s*)+`)
	maxTitle   = 70
)

// subject names the job for its first sentence: its title in quotes when the
// title reads as plain words, else "This job", with the project's name.
func subject(f Facts) string {
	t := strings.TrimSpace(titleLabel.ReplaceAllString(strings.Join(strings.Fields(f.Title), " "), ""))
	t = strings.TrimRight(t, ".!? ")
	if r := []rune(t); len(r) > maxTitle {
		cut := string(r[:maxTitle])
		if i := strings.LastIndex(cut, " "); i > maxTitle/2 {
			cut = cut[:i]
		}
		t = strings.TrimRight(cut, " ,;:") + "…"
	}
	project := ""
	if _, name, ok := strings.Cut(f.Repo, "/"); ok && name != "" && Check(name) == nil {
		project = " in " + name
	}
	if t == "" || Check(t) != nil {
		return "This job" + project
	}
	return "The job “" + t + "”" + project
}
