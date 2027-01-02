package scheduler

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
	"vapula.dev/vapula/internal/adapters"

	"vapula.dev/vapula/internal/harnesses"
)

// The repo's verify command runs inside the job's worker container, the same
// environment the agent worked in (network, installed dependencies, $HOME).
// A failure goes back into the agent's session as its next prompt; CI and the
// PR are the independent check.

// WorkerContainers starts, runs commands in, and removes a job's worker
// container. dockerContainers is the real one; tests run commands on the host.
type WorkerContainers interface {
	Start(ctx context.Context, spec harnesses.RunSpec) error
	Run(ctx context.Context, name string, argv []string, emit func(harnesses.Event)) (harnesses.ExecResult, error)
	Remove(name string)
	// Running reports whether the container runs; StopRun stops a verify run
	// left behind in it.
	Running(ctx context.Context, name string) bool
	StopRun(name string)
	// StartVerify starts the job's main verify run detached, as run id,
	// with its files in ctlDir; FollowVerify waits for it. The run outlives
	// a vapulad restart (vap-yvf0).
	StartVerify(ctx context.Context, name, ctlDir, id string, argv []string) error
	FollowVerify(ctx context.Context, name, ctlDir, id string, emit func(harnesses.Event)) (harnesses.ExecResult, error)
}

type dockerContainers struct{ bin string }

func (d dockerContainers) Start(ctx context.Context, spec harnesses.RunSpec) error {
	return harnesses.StartWorkerContainer(ctx, d.bin, spec)
}

func (d dockerContainers) Run(ctx context.Context, name string, argv []string, emit func(harnesses.Event)) (harnesses.ExecResult, error) {
	return harnesses.RunInWorker(ctx, d.bin, name, argv, emit)
}

func (d dockerContainers) Remove(name string) { harnesses.RemoveWorkerContainer(d.bin, name) }

func (d dockerContainers) Running(ctx context.Context, name string) bool {
	return harnesses.WorkerRunning(ctx, d.bin, name)
}

func (d dockerContainers) StopRun(name string) { harnesses.StopWorkerRun(d.bin, name) }

func (d dockerContainers) StartVerify(ctx context.Context, name, ctlDir, id string, argv []string) error {
	return harnesses.StartVerifyRun(ctx, d.bin, name, ctlDir, id, argv)
}

func (d dockerContainers) FollowVerify(ctx context.Context, name, ctlDir, id string, emit func(harnesses.Event)) (harnesses.ExecResult, error) {
	return harnesses.FollowVerifyRun(ctx, d.bin, name, ctlDir, id, emit)
}

func (g GitPipelineExecutor) containers() WorkerContainers {
	if g.Containers != nil {
		return g.Containers
	}
	return dockerContainers{bin: "docker"}
}

// verifyState is what the checks of one job found.
type verifyState int

const (
	verifyNotRun     verifyState = iota // no changes yet, or the repo has no verify command
	verifyPassed                        // the last run passed
	verifyFailing                       // the last run failed and no repairs are left
	verifyOOM                           // the verify run was OOM-killed
	verifyIncomplete                    // the verify run could not finish (stopped, or the workspace could not be committed)
)

// verifySession runs the verify command for one job and decides follow-ups.
type verifySession struct {
	g          GitPipelineExecutor
	worker     string
	repoDir    string
	askpass    string
	branch     string
	baseBranch string
	// baseCommand is the verify command the base branch declares. It wins
	// over what the worker's tree says, so the agent cannot weaken it; a repo
	// without one has its command detected from the tree at each check.
	baseCommand []string
	// baseAuthority is the base branch's git_authority, read with
	// baseCommand before the agent changed the tree; the merge obeys it.
	baseAuthority adapters.GitAuthority
	// baseFleet is the base branch's .fleet.json ("" when it has none),
	// read with baseAuthority; the host-side smoke check comes from it
	// (vap-ygek.28).
	baseFleet  string
	maxRepairs int

	repairs int
	// ciRepair starts a CI repair round for the PR (stage_ci.go); nil
	// where the job cannot run one.
	ciRepair func(ctx context.Context, pr adapters.PullRequest, failedSHA string) (ExecutionOutcome, bool)
	// review reviews the PR at headSHA (stage_review.go); false means the
	// PR may go on to merge. nil: no review.
	review func(ctx context.Context, headSHA string) (ExecutionOutcome, bool)
	// integrationBranch is the job's integration branch (jobState), if any.
	integrationBranch string
	// holdForReview says why the PR must not be merged by Vapula although
	// git authority allows it ("" when it may be): a PR the local model
	// wrote waits for a frontier review (local_hold.go). nil: never held.
	holdForReview func() string
	// keepApproval carries a review approval of head from over to head to
	// (merge_style.go); nil: there is no review to keep.
	keepApproval func(from, to string)
	state        verifyState
	lastOutput   string
	// flaky names the tests that failed and then passed when rerun alone.
	flaky []string
	// triedIt is the worker's try-it record (tryit.go), for the PR body.
	triedIt string
	// secrets are the job's own credentials, never published
	// (credentials.go); not saved, set from the job state on each run.
	secrets []string
	// nestedRepos are left out of the PR (nested_repos.go).
	nestedRepos []string
	lastExit    int
	baseChecked bool
	basePasses  bool   // the base branch ran and passed
	baseOutput  string // the base branch's failing output, if it failed
	// envMissing names what the worker lacks when the verify command
	// cannot pass in it, base branch included (verify_env.go).
	envMissing string
	// repoHasCI is the forge's answer whether the base branch has CI, once
	// asked (judgedByCI).
	repoHasCI *bool
	pr        *adapters.PullRequest // the job's PR once it is open

	// onStage, when set, records the job's stage and this session's state
	// (job.json), so a vapulad restart resumes where the job was.
	onStage func(stage string)
	stage   string

	// ctlDir is the job's control directory, where the main verify run
	// keeps its files; pending is that run while it has no result yet, so
	// a restarted vapulad follows it instead of starting it again.
	ctlDir  string
	pending *verifyRun
}

// verifyRun is a main verify run that has not given its result yet.
type verifyRun struct {
	ID      string   `json:"id"`
	Head    string   `json:"head"`
	Command []string `json:"command"`
}

func (v *verifySession) setStage(stage string) {
	v.stage = stage
	if v.onStage != nil {
		v.onStage(stage)
	}
}

func (v *verifySession) snapshot() verifySnapshot {
	return verifySnapshot{
		BaseCommand: v.baseCommand, BaseAuthority: &v.baseAuthority, BaseFleetJSON: &v.baseFleet, Repairs: v.repairs, State: v.state, LastOutput: v.lastOutput, LastExit: v.lastExit, Flaky: v.flaky, TriedIt: v.triedIt, NestedRepos: v.nestedRepos,
		BaseChecked: v.baseChecked, BasePasses: v.basePasses, BaseOutput: v.baseOutput, EnvMissing: v.envMissing, RepoHasCI: v.repoHasCI, PR: v.pr, Pending: v.pending,
	}
}

func (v *verifySession) restore(s verifySnapshot) {
	v.baseCommand, v.repairs, v.state, v.lastOutput, v.lastExit = s.BaseCommand, s.Repairs, s.State, s.LastOutput, s.LastExit
	v.flaky = s.Flaky
	v.triedIt = s.TriedIt
	v.nestedRepos = s.NestedRepos
	v.baseChecked, v.basePasses, v.baseOutput = s.BaseChecked, s.BasePasses, s.BaseOutput
	v.envMissing, v.repoHasCI = s.EnvMissing, s.RepoHasCI
	v.pr = s.PR
	v.pending = s.Pending
	if s.BaseAuthority != nil {
		v.baseAuthority = *s.BaseAuthority
	} else {
		// Saved before the authority was (vap-ygek.26): the job's tree may
		// be edited, so read the base branch's commit instead.
		v.baseAuthority = baseBranchAuthority(v.repoDir, v.baseBranch)
	}
	if s.BaseFleetJSON != nil {
		v.baseFleet = *s.BaseFleetJSON
	} else {
		v.baseFleet = baseBranchFleetJSON(v.repoDir, v.baseBranch)
		if len(v.baseCommand) == 0 {
			// Saved before the base .fleet.json was: no saved command may
			// mean an older layout, so read it from the base branch's
			// .fleet.json (the merge needs it, vap-yk2y.4).
			v.baseCommand = ReadRepoPolicy([]byte(v.baseFleet), func(string) bool { return false }).VerifyCommand
		}
	}
}

func (g GitPipelineExecutor) newVerifySession(worker, repoDir, askpass, branch, baseBranch string, maxRepairs int) *verifySession {
	cmd, _ := detectVerifyCommand(repoDir)
	fleet, _ := os.ReadFile(filepath.Join(repoDir, ".fleet.json"))
	return &verifySession{
		baseFleet: string(fleet),
		g:         g, worker: worker, repoDir: repoDir, askpass: askpass, branch: branch,
		baseBranch: baseBranch, baseCommand: cmd, baseAuthority: loadGitAuthority(repoDir), maxRepairs: maxRepairs,
	}
}

// command is the verify command for the current tree, or nil if it has none.
func (v *verifySession) command() []string {
	if len(v.baseCommand) > 0 {
		return v.baseCommand
	}
	cmd, _ := detectVerifyCommand(v.repoDir)
	return cmd
}

// afterTurn is the harness's end-of-turn hook: with changes on disk it runs
// the verify command and returns a repair prompt while repairs are left.
func (v *verifySession) afterTurn(ctx context.Context, emit func(harnesses.Event)) string {
	hasDirty, hasCommits, _, err := collectChangedFiles(ctx, v.repoDir, v.askpass, v.baseBranch)
	if err != nil || (!hasDirty && !hasCommits) || len(v.command()) == 0 {
		return ""
	}
	if !v.check(ctx, emit) || ctx.Err() != nil {
		return ""
	}
	if v.repairs >= v.maxRepairs {
		v.state = verifyFailing
		return ""
	}
	// The repair and the base comparison count only once done, so a
	// restart during the comparison runs it again without losing a repair.
	if !v.baseChecked {
		v.checkBase(ctx, emit)
		v.baseChecked = true
	}
	if what := v.envBlocker(); what != "" {
		// No repair turn can give the worker what it lacks (vap-i355).
		v.state, v.envMissing = verifyFailing, what
		v.setStage(v.stage)
		return ""
	}
	v.repairs++
	v.setStage(v.stage)
	return v.repairPrompt()
}

// check commits the worker's changes, runs the verify command in the
// container, then removes what the run left in tracked or untracked
// (not ignored) files so build output never lands in the commit. It returns
// true when the run failed and the agent should repair it.
func (v *verifySession) check(ctx context.Context, emit func(harnesses.Event)) bool {
	cmd := v.command()
	v.envMissing = "" // what an earlier run lacked says nothing about this one
	res, err := v.runMain(ctx, cmd, emit)
	if err == errNotCommitted {
		v.state = verifyIncomplete
		return false
	}
	v.cleanTree(ctx)
	if err != nil {
		// A run that did not finish is never a pass: a hung test stopped at
		// the idle limit ends up here.
		v.state, v.lastOutput, v.lastExit = verifyIncomplete, "the verify run did not finish: "+err.Error()+"\n"+res.Output, -1
		return false
	}
	v.lastOutput, v.lastExit = res.Output, res.ExitCode
	switch {
	case res.OOM:
		v.state = verifyOOM
		return false
	case res.ExitCode == 0:
		v.state = verifyPassed
		return false
	}
	if v.rerunFlaky(ctx, emit) {
		v.state = verifyPassed
		return false
	}
	v.state = verifyFailing
	return true
}

var errNotCommitted = errors.New("the workspace could not be committed before verify")

// runMain runs the main verify command, or follows the run of it that a
// previous vapulad started (pending, same commit and command). It commits
// the agent's work first: a restart in the verify stage that cannot follow
// the run checks the branch out clean, which must not lose that work.
func (v *verifySession) runMain(ctx context.Context, cmd []string, emit func(harnesses.Event)) (harnesses.ExecResult, error) {
	if v.ctlDir == "" {
		if !v.commitWIP(ctx) {
			return harnesses.ExecResult{}, errNotCommitted
		}
		defer v.setStage(v.stage)
		v.setStage(stageVerify)
		return v.g.containers().Run(ctx, v.worker, cmd, emit)
	}
	run := v.pending
	if run == nil || run.Head != v.head(ctx) || !slices.Equal(run.Command, cmd) {
		if !v.commitWIP(ctx) {
			return harnesses.ExecResult{}, errNotCommitted
		}
		run = &verifyRun{ID: newRunID(), Head: v.head(ctx), Command: cmd}
		v.pending = run
		prev := v.stage
		v.setStage(stageVerify) // saves the run before it starts
		v.stage = prev
		if err := v.g.containers().StartVerify(ctx, v.worker, v.ctlDir, run.ID, cmd); err != nil {
			v.pending = nil
			v.setStage(prev)
			return harnesses.ExecResult{}, err
		}
	}
	res, err := v.g.containers().FollowVerify(ctx, v.worker, v.ctlDir, run.ID, emit)
	if harnesses.ShuttingDown(ctx) {
		// vapulad is stopping: the run carries on, and the next vapulad
		// follows it from the saved state. Nothing here may change the tree
		// or the saved state, so this goroutine waits for the process to end.
		select {}
	}
	v.pending = nil
	v.setStage(v.stage)
	return res, err
}

// head is the commit the checkout is at.
func (v *verifySession) head(ctx context.Context) string {
	out, _ := runGit(ctx, v.repoDir, v.askpass, "rev-parse", "HEAD")
	return strings.TrimSpace(out)
}

func newRunID() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

// rerunFlaky reruns, once, the tests a failed verify named (flaky.go), and
// reports whether they then passed.
func (v *verifySession) rerunFlaky(ctx context.Context, emit func(harnesses.Event)) bool {
	rerun, tests := flakyRerun(v.commandText(), v.lastOutput)
	if rerun == "" {
		return false
	}
	res, err := v.g.containers().Run(ctx, v.worker, []string{"sh", "-c", rerun}, emit)
	v.cleanTree(ctx)
	if err != nil || res.OOM || res.ExitCode != 0 {
		return false
	}
	v.flaky = tests
	v.lastOutput = fmt.Sprintf("%s\n\nRerun on their own (%s), the failed tests passed: the failure was flaky.\n%s",
		tailText(v.lastOutput, 6000), rerun, tailText(res.Output, 2000))
	return true
}

// checkBase runs the verify command on the base branch in the same container,
// so the repair prompt can say which failures already happen without the
// worker's change. It runs after the first failure, not before the worker
// starts: by then the worker has installed what the command needs.
func (v *verifySession) checkBase(ctx context.Context, emit func(harnesses.Event)) {
	if len(v.baseCommand) == 0 {
		return
	}
	defer v.setStage(v.stage)
	v.setStage(stageVerify)
	if _, err := runGit(ctx, v.repoDir, v.askpass, "checkout", "-q", "--detach", "origin/"+v.baseBranch); err != nil {
		return
	}
	res, err := v.g.containers().Run(ctx, v.worker, v.baseCommand, emit)
	v.cleanTree(ctx)
	_, _ = runGit(context.WithoutCancel(ctx), v.repoDir, v.askpass, "checkout", "-q", v.branch)
	switch {
	case err != nil:
	case res.ExitCode == 0:
		v.basePasses = true
	default:
		v.baseOutput = fmt.Sprintf("exit %d\n%s", res.ExitCode, tailText(res.Output, 4000))
	}
}

func (v *verifySession) commitWIP(ctx context.Context) bool {
	// The job's scratch roots stay out of the commit whatever the repo's
	// .gitignore says (job_scratch.go), and so out of "is there anything to
	// commit": a change that is only scratch must not fail the run.
	if out, err := stageJobChanges(ctx, v.repoDir, v.askpass); err != nil {
		v.lastOutput = "could not commit the workspace before verify: git add: " + out
		return false
	}
	status, _ := statusExcludingJobScratch(ctx, v.repoDir, v.askpass)
	if strings.TrimSpace(status) == "" {
		return true
	}
	if out, err := runGit(ctx, v.repoDir, v.askpass, "commit", "-q", "-m", "vapula: work in progress"); err != nil {
		v.lastOutput = "could not commit the workspace before verify: git commit: " + out
		return false
	}
	return true
}

func (v *verifySession) cleanTree(ctx context.Context) {
	ctx = context.WithoutCancel(ctx)
	_, _ = runGit(ctx, v.repoDir, v.askpass, "checkout", "-q", "--", ".")
	_, _ = runGit(ctx, v.repoDir, v.askpass, "clean", "-q", "-fd")
}

func (v *verifySession) repairPrompt() string {
	var b strings.Builder
	fmt.Fprintf(&b, "The repository's verify command `%s` failed after your changes (exit %d). Its output (last part):\n```\n%s\n```\n",
		v.commandText(), v.lastExit, tailText(v.lastOutput, 12000))
	switch {
	case v.baseOutput != "":
		fmt.Fprintf(&b, "\nThe same command also fails on the base branch `%s` without your changes:\n```\n%s\n```\n"+
			"Failures that also happen there may not be caused by your change. Decide for each failure whether your change is responsible, fix those that are, and say in your final message which failures already existed.\n",
			v.baseBranch, v.baseOutput)
	case v.basePasses:
		fmt.Fprintf(&b, "\nOn the base branch `%s` without your changes the command passes, so these failures come from your change.\n", v.baseBranch)
	}
	if len(v.baseCommand) > 0 {
		b.WriteString("\nThis command comes from the base branch's .fleet.json: changing verify_command on your branch does not change the command that runs, so fix the failures themselves.\n")
	}
	b.WriteString("\nFix the failures and keep the changes minimal. Your earlier changes are committed on the branch; keep working in /workspace.")
	return b.String()
}

func (v *verifySession) commandText() string {
	cmd := v.command()
	if len(cmd) == 3 && cmd[0] == "sh" && cmd[1] == "-c" {
		return cmd[2]
	}
	return strings.Join(cmd, " ")
}

// finalCheck verifies a run that ended without its end-of-turn check (it was
// stopped for inactivity, so no session is left to repair in). A test run
// that prints nothing for idle is stopped too.
func (v *verifySession) finalCheck(ctx context.Context, idle time.Duration) {
	if len(v.command()) == 0 || v.state == verifyIncomplete {
		// An incomplete run was already stopped once; running it again would
		// hang the same way.
		return
	}
	runCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	touch := make(chan struct{}, 1)
	if idle > 0 {
		go func() {
			t := time.NewTimer(idle)
			defer t.Stop()
			for {
				select {
				case <-runCtx.Done():
					return
				case <-touch:
					t.Reset(idle)
				case <-t.C:
					cancel()
					return
				}
			}
		}()
	}
	v.check(runCtx, func(harnesses.Event) {
		select {
		case touch <- struct{}{}:
		default:
		}
	})
}

// canRegenerateArch reports whether the job has a worker container to run
// arc in, and the repository is enrolled with arc.
func (v *verifySession) canRegenerateArch() bool {
	if v.worker == "" {
		return false
	}
	_, err := os.Stat(filepath.Join(v.repoDir, ".arch", "registry.yaml"))
	return err == nil
}

// regenerateArch rewrites arc's generated architecture blocks in the
// worker, from the rebased tree (vap-h959).
func (v *verifySession) regenerateArch(ctx context.Context) error {
	res, err := v.g.containers().Run(ctx, v.worker, []string{"sh", "-c", regenerateArchCommand}, nil)
	if err != nil {
		return err
	}
	if res.ExitCode != 0 {
		return fmt.Errorf("`%s` failed (exit %d): %s", regenerateArchCommand, res.ExitCode, tailText(res.Output, 2000))
	}
	return nil
}

// reverify runs the verify command after a rebase onto the updated base.
func (v *verifySession) reverify(ctx context.Context) error {
	cmd := v.command()
	if len(cmd) == 0 {
		return nil
	}
	res, err := v.g.containers().Run(ctx, v.worker, cmd, nil)
	v.cleanTree(ctx)
	if err != nil {
		return err
	}
	// A run that still lacks only the same tool is judged by CI again.
	what, _ := missingEnv(res.Output)
	if res.ExitCode != 0 && !(v.ciJudges() && what == v.envMissing && res.ExitCode == v.lastExit) {
		return fmt.Errorf("verify failed after rebase (exit %d): %s", res.ExitCode, tailText(res.Output, 2000))
	}
	return nil
}

func tailText(s string, n int) string {
	s = strings.TrimSpace(s)
	if len(s) > n {
		return "…" + s[len(s)-n:]
	}
	return s
}

// shortCommand names a verify command in a one-line summary. The full command
// is in the repository's .fleet.json; a long one would push the output that
// says what failed off the end of a bead or alert.
func shortCommand(cmd string) string {
	cmd = strings.Join(strings.Fields(cmd), " ")
	if r := []rune(cmd); len(r) > 80 {
		return string(r[:79]) + "…"
	}
	return cmd
}

// failureSummary says in one line why the job's PR is marked WIP.
func (v *verifySession) failureSummary() string {
	if v.state == verifyIncomplete {
		return fmt.Sprintf("The verify command `%s` did not finish", shortCommand(v.commandText()))
	}
	if v.envMissing != "" {
		return v.envFailureSummary()
	}
	return fmt.Sprintf("The verify command `%s` still fails after %d repair turns", shortCommand(v.commandText()), v.repairs)
}

// recoverInterruptedRun puts the checkout back after vapulad stopped during a
// verify run: the run is stopped and the branch, with the work-in-progress
// commit made before the run, is checked out clean.
func (v *verifySession) recoverInterruptedRun(ctx context.Context, returnTo string) {
	if returnTo == "" {
		returnTo = stageAgent
	}
	if r := v.pending; r != nil && v.ctlDir != "" && r.Head == v.head(ctx) {
		// The main verify run may still be going: leave it and its tree
		// alone; check follows it (runMain).
		v.setStage(returnTo)
		return
	}
	v.pending = nil
	v.g.containers().StopRun(v.worker)
	_, _ = runGit(ctx, v.repoDir, v.askpass, "checkout", "-q", "-f", v.branch)
	_, _ = runGit(ctx, v.repoDir, v.askpass, "clean", "-q", "-fd")
	v.setStage(returnTo)
}

// baseBranchAuthority is the git_authority in .fleet.json at the job's base
// branch as last fetched (origin/<base>), not in its working tree; none when
// it cannot be read.
func baseBranchAuthority(repoDir, baseBranch string) adapters.GitAuthority {
	raw := baseBranchFleetJSON(repoDir, baseBranch)
	if raw == "" {
		return adapters.GitAuthority{}
	}
	return ReadRepoPolicy([]byte(raw), func(string) bool { return false }).GitAuthority
}

// baseBranchFleetJSON is .fleet.json at origin/<base>, "" when there is none.
func baseBranchFleetJSON(repoDir, baseBranch string) string {
	if baseBranch == "" {
		return ""
	}
	raw, err := runGit(context.Background(), repoDir, "", "show", "refs/remotes/origin/"+baseBranch+":.fleet.json")
	if err != nil {
		return ""
	}
	return raw
}
