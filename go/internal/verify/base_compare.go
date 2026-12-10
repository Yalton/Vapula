package verify

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"regexp"
	"strings"
	"sync"
)

// baseRun is the remembered result of verifying a base commit.
type baseRun struct {
	outcome Outcome
	failed  map[string]bool // failing test IDs
}

// baseRuns caches base-commit results per repo, commit and verify command for
// the life of the process: a base commit's result never changes, and every
// candidate on that base needs it.
var baseRuns sync.Map

// compareWithBase reruns the verify command on the candidate's base commit
// and separates failures the candidate introduced from ones the base already
// has. Only pre-existing failures: the candidate passes, with a note. A base
// that cannot be checked leaves the candidate's result unchanged.
func (v Verifier) compareWithBase(ctx context.Context, cand Candidate, res Result) Result {
	sha, err := gitOutput(ctx, cand.WorkspaceDir, "rev-parse", "--verify", cand.BaseRef+"^{commit}")
	if err != nil {
		return res
	}
	key := cand.Repo + "@" + sha + "\x00" + strings.Join(cand.VerifyCommand, "\x00")
	var base baseRun
	if cached, ok := baseRuns.Load(key); ok {
		base = cached.(baseRun)
	} else {
		dir, err := os.MkdirTemp("", "vapula-verify-base-")
		if err != nil {
			return res
		}
		defer os.RemoveAll(dir)
		if err := exportTree(ctx, cand.WorkspaceDir, sha, dir); err != nil {
			return res
		}
		baseCand := cand
		baseCand.WorkspaceDir = dir
		baseCand.RunID = cand.RunID + "-base"
		baseCand.BaseRef = ""
		bres := v.verifyDir(ctx, baseCand, false)
		if bres.Outcome == OutcomeTimeout || bres.Outcome == OutcomeEnvError {
			return res // not a trustworthy comparison; do not cache
		}
		base = baseRun{outcome: bres.Outcome, failed: testIDSet(bres.Output)}
		baseRuns.Store(key, base)
	}
	if base.outcome != OutcomeCodeFail {
		return res // base is green: every failure is the candidate's
	}
	short := sha
	if len(short) > 10 {
		short = short[:10]
	}
	candFailed := FailedTests(res.Output)
	if len(candFailed) == 0 || len(base.failed) == 0 {
		res.Detail += fmt.Sprintf(" (verify also fails on the base branch at %s)", short)
		return res
	}
	var fresh, preexisting []string
	for _, line := range candFailed {
		if base.failed[testID(line)] {
			preexisting = append(preexisting, testID(line))
		} else {
			fresh = append(fresh, line)
		}
	}
	if len(fresh) == 0 {
		return Result{
			Outcome: OutcomePass,
			Detail: clipList(fmt.Sprintf("only tests that already fail on the base branch at %s failed: ", short),
				preexisting),
			Output:  res.Output,
			EnvHash: res.EnvHash,
		}
	}
	res.Detail = clipList("tests failed: new failures: ", fresh)
	if len(preexisting) > 0 {
		note := clipList(fmt.Sprintf("These tests already fail on the base branch at %s and are not caused by this change: ", short), preexisting)
		res.Detail += "; " + note
		res.Output = note + "\n\n" + res.Output
	}
	return res
}

var (
	reIDPytest = regexp.MustCompile(`^(?:FAILED|ERROR) (\S+)`)
	reIDGo     = regexp.MustCompile(`^--- FAIL: (\S+)`)
	reIDDotnet = regexp.MustCompile(`^Failed (\S+) \[`)
	reDuration = regexp.MustCompile(`\s*[\[(]?\d+(\.\d+)?\s*m?s[\])]?\s*$`)
)

// testID reduces a failing-test line to a stable test identifier, dropping
// messages and durations that differ between runs.
func testID(line string) string {
	t := strings.TrimSpace(line)
	for _, re := range []*regexp.Regexp{reIDPytest, reIDGo, reIDDotnet} {
		if m := re.FindStringSubmatch(t); m != nil {
			return m[1]
		}
	}
	return strings.TrimSpace(reDuration.ReplaceAllString(t, ""))
}

func testIDSet(output string) map[string]bool {
	set := map[string]bool{}
	for _, line := range FailedTests(output) {
		set[testID(line)] = true
	}
	return set
}

func clipList(prefix string, items []string) string {
	if len(items) > 8 {
		items = append(items[:8:8], fmt.Sprintf("and %d more", len(items)-8))
	}
	s := prefix + strings.Join(items, "; ")
	if len(s) > 800 {
		s = s[:800] + "…"
	}
	return s
}

func gitOutput(ctx context.Context, dir string, args ...string) (string, error) {
	cmd := exec.CommandContext(ctx, "git", args...)
	cmd.Dir = dir
	out, err := cmd.Output()
	return strings.TrimSpace(string(out)), err
}

// exportTree writes the files of commit sha (no .git) into dir.
func exportTree(ctx context.Context, repoDir, sha, dir string) error {
	archive := exec.CommandContext(ctx, "git", "archive", "--format=tar", sha)
	archive.Dir = repoDir
	untar := exec.CommandContext(ctx, "tar", "-x", "-C", dir)
	pipe, err := archive.StdoutPipe()
	if err != nil {
		return err
	}
	untar.Stdin = pipe
	if err := untar.Start(); err != nil {
		return err
	}
	if err := archive.Run(); err != nil {
		_ = untar.Wait()
		return err
	}
	return untar.Wait()
}
