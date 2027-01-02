package providercheck

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/broker"
	"vapula.dev/vapula/internal/harnesses"
)

// Deadline bounds a whole check, retries and the old build included.
const Deadline = 10 * time.Minute

// Verdict is what a check found out about one provider.
type Verdict string

const (
	// Passed: the new build ran the turn.
	Passed Verdict = "passed"
	// OutOfUsage: the provider refused for its usage limit; not checked.
	OutOfUsage Verdict = "out_of_usage"
	// Broken: the new build failed twice and the old build passed.
	Broken Verdict = "broken_by_this_build"
	// Environment: the old build fails too, so the fault is not the change's.
	Environment Verdict = "fails_on_old_build_too"
	// Inconclusive: nothing to compare with, or the deadline passed.
	Inconclusive Verdict = "inconclusive"
)

// Turn is how one author turn ended.
type Turn struct {
	OK      bool                 `json:"ok"`
	Outcome harnesses.RunOutcome `json:"outcome"`
	Detail  string               `json:"detail,omitempty"`
	Model   string               `json:"model,omitempty"`
	Seconds int                  `json:"seconds"`
}

// Result is one provider's verdict and the turns it took.
type Result struct {
	Provider string  `json:"provider"`
	Verdict  Verdict `json:"verdict"`
	Detail   string  `json:"detail,omitempty"`
	Turns    []Turn  `json:"turns"`
}

// RunFunc runs one author turn on a provider.
type RunFunc func(ctx context.Context, provider string) Turn

// Compare checks targets ("provider/model") at once. A failed turn is
// retried once; a second failure is compared with old, which is nil when
// there is no build to compare with. When old passes, the new build gets one
// more turn, so a provider that came back in between blocks nothing.
func Compare(ctx context.Context, providers []string, run, old RunFunc) []Result {
	results := make([]Result, len(providers))
	var wg sync.WaitGroup
	for i, p := range providers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			results[i] = one(ctx, p, run, old)
		}()
	}
	wg.Wait()
	return results
}

func one(ctx context.Context, provider string, run, old RunFunc) Result {
	r := Result{Provider: provider}
	for range 2 {
		t := safely(ctx, provider, run)
		r.Turns = append(r.Turns, t)
		switch {
		case t.OK:
			r.Verdict = Passed
			return r
		case t.Outcome == harnesses.OutcomeUsageLimit:
			r.Verdict, r.Detail = OutOfUsage, t.Detail
			return r
		}
		r.Detail = fmt.Sprintf("%s: %s", t.Outcome, t.Detail)
		if ctx.Err() != nil {
			r.Verdict = Inconclusive
			return r
		}
	}
	if old == nil {
		r.Verdict = Inconclusive
		return r
	}
	t := safely(ctx, provider, old)
	switch {
	case ctx.Err() != nil || t.Outcome == "":
		r.Verdict = Inconclusive
	case t.OK:
		again := safely(ctx, provider, run)
		r.Turns = append(r.Turns, again)
		switch {
		case again.OK:
			r.Verdict = Passed
		case again.Outcome == harnesses.OutcomeUsageLimit:
			r.Verdict = OutOfUsage
		case ctx.Err() != nil:
			r.Verdict = Inconclusive
		default:
			r.Verdict = Broken
		}
	case t.Outcome == harnesses.OutcomeUsageLimit:
		r.Verdict = OutOfUsage
	default:
		r.Verdict = Environment
	}
	return r
}

// safely turns a panic in the run code into a failed turn: it is the new
// build's fault, not a reason for the check itself to die.
func safely(ctx context.Context, provider string, run RunFunc) (t Turn) {
	defer func() {
		if p := recover(); p != nil {
			t = Turn{Outcome: harnesses.OutcomeFailed, Detail: fmt.Sprint("panic: ", p)}
		}
		// Every turn's text ends up in the deploy log and in a bead.
		t.Detail = broker.Redact(t.Detail)
	}()
	return run(ctx, provider)
}

// Blocks reports whether the results keep the old build live.
func Blocks(results []Result) bool {
	return slices.ContainsFunc(results, func(r Result) bool { return r.Verdict == Broken })
}

// Incomplete reports whether any provider was not really checked (out of usage,
// failed on both builds, or inconclusive), so the next deploy tries again.
func Incomplete(results []Result) bool {
	return slices.ContainsFunc(results, func(r Result) bool { return r.Verdict != Passed && r.Verdict != Broken })
}

// Faults names what an agent has to look at, or "" when nothing.
func Faults(results []Result) string {
	var lines []string
	for _, r := range results {
		switch r.Verdict {
		case Broken, Environment, Inconclusive:
			lines = append(lines, fmt.Sprintf("%s %s: %s", r.Provider, r.Verdict, r.Detail))
		}
	}
	return strings.Join(lines, "\n")
}
