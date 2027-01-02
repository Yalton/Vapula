package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// ciForge is the fake forge with the failing lines of a red commit.
type ciForge struct {
	*fakePublishForge
	excerpt  string
	logReads []string // the commits whose logs were read
	red      map[string]bool
	polled   []string
	onPoll   func(sha string)
}

// CommitStatuses is red for the commits in red and green for any other, when
// red is set; it records the commits polled.
func (f *ciForge) CommitStatuses(ctx context.Context, owner, repo, sha string) ([]adapters.CommitStatus, error) {
	f.polled = append(f.polled, sha)
	if f.onPoll != nil {
		f.onPoll(sha)
	}
	if f.red == nil {
		return f.fakePublishForge.CommitStatuses(ctx, owner, repo, sha)
	}
	if f.red[sha] {
		return checksIn(adapters.CIFailure), nil
	}
	return checksIn(adapters.CISuccess), nil
}

func (f *ciForge) FailedCILogs(_ context.Context, _, _, sha string) (string, string, error) {
	f.logReads = append(f.logReads, sha)
	if f.excerpt == "" {
		return "", "run 4 is not among the repository's recent runs", nil
	}
	return f.excerpt, "", nil
}

// ciDriver plays an agent whose runs are told apart by RunName: each run
// writes files[RunName] (the first run's key is "").
type ciDriver struct {
	files map[string]map[string]string
	runs  []harnesses.RunSpec
}

func (d *ciDriver) Run(ctx context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	d.runs = append(d.runs, spec)
	for name, body := range d.files[spec.RunName] {
		_ = os.MkdirAll(filepath.Dir(filepath.Join(spec.WorkspaceDir, name)), 0o755)
		_ = os.WriteFile(filepath.Join(spec.WorkspaceDir, name), []byte(body), 0o755)
	}
	if spec.AfterTurn != nil {
		spec.AfterTurn(ctx, func(harnesses.Event) {})
	}
	return harnesses.RunResult{Outcome: harnesses.OutcomeCompleted, FinalMessage: "done"}
}

func newCIFixture(t *testing.T, d *ciDriver, states ...adapters.CIState) (*restartFixture, *ciForge) {
	t.Helper()
	return newCIFixtureMerge(t, "agent", d, states...)
}

func newCIFixtureMerge(t *testing.T, merge string, d *ciDriver, states ...adapters.CIState) (*restartFixture, *ciForge) {
	t.Helper()
	return newCIFixtureFleet(t, `{"verify_command": "true", "git_authority": {"merge": "`+merge+`", "default_branch": "main"}}`, d, states...)
}

// newCIFixtureFleet is newCIFixture for a repo with the given .fleet.json.
func newCIFixtureFleet(t *testing.T, fleetJSON string, d *ciDriver, states ...adapters.CIState) (*restartFixture, *ciForge) {
	t.Helper()
	f := newRestartFixtureWithFleet(t, fleetJSON, nil)
	f.g.Driver = d
	f.forge.hasCI = true
	f.forge.ciStates = states
	f.forge.prs = map[int]adapters.PullRequest{7: {State: "open"}}
	cf := &ciForge{fakePublishForge: f.forge, excerpt: "== ci / unit ==\nFAIL TestThing: want 2, got 1"}
	f.g.Forge = cf
	f.g.CIPollInterval = time.Millisecond
	f.g.CIWaitTimeout = 5 * time.Second
	return f, cf
}

func (f *restartFixture) branchLog(t *testing.T) string {
	t.Helper()
	out, _ := exec.Command("git", "-C", filepath.Join(f.forgeRoot, "org", "r.git"), "log", "--format=%s", "vapula/r-1").CombinedOutput()
	return string(out)
}

// CI fails on the PR: an agent round in the same worker is given the failing
// lines, its fix is pushed as one more commit on the PR, and the PR merges
// once CI passes (vap-ygek.3).
func TestCIFailureGetsARepairRoundAndMerges(t *testing.T) {
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}, "ci1": {"fix.txt": "fixed\n"}}}
	f, cf := newCIFixture(t, d, adapters.CIFailure, adapters.CISuccess)
	f.restart(t)

	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want done/merged", got.State, got.Phase, got.ErrorDetail)
	}
	if len(d.runs) != 2 || d.runs[1].RunName != "ci1" {
		t.Fatalf("runs = %d (%+v); want the first run, then round ci1", len(d.runs), d.runs)
	}
	prompt := d.runs[1].Prompt
	for _, want := range []string{"CI failed on pull request #7", "FAIL TestThing: want 2, got 1", "Do the thing", "round 1 of 3"} {
		if !strings.Contains(prompt, want) {
			t.Fatalf("round prompt lacks %q:\n%s", want, prompt)
		}
	}
	if len(cf.logReads) != 1 || cf.logReads[0] == "" {
		t.Fatalf("logs read for %v; want the red commit once", cf.logReads)
	}
	if files := f.publishedFiles(); !strings.Contains(files, "fix.txt") || !strings.Contains(files, "work.txt") {
		t.Fatalf("published files = %q; want the work and the fix", files)
	}
	if log := f.branchLog(t); !strings.HasPrefix(log, "Fix CI on PR #7 (round 1)\n") || strings.Contains(log, "work in progress") {
		t.Fatalf("branch log = %q; want one fix commit over the squashed work", log)
	}
	if len(f.forge.prTitles) != 1 || len(f.forge.mergeReqs) != 1 {
		t.Fatalf("PRs opened %v, merges %d; want one of each", f.forge.prTitles, len(f.forge.mergeReqs))
	}
}

// CI stays red: after the last round the job fails.
// A log that cannot be read still gets a round, told to reproduce locally.
func TestCIRepairRoundsRunOut(t *testing.T) {
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}, "ci1": {"fix.txt": "1\n"}, "ci2": {"fix.txt": "2\n"}}}
	f, cf := newCIFixture(t, d, adapters.CIFailure)
	cf.excerpt = ""
	f.g.MaxCIRepairs = 2
	f.restart(t)

	got := f.state(t)
	if got.State != store.WorkStateFailed || got.Phase != "ci_failed" {
		t.Fatalf("item = %s/%s; want failed/ci_failed", got.State, got.Phase)
	}
	if len(d.runs) != 3 || d.runs[2].RunName != "ci2" {
		t.Fatalf("runs = %d; want the first run and two rounds", len(d.runs))
	}
	if !strings.Contains(d.runs[1].Prompt, "could not read the CI job logs (run 4 is not among") {
		t.Fatalf("round prompt = %q; want the reason and to reproduce locally", d.runs[1].Prompt)
	}
	if len(f.forge.mergeReqs) != 0 {
		t.Fatalf("merges = %d; want none", len(f.forge.mergeReqs))
	}
}

// A round that changes nothing fails the job at once, saying so.
func TestCIRepairRoundThatChangesNothingFails(t *testing.T) {
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}
	f, _ := newCIFixture(t, d, adapters.CIFailure)
	f.restart(t)

	got := f.state(t)
	if got.State != store.WorkStateFailed || !strings.Contains(got.ErrorDetail, "repair round 1 changed nothing") {
		t.Fatalf("item = %s/%s %q; want failed, round 1 changed nothing", got.State, got.Phase, got.ErrorDetail)
	}
	if len(d.runs) != 2 {
		t.Fatalf("runs = %d; want the first run and one round", len(d.runs))
	}
}

// vapulad stops during a round: on start the same round is followed (its run
// name again, not a new round), its fix pushed, and the PR merges.
func TestRestartDuringACIRepairRoundCarriesOnWithIt(t *testing.T) {
	d := &ciDriver{files: map[string]map[string]string{"ci1": {"fix.txt": "fixed\n"}}}
	f, _ := newCIFixture(t, d, adapters.CISuccess)
	_ = os.WriteFile(filepath.Join(f.repo(), "work.txt"), []byte("x\n"), 0o644)
	f.commitWIP(t)
	head, _ := hostGitCommand(f.repo(), "rev-parse", "HEAD").Output()
	if out, err := hostGitCommand(f.repo(), "push", "-q", "-u", "origin", "vapula/r-1").CombinedOutput(); err != nil {
		t.Fatalf("push: %s", out)
	}
	f.js.Stage = stageCIRepair
	f.js.CIRounds, f.js.CIFailedSHA, f.js.CIPrompt = 1, strings.TrimSpace(string(head)), "fix CI"
	f.js.Verify.State = verifyPassed
	f.js.Verify.PR = &adapters.PullRequest{Number: 7, URL: "https://forge.example/pulls/7"}
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}
	f.restart(t)

	if len(d.runs) != 1 || d.runs[0].RunName != "ci1" || d.runs[0].Prompt != "fix CI" {
		t.Fatalf("runs = %+v; want round ci1 followed again", d.runs)
	}
	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want done/merged", got.State, got.Phase, got.ErrorDetail)
	}
	if !strings.Contains(f.publishedFiles(), "fix.txt") {
		t.Fatalf("published files = %q; want the fix", f.publishedFiles())
	}
}

// The forge still names the red commit as the PR's head right after the
// round's push: CI is polled, and the merge made, on the pushed fix.
func TestCIRepairPollsThePushedCommitNotTheStalePRHead(t *testing.T) {
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}, "ci1": {"fix.txt": "fixed\n"}}}
	f, cf := newCIFixture(t, d)
	cf.red = map[string]bool{}
	// The first poll's commit is red, and the PR keeps naming it.
	first := true
	cf.onPoll = func(sha string) {
		if first {
			first = false
			cf.red[sha] = true
			f.forge.prs[7] = adapters.PullRequest{State: "open", HeadSHA: sha}
		}
	}
	f.restart(t)

	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want done/merged", got.State, got.Phase, got.ErrorDetail)
	}
	fix, _ := exec.Command("git", "-C", filepath.Join(f.forgeRoot, "org", "r.git"), "rev-parse", "vapula/r-1").Output()
	want := strings.TrimSpace(string(fix))
	if len(cf.polled) != 2 || cf.polled[1] != want {
		t.Fatalf("polled %v; want the red commit, then the pushed fix %s", cf.polled, want)
	}
	if len(f.forge.mergeReqs) != 1 || f.forge.mergeReqs[0].HeadSHA != want {
		t.Fatalf("merges %+v; want one, of %s", f.forge.mergeReqs, want)
	}
	if len(d.runs) != 2 {
		t.Fatalf("runs = %d; want the first run and one round", len(d.runs))
	}
}

// vapulad stops after the round's agent finished but before the push: on
// start the agent is not run again, and its work is pushed and merged.
func TestRestartAfterTheRoundsAgentFinishedDoesNotRunItAgain(t *testing.T) {
	d := &ciDriver{}
	f, _ := newCIFixture(t, d, adapters.CISuccess)
	_ = os.WriteFile(filepath.Join(f.repo(), "work.txt"), []byte("x\n"), 0o644)
	f.commitWIP(t)
	head, _ := hostGitCommand(f.repo(), "rev-parse", "HEAD").Output()
	if out, err := hostGitCommand(f.repo(), "push", "-q", "-u", "origin", "vapula/r-1").CombinedOutput(); err != nil {
		t.Fatalf("push: %s", out)
	}
	_ = os.WriteFile(filepath.Join(f.repo(), "fix.txt"), []byte("fixed\n"), 0o644)
	f.js.Stage = stageCIRepair
	f.js.CIRounds, f.js.CIFailedSHA, f.js.CIPrompt = 1, strings.TrimSpace(string(head)), "fix CI"
	f.js.CIResult = &harnesses.RunResult{Outcome: harnesses.OutcomeCompleted}
	f.js.Verify.State = verifyPassed
	f.js.Verify.PR = &adapters.PullRequest{Number: 7, URL: "https://forge.example/pulls/7"}
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}
	f.restart(t)

	if len(d.runs) != 0 {
		t.Fatalf("runs = %+v; want the finished round not run again", d.runs)
	}
	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want done/merged", got.State, got.Phase, got.ErrorDetail)
	}
	if !strings.Contains(f.publishedFiles(), "fix.txt") {
		t.Fatalf("published files = %q; want the fix", f.publishedFiles())
	}
}

// A PR left for the owner to merge gets the same repair rounds: the owner is
// handed it once CI passes, and Vapula never merges it (vap-ygek.21).
func TestOwnerMergePRWithRedCIIsRepairedBeforeTheHandOver(t *testing.T) {
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}, "ci1": {"fix.txt": "fixed\n"}}}
	f, _ := newCIFixtureMerge(t, "owner", d, adapters.CIFailure, adapters.CISuccess)
	f.restart(t)

	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != store.PhasePROpened {
		t.Fatalf("item = %s/%s %s; want done/pr_opened", got.State, got.Phase, got.ErrorDetail)
	}
	if len(d.runs) != 2 || d.runs[1].RunName != "ci1" {
		t.Fatalf("runs = %d; want the first run, then round ci1", len(d.runs))
	}
	if files := f.publishedFiles(); !strings.Contains(files, "fix.txt") {
		t.Fatalf("published files = %q; want the fix on the PR", files)
	}
	if len(f.forge.mergeReqs) != 0 {
		t.Fatalf("merges %d; the owner merges this PR", len(f.forge.mergeReqs))
	}
}

// When the rounds run out, the owner gets the PR with the failing lines.
func TestOwnerMergePRStillRedGoesToTheOwnerWithTheFailure(t *testing.T) {
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}, "ci1": {"fix.txt": "1\n"}}}
	f, _ := newCIFixtureMerge(t, "owner", d, adapters.CIFailure)
	f.g.MaxCIRepairs = 1
	f.restart(t)

	got := f.state(t)
	if got.State != store.WorkStateNeedsOwner || got.Phase != "ci_failed" ||
		!strings.Contains(got.ErrorDetail, "FAIL TestThing: want 2, got 1") || !strings.Contains(got.ErrorDetail, "PR #7") {
		t.Fatalf("item = %s/%s %q; want needs_owner/ci_failed with the failing lines", got.State, got.Phase, got.ErrorDetail)
	}
	if len(f.forge.mergeReqs) != 0 {
		t.Fatalf("merges %d; want none", len(f.forge.mergeReqs))
	}
}
