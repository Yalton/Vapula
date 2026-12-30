package providercheck

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

// idleTimeout ends a turn that says nothing, early enough that a retry and
// the old build still fit in Deadline.
const idleTimeout = 3 * time.Minute

// Runner runs author turns the way a job does: the pipeline's driver, routing,
// worker container and broker grant.
type Runner struct {
	Driver harnesses.Driver
	Broker harnesses.BrokerAdminClient
	// Image is the worker image under check.
	Image string
	// Dir holds the throwaway workspaces.
	Dir string
	// Models is the configured model per provider. There is no fallback.
	Models map[string]string
	// AgyAuthDir is the Antigravity sign-in; each turn gets a copy, so a
	// broken program cannot damage the live one.
	AgyAuthDir string
}

// agyFiles are what agy needs of its home to be signed in: every form of
// the token a version of agy has written, never its history or caches.
var agyFiles = []string{
	"antigravity-cli/antigravity-oauth-token*",
	"antigravity-cli/installation_id",
	"antigravity-cli/settings.json",
}

// Turn asks provider to write one file and checks that it did.
func (r Runner) Turn(ctx context.Context, provider string) Turn {
	model := r.Models[provider]
	nonce := make([]byte, 6)
	_, _ = rand.Read(nonce)
	id := hex.EncodeToString(nonce)
	name := "vapula-worker-providercheck-" + provider + "-" + id // a name the broker takes
	dir := filepath.Join(r.Dir, name)
	repo := filepath.Join(dir, "repo")
	failed := func(outcome harnesses.RunOutcome, err error) Turn {
		return Turn{Outcome: outcome, Detail: err.Error(), Model: model}
	}
	if model == "" {
		return failed(harnesses.OutcomeFailed, errors.New("no model is configured for this provider"))
	}
	if err := os.MkdirAll(repo, 0o700); err != nil {
		return failed("", err)
	}
	defer os.RemoveAll(dir)
	if out, err := exec.CommandContext(ctx, "git", "init", "-q", repo).CombinedOutput(); err != nil {
		return failed("", fmt.Errorf("git init: %v: %s", err, out))
	}
	eng := harnesses.AgentEngine{Runtime: "opencode", Provider: Local, Model: model}
	switch provider {
	case "claude":
		eng.Runtime, eng.Provider = "claude-code", provider
	case "codex":
		eng.Provider = provider
	case "antigravity":
		eng.Runtime, eng.Provider = provider, provider
	}
	runtime, _, model := harnesses.ResolveRuntime(eng, model, r.Broker.Available())
	spec := harnesses.RunSpec{
		WorkerName: name, Runtime: runtime, Model: model, Image: r.Image,
		WorkspaceDir: repo, ControlDir: filepath.Join(dir, "ctl"),
		Prompt: "Create the file provider-check.txt in the current directory holding exactly the text ok-" + id +
			". Do nothing else, then stop.",
		IdleTimeout: idleTimeout, Env: map[string]string{},
	}
	if provider == "antigravity" {
		auth := filepath.Join(dir, "gemini")
		if err := copyFiles(r.AgyAuthDir, auth, agyFiles); err != nil {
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
	var reported tokens
	res := r.Driver.Run(ctx, spec, func(ev harnesses.Event) { reported.add(ev.Text) })
	t := Turn{Outcome: res.Outcome, Detail: tail(res.ErrorDetail), Model: model, Seconds: int(res.Duration.Seconds())}
	if usage, err := r.Broker.Usage(name); err == nil && usage != nil {
		t.InputTokens, t.OutputTokens = usage.InputTokens, usage.OutputTokens
	} else {
		t.InputTokens, t.OutputTokens = reported.input, reported.output
	}
	if res.Outcome == harnesses.OutcomeCompleted {
		got, err := os.ReadFile(filepath.Join(repo, "provider-check.txt"))
		t.OK = err == nil && strings.Contains(string(got), "ok-"+id)
		if !t.OK {
			t.Outcome, t.Detail = harnesses.OutcomeFailed, "the turn ended without writing the file: "+tail(res.FinalMessage)
		}
	}
	return t
}

// tokens is the usage a program writes into its own output, for a provider
// the broker does not meter (Antigravity).
type tokens struct{ input, output int64 }

func (t *tokens) add(line string) {
	type usage struct {
		Input  int64 `json:"input_tokens"`
		Output int64 `json:"output_tokens"`
	}
	var msg struct {
		Usage  *usage `json:"usage"`
		Result struct {
			Usage *usage `json:"usage"`
		} `json:"result"`
	}
	// A "result" that is a string fails to decode after Usage was read.
	_ = json.Unmarshal([]byte(line), &msg)
	for _, u := range []*usage{msg.Usage, msg.Result.Usage} {
		if u != nil {
			t.input, t.output = max(t.input, u.Input), max(t.output, u.Output)
		}
	}
}

func tail(s string) string {
	s = strings.TrimSpace(s)
	if len(s) > 600 {
		s = s[len(s)-600:]
	}
	return strings.ToValidUTF8(s, "")
}

// copyFiles copies the files under from that match patterns into to.
func copyFiles(from, to string, patterns []string) error {
	if from == "" {
		return errors.New("no sign-in on this host")
	}
	var matches []string
	for _, pattern := range patterns {
		found, err := filepath.Glob(filepath.Join(from, pattern))
		if err != nil {
			return err
		}
		matches = append(matches, found...)
	}
	if err := os.MkdirAll(to, 0o700); err != nil {
		return err
	}
	for _, match := range matches {
		data, err := os.ReadFile(match)
		if err != nil {
			return err
		}
		name, err := filepath.Rel(from, match)
		if err != nil {
			return err
		}
		path := filepath.Join(to, name)
		if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
			return err
		}
		if err := os.WriteFile(path, data, 0o600); err != nil {
			return err
		}
	}
	return nil
}
