package ownertext

import (
	"regexp"
	"strings"
)

// Kinds of stop, each with its fixed sentence.
const (
	KindNoChange = "no_change"
	KindBlocked  = "blocked"
	KindConflict = "conflict"
	KindChecks   = "checks"
	// KindTestSetup: the project's test command needs something Vapula's
	// workers lack, so the tests could not run (scheduler verify_env.go).
	KindTestSetup     = "test_setup"
	KindReview        = "review"
	KindNoAccess      = "no_access"
	KindCannotStart   = "cannot_start"
	KindProviders     = "providers"
	KindUsageWait     = "usage_wait"
	KindStalled       = "stalled"
	KindOwnerQuestion = "owner_question"
	KindOther         = "other"
)

// Cues lead every summary, matching the job's state badge: a stop the
// owner must act on, or one Vapula moves on from by itself.
const (
	CueNeedsYou = "Needs you"
	CueFYI      = "For your information"
)

// stoppedOnBlocker matches an agent's report that it stopped because
// something was missing, not because it found nothing to change. Vapula
// gives both the same phase (no_change_needed), so the report decides.
var stoppedOnBlocker = regexp.MustCompile(`(?i)\bblocked\b|\bblockers?\b|cannot be implemented|can'?t (reach|verify|access|proceed)|cannot (reach|verify|access|proceed)|unreachable|out of reach|\bunauthori[sz]ed\b|\b40[13]\b|login required|no credentials|no (bearer |access )?token|what i need to proceed|until the (operator|owner) says yes`)

// Kind is the kind of stop f describes, from its state, phase and error
// kind, and from the report when the phase alone does not tell.
func Kind(f Facts) string {
	phase, detail := f.Phase, strings.ToLower(report(f.Detail))
	switch {
	case f.State == "usage-wait" || phase == "usage_wait" || phase == "usage_handover":
		return KindUsageWait
	case f.State == "stalled":
		return KindStalled
	case strings.HasPrefix(phase, "preflight") || strings.HasPrefix(detail, "vapula did not start this job"):
		return KindNoAccess
	case phase == "no_change_needed" || strings.HasPrefix(detail, "no change made"):
		if stoppedOnBlocker.MatchString(detail) {
			return KindBlocked
		}
		return KindNoChange
	case phase == "rebase_conflict" || phase == "merge_failed" || phase == "ci_repair_push" ||
		(strings.Contains(detail, "rebase") && strings.Contains(detail, "conflict")):
		return KindConflict
	case phase == "review_changes_requested" || phase == "review_failed":
		return KindReview
	case phase == "verify_failed_pr_open" && strings.HasPrefix(detail, "the verify command needs "):
		return KindTestSetup
	case phase == "verify_failed" || phase == "smoke_failed" || phase == "verify_failed_pr_open" || phase == "ci_failed" ||
		phase == "ci_wait_failed" || strings.HasSuffix(phase, "_repair_failed"):
		return KindChecks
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

// Cue is the label that leads f's summary.
func Cue(f Facts) string {
	if NothingForOwner(f) {
		return CueFYI
	}
	return CueNeedsYou
}

// What a blocked job can be missing, each named as the fixed sentence says
// it. Lacking returns them; notify.StopRoute decides from them who hears.
const (
	LackApproval = "an approval"
	LackLogin    = "a token or login"
	LackHost     = "access to a host or repository"
)

// approvalRE is a report asking for an approval, the owner's yes.
var approvalRE = regexp.MustCompile(`(?i)approv|says yes|go-ahead`)

// What a blocked job can be missing, named from the words of its report.
var missingThings = []struct {
	re   *regexp.Regexp
	name string
}{
	{approvalRE, LackApproval},
	{regexp.MustCompile(`(?i)\btokens?\b|credential|\b401\b|unauthori[sz]ed|login required|bearer|password`), LackLogin},
	{regexp.MustCompile(`(?i)unreachable|out of reach|can'?t reach|cannot reach|could not resolve|does(n'?t| not) resolve|\b403\b|private repo|\bssh\b|port \d+|host`), LackHost},
}

// What decides who hears about a blocked job (notify.StopRouteOf). These are
// stricter than missingThings, which only words the sentence: a report that
// merely mentions a token or a host is no missing grant, and a stop these do
// not match stays with the owner.
var (
	// ownerDecisionRE is a report asking for the owner's yes or decision.
	ownerDecisionRE = regexp.MustCompile(`(?i)approv|says yes|go-ahead|owner'?s? (yes|ok|decision|call|choice|say)|` +
		`(wait(ing)? for|ask|asks|need|needs) the (owner|operator)|(owner|operator) (to|must|should|has to) (decide|choose|confirm|pick)|your (call|decision)`)
	routeLoginRE = regexp.MustCompile(`(?i)\b401\b|\bunauthori[sz]ed\b|login required|no credentials|` +
		`\b(no|missing|without|lacks?|lacking|expired|invalid|revoked|needs?)\s+(an?\s+|the\s+)?(\S+\s+){0,2}?(tokens?|credentials?|login|password|api key)\b`)
	routeHostRE = regexp.MustCompile(`(?i)\bunreachable\b|can'?t reach|cannot reach|could not resolve|does(n'?t| not) resolve|\b403\b|` +
		`private repo|no access to|connection refused|connection timed out|no route to host|permission denied \(publickey`)
)

// Lacking is what f's report says the job lacked (LackApproval, LackLogin,
// LackHost, in that order), for a stop of KindBlocked or KindNoAccess; nil
// for any other kind, or when the report names nothing it plainly lacks.
func Lacking(f Facts) []string {
	if k := Kind(f); k != KindBlocked && k != KindNoAccess {
		return nil
	}
	var names []string
	for _, m := range []struct {
		re   *regexp.Regexp
		name string
	}{{ownerDecisionRE, LackApproval}, {routeLoginRE, LackLogin}, {routeHostRE, LackHost}} {
		if m.re.MatchString(report(f.Detail)) {
			names = append(names, m.name)
		}
	}
	return names
}

// AsksOwner reports whether a report asks for the owner's yes or decision,
// whatever kind of stop it is: such a stop stays with the owner.
func AsksOwner(detail string) bool {
	return ownerDecisionRE.MatchString(report(detail))
}

func lacking(detail string) []string {
	detail = report(detail)
	var names []string
	for _, m := range missingThings {
		if m.re.MatchString(detail) {
			names = append(names, m.name)
		}
	}
	return names
}

// JoinLacking names what a job lacked in one phrase: "a token or login and
// access to a host or repository"; "" for none.
func JoinLacking(names []string) string {
	switch len(names) {
	case 0:
		return ""
	case 1:
		return names[0]
	}
	return strings.Join(names[:len(names)-1], ", ") + " and " + names[len(names)-1]
}

// alreadyDone matches a report that the work was already done before the
// agent began.
var alreadyDone = regexp.MustCompile(`(?i)already (fixed|done|merged|complete|in place|on (the )?main)`)

// onMain matches a report that the fix is already on the main branch.
var onMain = regexp.MustCompile("(?i)already (fixed |merged )?on (the )?\x60?main|already merged")

// missing names what the report says the job lacked, "" when it names none.
func missing(detail string) string {
	return JoinLacking(lacking(detail))
}

// happened is what the fixed sentence says the job did, after its subject.
func happened(f Facts, kind string) string {
	f.Detail = report(f.Detail)
	switch kind {
	case KindNoChange:
		return "changed nothing and the agent says no change is needed, so Vapula stopped it for you to check"
	case KindBlocked:
		lead := "changed nothing"
		if onMain.MatchString(f.Detail) {
			lead = "found the fix already on the main branch but could not confirm it"
		} else if alreadyDone.MatchString(f.Detail) {
			lead = "found the work already done but could not confirm it"
		}
		if m := missing(f.Detail); m != "" {
			return lead + ", because it is missing " + m
		}
		return lead + ", because the agent was blocked"
	case KindNoAccess:
		if m := missing(f.Detail); m != "" {
			return "was not started, because its worker is missing " + m
		}
		return "was not started, because its worker lacks access the task needs"
	case KindConflict:
		return "made a change that clashes with newer work on the main branch"
	case KindChecks:
		return "made a change whose tests or checks fail"
	case KindTestSetup:
		return "could not run the project's tests, because " + testNeed(f.Detail) + "; nothing in the project is broken"
	case KindReview:
		return "made a change the reviewer still rejects after every repair round"
	case KindCannotStart:
		if strings.Contains(strings.ToLower(f.Detail), "already in use by container") {
			return "could not start, because a leftover worker container still holds its name"
		}
		return "could not start, because Vapula could not set up a worker for it"
	case KindProviders:
		return "stopped, because every provider failed or ran out of usage"
	case KindUsageWait:
		return "is waiting for provider usage and will start again by itself"
	case KindStalled:
		return "stopped making progress"
	case KindOwnerQuestion:
		return "is waiting for your answer before it goes on"
	}
	return "stopped before it finished"
}

// action is what the fixed sentence asks the owner to do, in the words of
// the job page's own controls: Retry, Stop, Delete and the reply box.
var action = map[string]string{
	KindNoChange:      "Read its answer under Details; delete the job if it is right, or reply with what to change.",
	KindBlocked:       "Details says what it needs; provide that, then press Retry.",
	KindNoAccess:      "Grant that access and press Retry, or reply with a narrower task.",
	KindConflict:      "Press Retry to redo it, or delete the job if the work is no longer wanted.",
	KindChecks:        "Details shows what failed; press Retry, or reply with what to change.",
	KindTestSetup:     "Ask an agent to change the project's test command so it runs on Vapula's workers.",
	KindReview:        "Details has the review; decide whether to merge, fix or drop the change.",
	KindCannotStart:   "Fix the cause shown under Details, then press Retry.",
	KindProviders:     "Press Retry later, or check the providers on the settings page.",
	KindUsageWait:     "",
	KindStalled:       "Press Stop to end it, or Retry to start it again.",
	KindOwnerQuestion: "Reply with your answer to the question under Details.",
	KindOther:         "Details has the agent's report; press Retry or reply with what to change.",
}

// Fallback is the fixed summary for f's kind of stop, without its cue: what
// happened, and what the owner should do. It always passes Check.
func Fallback(f Facts) string {
	kind := Kind(f)
	what, act := happened(f, kind)+".", action[kind]
	join := func(subj string) string { return strings.TrimSpace(subj + " " + what + " " + act) }
	if text := join(subject(f)); Check(text) == nil {
		return text
	}
	return join("This job")
}

// Outcome is Fallback's first sentence alone: what happened, without what
// the owner should do, for a stop an agent or the job's sender acts on
// instead (vap-wulp). It always passes Check.
func Outcome(f Facts) string {
	what := happened(f, Kind(f)) + "."
	if text := subject(f) + " " + what; Check(text) == nil {
		return text
	}
	return "This job " + what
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

// testNeed says in plain words what the project's test command needs that
// the workers lack, from the verify note (scheduler envFailureSummary).
func testNeed(detail string) string {
	d := strings.ToLower(detail)
	switch {
	case strings.Contains(d, "docker"):
		return "they need Docker, which Vapula's workers do not have"
	case strings.Contains(d, "network access"):
		return "they need the internet, which Vapula's workers cannot reach"
	case strings.Contains(d, "the tool `"):
		if m := toolName.FindStringSubmatch(detail); m != nil {
			return "they need the program " + m[1] + ", which Vapula's workers do not have"
		}
	}
	return "they need something Vapula's workers do not have"
}

var toolName = regexp.MustCompile("the tool `([A-Za-z0-9_.+-]+)`")
