package bench

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"strings"
)

// Git runs git commands for a benchmark checkout. Env is added to the
// process environment (e.g. GIT_ASKPASS for a private forge).
type Git struct {
	Env []string
}

func (g Git) run(ctx context.Context, dir string, args ...string) error {
	cmd := exec.CommandContext(ctx, "git", args...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), g.Env...)
	cmd.Env = append(cmd.Env, "GIT_TERMINAL_PROMPT=0")
	if out, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("git %s: %w: %s", strings.Join(args, " "), err, strings.TrimSpace(string(out)))
	}
	return nil
}

// CheckoutPinned makes dir a checkout of exactly sha from remoteURL, with
// no remote left behind: the agent working in it can neither push nor fetch
// the later history that holds the accepted fix.
func (g Git) CheckoutPinned(ctx context.Context, remoteURL, sha, dir string) error {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	steps := [][]string{
		{"init", "-q"},
		{"fetch", "-q", "--depth", "1", remoteURL, sha},
		{"checkout", "-q", "--detach", "FETCH_HEAD"},
	}
	for _, args := range steps {
		if err := g.run(ctx, dir, args...); err != nil {
			return err
		}
	}
	return nil
}

// OverlayFiles replaces files in dir with their content at sha. It is how
// the accepted tests are applied over a result before the success check.
func (g Git) OverlayFiles(ctx context.Context, remoteURL, sha, dir string, files []string) error {
	if err := g.run(ctx, dir, "fetch", "-q", "--depth", "1", remoteURL, sha); err != nil {
		return err
	}
	args := append([]string{"checkout", "-q", "FETCH_HEAD", "--"}, files...)
	return g.run(ctx, dir, args...)
}

// Runner runs a shell command in dir and returns its exit code and output.
// A non-nil error means the command could not be run at all.
type Runner func(ctx context.Context, dir, command string) (exitCode int, output string, err error)

// ShellRunner runs commands with sh -c on this host.
func ShellRunner(ctx context.Context, dir, command string) (int, string, error) {
	cmd := exec.CommandContext(ctx, "sh", "-c", command)
	cmd.Dir = dir
	out, err := cmd.CombinedOutput()
	if exitErr, ok := err.(*exec.ExitError); ok {
		return exitErr.ExitCode(), string(out), nil
	}
	if err != nil {
		return -1, string(out), err
	}
	return 0, string(out), nil
}

// CheckResult says whether a task is a fair test: its fail_to_pass tests
// fail at the base commit and pass at the reference fix, and its
// pass_to_pass tests pass at the base.
type CheckResult struct {
	FailsAtBase       bool
	PassesAtReference bool
	PassToPassAtBase  bool
	// Output holds the test output of any step that went the wrong way.
	Output string
}

// OK reports whether the task can be used.
func (r CheckResult) OK() bool { return r.FailsAtBase && r.PassesAtReference && r.PassToPassAtBase }

// CheckTask checks a task against its own commits, in two fresh checkouts
// under workDir.
func CheckTask(ctx context.Context, g Git, run Runner, remoteURL string, t Task, workDir string) (CheckResult, error) {
	var res CheckResult
	var notes []string
	base := workDir + "/base"
	if err := g.CheckoutPinned(ctx, remoteURL, t.BaseSHA, base); err != nil {
		return res, err
	}
	if err := g.OverlayFiles(ctx, remoteURL, t.ReferenceSHA, base, t.TestFiles); err != nil {
		return res, err
	}
	code, out, err := run(ctx, base, t.TestRun(t.FailToPass))
	if err != nil {
		return res, err
	}
	res.FailsAtBase = code != 0
	if !res.FailsAtBase {
		notes = append(notes, "fail_to_pass passed at base_sha:\n"+out)
	}
	res.PassToPassAtBase = true
	if len(t.PassToPass) > 0 {
		code, out, err = run(ctx, base, t.TestRun(t.PassToPass))
		if err != nil {
			return res, err
		}
		res.PassToPassAtBase = code == 0
		if !res.PassToPassAtBase {
			notes = append(notes, "pass_to_pass failed at base_sha:\n"+out)
		}
	}
	ref := workDir + "/reference"
	if err := g.CheckoutPinned(ctx, remoteURL, t.ReferenceSHA, ref); err != nil {
		return res, err
	}
	code, out, err = run(ctx, ref, t.TestRun(t.FailToPass))
	if err != nil {
		return res, err
	}
	res.PassesAtReference = code == 0
	if !res.PassesAtReference {
		notes = append(notes, "fail_to_pass failed at reference_sha:\n"+out)
	}
	res.Output = strings.Join(notes, "\n")
	return res, nil
}
