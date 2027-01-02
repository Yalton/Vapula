package scheduler

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"slices"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/store"
)

// PhaseForgeUnavailable requeues a job the forge was down for; the scheduler
// caps these requeues like model_unavailable ones.
const PhaseForgeUnavailable = "forge_unavailable"

// forgeRetryPause is the first pause between retries; it doubles up to 30s.
var forgeRetryPause = 5 * time.Second

func (g GitPipelineExecutor) startRetryWindow() time.Duration {
	if g.ForgeRetryWindow == 0 {
		return config.DefaultLimits().ForgeRetryWindow
	}
	return g.ForgeRetryWindow
}

// publishRetryWindow is how long a job whose work is done retries pushing it
// and opening its PR while the forge is down. Requeuing then would throw the
// work away, so it waits longer than a starting job. A negative
// ForgeRetryWindow turns both retries off.

func (g GitPipelineExecutor) publishRetryWindow() time.Duration {
	if g.ForgeRetryWindow < 0 {
		return g.ForgeRetryWindow
	}
	if g.PublishRetryWindow > 0 {
		return g.PublishRetryWindow
	}
	return config.DefaultLimits().PublishRetryWindow
}

// gitError is a failed git command and its output.
type gitError struct{ out string }

func (e *gitError) Error() string { return e.out }

// gitOp turns runGit's result into an error that forgeDown can classify.
func gitOp(out string, err error) error {
	if err == nil {
		return nil
	}
	if out == "" {
		out = err.Error()
	}
	return &gitError{out: out}
}

// gitToForge runs a git command that talks to the forge, waiting out a forge
// that is down.
func (g GitPipelineExecutor) gitToForge(ctx context.Context, repoDir, askpass string, args ...string) (out string, err error) {
	_ = retryWhileForgeDown(ctx, g.startRetryWindow(), func() error {
		out, err = runGit(ctx, repoDir, askpass, args...)
		return gitOp(out, err)
	})
	return out, err
}

// takeUpBranch is checkoutItemBranch, waiting out a forge that is down. Its
// error says so to forgeDown.
func (g GitPipelineExecutor) takeUpBranch(ctx context.Context, item *store.WorkItem, repoDir, askpass, branch, baseBranch string) (continued bool, out string, err error) {
	err = retryWhileForgeDown(ctx, g.startRetryWindow(), func() (e error) {
		continued, out, e = checkoutItemBranch(ctx, item, repoDir, askpass, branch, baseBranch)
		return gitOp(out, e)
	})
	return continued, out, err
}

// forgeDown reports whether err is the forge or the network failing for a
// while, as opposed to a request the forge rejected.
func forgeDown(err error) bool {
	var ge *gitError
	if errors.As(err, &ge) {
		return isTransientGitNetError(ge.out) || forgeAway(err)
	}
	return adapters.IsTransient(err)
}

// forgeAway reports whether err says nothing answered for the forge: no
// connection, or a proxy saying the forge behind it is not there. A forge that
// answers and fails (500, 429, a broken transfer) is down but not away.
func forgeAway(err error) bool {
	var ge *gitError
	if errors.As(err, &ge) {
		lower := strings.ToLower(ge.out)
		return slices.ContainsFunc(awayGitErrors, func(needle string) bool { return strings.Contains(lower, needle) })
	}
	var se *adapters.StatusError
	if errors.As(err, &se) {
		return se.Code >= http.StatusBadGateway && se.Code <= http.StatusGatewayTimeout || se.Code >= 520 && se.Code <= 524
	}
	return unanswered(err)
}

// unanswered reports whether a request got no answer at all: a timeout, or a
// connection that could not be made or broke. A certificate or an address the
// client cannot use is not one: waiting does not repair it.
func unanswered(err error) bool {
	if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
		return true
	}
	var op *net.OpError
	if errors.As(err, &op) && (op.Op == "dial" || op.Op == "read" || op.Op == "write") {
		return true
	}
	var ne net.Error
	return errors.As(err, &ne) && ne.Timeout()
}

var awayGitErrors = []string{
	"gnutls_handshake",
	"tls connection was non-properly terminated",
	"connection reset by peer",
	"connection refused",
	"connection timed out",
	"operation timed out",
	"failed to connect",
	"could not resolve host",
	"no route to host",
	"network is unreachable",
	"the requested url returned error: 502",
	"the requested url returned error: 503",
	"the requested url returned error: 504",
	"the requested url returned error: 520",
	"the requested url returned error: 521",
	"the requested url returned error: 522",
	"the requested url returned error: 523",
	"the requested url returned error: 524",
}

// forgeAwayFaultAfter is how long a job waits for a forge that is away before
// it says so, and forgeAwayTitle names the one fault every waiting job files
// into (the fault bead of a title is filed once, repeats are notes).
var forgeAwayFaultAfter = 30 * time.Minute

const forgeAwayTitle = "Vapula cannot reach the code forge, and jobs are waiting for it"

type forgeAwayReportKey struct{}

// withForgeAwayReport gives the jobs run under ctx the way to report a forge
// that stays away.
func withForgeAwayReport(ctx context.Context, report func(context.Context, AgentFault) error) context.Context {
	if report == nil {
		return ctx
	}
	return context.WithValue(ctx, forgeAwayReportKey{}, report)
}

// forgeWait is one call's wait for a forge that is away.
type forgeWait struct {
	since    time.Time
	reported bool
}

type forgeWaitEndsKey struct{}

// withForgeWaitEnding makes the retries under ctx end with their window even
// while the forge is away: for a step that no stop reaches and whose failure
// loses nothing.
func withForgeWaitEnding(ctx context.Context) context.Context {
	return context.WithValue(ctx, forgeWaitEndsKey{}, true)
}

// note records that the forge did not answer with err and, once it has been
// away for forgeAwayFaultAfter, files the outage's fault.
func (w *forgeWait) note(ctx context.Context, err error) {
	if w.since.IsZero() {
		w.since = time.Now()
	}
	report, ok := ctx.Value(forgeAwayReportKey{}).(func(context.Context, AgentFault) error)
	if !ok || w.reported || time.Since(w.since) < forgeAwayFaultAfter {
		return
	}
	f := AgentFault{Title: forgeAwayTitle, Phase: PhaseForgeUnavailable,
		Detail: "Jobs wait where they are and go on when the forge answers. Last answer: " + tailText(err.Error(), 500)}
	if ferr := report(ctx, f); ferr != nil {
		fmt.Printf("vapulad forge outage fault not filed err=%v\n", ferr)
		return // the next try files it
	}
	w.reported = true
}

// retryWhileForgeDown runs op until it succeeds, fails for a reason other
// than the forge being down, ctx ends, or window runs out. The window is for
// a forge that answers and fails: while the forge is away it does not run, so
// the caller waits where it is, unless ctx is from withForgeWaitEnding. A
// negative window runs op once.
func retryWhileForgeDown(ctx context.Context, window time.Duration, op func() error) error {
	deadline := time.Now().Add(window)
	pause := forgeRetryPause
	var wait forgeWait
	for {
		err := op()
		if err == nil || !forgeDown(err) || window < 0 {
			return err
		}
		if forgeAway(err) && ctx.Value(forgeWaitEndsKey{}) == nil {
			wait.note(ctx, err)
			deadline = time.Now().Add(window)
		} else {
			wait.since = time.Time{}
			if time.Now().Add(pause).After(deadline) {
				return err
			}
		}
		select {
		case <-ctx.Done():
			return err
		case <-time.After(pause):
		}
		pause = min(2*pause, 30*time.Second)
	}
}

func isTransientGitNetError(out string) bool {
	lower := strings.ToLower(out)
	for _, needle := range []string{
		"gnutls_handshake",
		"tls connection was non-properly terminated",
		"connection reset by peer",
		"connection refused",
		"connection timed out",
		"operation timed out",
		"failed to connect",
		"unexpected eof",
		"early eof",
		"could not resolve host",
		"the requested url returned error: 500",
		"the requested url returned error: 502",
		"the requested url returned error: 503",
		"the requested url returned error: 504",
		"the requested url returned error: 429",
	} {
		if strings.Contains(lower, needle) {
			return true
		}
	}
	return false
}
