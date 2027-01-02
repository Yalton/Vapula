package providercheck

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"vapula.dev/vapula/internal/broker"
	"vapula.dev/vapula/internal/harnesses"
)

// idleTimeout ends a turn that says nothing, early enough that two retries
// and the old build still fit in Deadline.
const idleTimeout = 2 * time.Minute

// Runner runs author turns the way a job does: the pipeline's driver, routing,
// worker container and broker grant.
type Runner struct {
	Driver harnesses.Driver
	Broker harnesses.BrokerAdminClient
	// Image is the worker image under check.
	Image string
	// Dir holds the throwaway workspaces.
	Dir string
	// AgyAuthDir is the Antigravity sign-in; each turn gets a copy, so a
	// broken program cannot damage the live one.
	AgyAuthDir string
}

// agyFiles are what agy needs of its home to be signed in: every form of
// the token a version of agy has written, never its history or caches.
var agyFiles = []string{"antigravity-oauth-token*", "installation_id", "settings.json"}

// SignedIn drops providers with no sign-in on this installation (vap-pgsc9).
func (r Runner) SignedIn(providers []string) []string {
	var statuses map[string]harnesses.BrokerProviderStatus
	if r.Broker.Available() && (slices.Contains(providers, "claude") || slices.Contains(providers, "codex")) {
		statuses, _ = r.Broker.Status()
	}
	return slices.DeleteFunc(slices.Clone(providers), func(p string) bool {
		switch p {
		case "claude", "codex":
			return !r.Broker.Available() || (statuses != nil && statuses[p].State == "needs-login")
		case "antigravity":
			m, _ := filepath.Glob(filepath.Join(r.AgyAuthDir, "antigravity-cli", "antigravity-oauth-token*"))
			return r.AgyAuthDir == "" || len(m) == 0
		}
		return false
	})
}

// Turn asks the target's model, "provider/model", to write one file and
// checks that it did. There is no fallback.
func (r Runner) Turn(ctx context.Context, target string) Turn {
	provider, model, _ := strings.Cut(target, "/")
	nonce := make([]byte, 6)
	_, _ = rand.Read(nonce)
	id := hex.EncodeToString(nonce)
	name := "vapula-worker-providercheck-" + provider + "-" + id // a name the broker takes
	dir := filepath.Join(r.Dir, name)
	repo := filepath.Join(dir, "repo")
	failed := func(outcome harnesses.RunOutcome, err error) Turn {
		return Turn{Outcome: outcome, Detail: err.Error(), Model: model}
	}
	if err := os.MkdirAll(repo, 0o700); err != nil {
		return failed("", err)
	}
	defer os.RemoveAll(dir)
	if out, err := exec.CommandContext(ctx, "git", "init", "-q", repo).CombinedOutput(); err != nil {
		return failed("", fmt.Errorf("git init: %v: %s", err, out))
	}
	// The routing a job on an agent that picks its provider goes through.
	runtime, got, model := harnesses.ResolveRuntime(harnesses.AgentEngine{Provider: "frontier",
		Order: []string{provider}, Models: map[string]string{provider: model}}, model, r.Broker.Available())
	if got != provider {
		return failed(harnesses.OutcomeStartupEnvError, fmt.Errorf("the routing gave %s instead of %s", got, provider))
	}
	spec := harnesses.RunSpec{
		WorkerName: name, Runtime: runtime, Model: model, Image: r.Image,
		WorkspaceDir: repo, ControlDir: filepath.Join(dir, "ctl"),
		Prompt: "Create the file provider-check.txt in the current directory holding exactly the text ok-" + id +
			". Do nothing else, then stop.",
		IdleTimeout: idleTimeout, Env: map[string]string{},
	}
	if provider == "antigravity" {
		auth := filepath.Join(dir, "gemini")
		if err := copyAgySignIn(r.AgyAuthDir, auth); err != nil {
			return failed("", fmt.Errorf("copy the Antigravity sign-in: %w", err))
		}
		spec.Env[harnesses.AgyAuthEnv] = auth
	}
	if provider == "claude" || provider == "codex" {
		token, err := r.Broker.Register(name, provider, int(Deadline/time.Second))
		if err != nil {
			return failed(harnesses.OutcomeStartupEnvError, fmt.Errorf("broker grant: %w", err))
		}
		spec.BrokerURL, spec.BrokerToken = r.Broker.BrokerURL, token
		defer r.Broker.Revoke(name)
	}
	defer harnesses.RemoveWorkerContainer("docker", name)
	res := r.Driver.Run(ctx, spec, func(harnesses.Event) {})
	t := Turn{Outcome: res.Outcome, Detail: tail(res.ErrorDetail), Model: model, Seconds: int(res.Duration.Seconds())}
	if res.Outcome == harnesses.OutcomeCompleted {
		got, err := os.ReadFile(filepath.Join(repo, "provider-check.txt"))
		t.OK = err == nil && strings.Contains(string(got), "ok-"+id)
		if !t.OK {
			t.Outcome, t.Detail = harnesses.OutcomeFailed, "the turn ended without writing the file: "+tail(res.FinalMessage)
		}
	}
	return t
}

// tail is the end of s with tokens removed, redacted before the cut so that
// no token loses the start that marks it.
func tail(s string) string {
	s = strings.TrimSpace(broker.Redact(s))
	if len(s) > 600 {
		s = s[len(s)-600:]
	}
	return strings.ToValidUTF8(s, "")
}

// CreditReader reads the Google AI credit balance through image.
type CreditReader func(ctx context.Context, image string) (float64, error)

// NoPaidCredits is nil when an Antigravity turn cannot cost money: the balance
// reads 0, as jobs require (vap-j235). The images are tried in order until one
// can read it, since the program under check may be the one that cannot.
func NoPaidCredits(ctx context.Context, read CreditReader, images ...string) error {
	var err error
	for _, image := range images {
		var balance float64
		if balance, err = read(ctx, image); err == nil {
			if balance != 0 {
				return fmt.Errorf("the account has %g paid AI credits", balance)
			}
			return nil
		}
	}
	if errors.Is(err, harnesses.ErrAgyNotSignedIn) {
		return fmt.Errorf("%w: %s", harnesses.ErrAgyNotSignedIn, tail(err.Error()))
	}
	return fmt.Errorf("the AI credit balance could not be read: %s", tail(fmt.Sprint(err)))
}

// ReadCredits reads the balance with a copy of the sign-in.
func (r Runner) ReadCredits(ctx context.Context, image string) (float64, error) {
	auth, err := os.MkdirTemp("", "providercheck-credits-")
	if err != nil {
		return 0, err
	}
	defer os.RemoveAll(auth)
	if err := copyAgySignIn(r.AgyAuthDir, auth); err != nil {
		return 0, err
	}
	return harnesses.ReadAgyCredits(ctx, "docker", image, auth)
}

// copyAgySignIn copies what agy needs to be signed in from its home at from.
func copyAgySignIn(from, to string) error {
	const cli = "antigravity-cli"
	if err := os.MkdirAll(filepath.Join(to, cli), 0o700); err != nil {
		return err
	}
	for _, pattern := range agyFiles {
		matches, err := filepath.Glob(filepath.Join(from, cli, pattern))
		if err != nil {
			return err
		}
		for _, match := range matches {
			data, err := os.ReadFile(match)
			if err != nil {
				return err
			}
			if err := os.WriteFile(filepath.Join(to, cli, filepath.Base(match)), data, 0o600); err != nil {
				return err
			}
		}
	}
	return nil
}
