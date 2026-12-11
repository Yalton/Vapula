package scheduler

import (
	"context"
	"errors"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

// PhaseForgeUnavailable requeues a job the forge was down for; the scheduler
// caps these requeues like model_unavailable ones.
const PhaseForgeUnavailable = "forge_unavailable"

// DefaultForgeRetryWindow is how long a starting job retries a forge that is
// down before it is requeued.
const DefaultForgeRetryWindow = 2 * time.Minute

// DefaultPublishRetryWindow is how long a job whose work is done retries
// pushing it and opening its PR while the forge is down. Requeuing then
// would throw the work away, so it waits longer than a starting job.
const DefaultPublishRetryWindow = 15 * time.Minute

// forgeRetryPause is the first pause between retries; it doubles up to 30s.
var forgeRetryPause = 5 * time.Second

func (g GitPipelineExecutor) startRetryWindow() time.Duration {
	if g.ForgeRetryWindow == 0 {
		return DefaultForgeRetryWindow
	}
	return g.ForgeRetryWindow
}

func (g GitPipelineExecutor) publishRetryWindow() time.Duration {
	if g.ForgeRetryWindow < 0 {
		return g.ForgeRetryWindow
	}
	return DefaultPublishRetryWindow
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

// forgeDown reports whether err is the forge or the network failing for a
// while, as opposed to a request the forge rejected.
func forgeDown(err error) bool {
	var ge *gitError
	if errors.As(err, &ge) {
		return isTransientGitNetError(ge.out)
	}
	return adapters.IsTransient(err)
}

// retryWhileForgeDown runs op until it succeeds, fails for a reason other
// than the forge being down, window runs out, or ctx ends. A negative
// window runs op once.
func retryWhileForgeDown(ctx context.Context, window time.Duration, op func() error) error {
	deadline := time.Now().Add(window)
	pause := forgeRetryPause
	for {
		err := op()
		if err == nil || !forgeDown(err) || time.Now().Add(pause).After(deadline) {
			return err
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
