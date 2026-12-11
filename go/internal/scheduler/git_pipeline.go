package scheduler

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/store"
	"vapula.dev/vapula/internal/verify"
)

// GitPipelineExecutor executes a WorkItem end-to-end:
// clone -> branch -> worker container (agent turns, verify, repairs) -> commit/push -> Forge PR.
type GitPipelineExecutor struct {
	ForgeURL     string
	ForgeToken   string
	GitHubToken  string
	WorkerImage  string
	DefaultModel string
	CoordURL     string
	BrokerURL    string
	ResolveAgent func(agentID string) harnesses.AgentEngine
	Driver       harnesses.Driver
	// Containers runs the job's worker container; nil means docker.
	Containers WorkerContainers
	// SmokeExecutor runs the per-repo worker smoke check.
	SmokeExecutor  runner.Executor
	Forge          adapters.Forge
	Store          *store.Store
	OnPublish      func(threadID string, payload any)
	MaxRepairs     int
	CIPollInterval time.Duration
	CIWaitTimeout  time.Duration
	// ForgeRetryWindow is how long a job retries a forge that is down before
	// it is requeued (config.DefaultLimits() when zero; negative: no retry,
	// here or when publishing).
	ForgeRetryWindow time.Duration
	// PublishRetryWindow is the same once only publishing remains (default
	// when zero).
	PublishRetryWindow time.Duration
	// MaxRebases is how many times a PR is rebased after a merge conflict
	// (default when zero).
	MaxRebases int
	// IdleTimeout stops a worker with no activity for this long when its
	// agent sets no idle_minutes; nil means the default, 0 never stops.
	IdleTimeout *time.Duration
	// JobsDir holds one directory per job (see job_state.go); a job keeps
	// it across vapulad restarts.
	JobsDir string
}

// ExecuteWorkItem runs the full git + container + verify + PR pipeline for item.
func (g GitPipelineExecutor) ExecuteWorkItem(ctx context.Context, item *store.WorkItem) ExecutionOutcome {
	target, err := adapters.ParseRepoTarget(item.Repo, g.ForgeURL, g.ForgeToken, g.GitHubToken)
	if err != nil {
		return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "bad_repo", ErrorKind: "config", ErrorDetail: err.Error()})
	}
	if g.Forge == nil || (!target.IsGitHub && g.ForgeURL == "") {
		return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: "forge URL not configured"})
	}
	if target.IsGitHub && target.GitToken == "" {
		return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: "GITHUB_TOKEN not configured"})
	}
	forgeOwner, repoName := target.ForgeOwner(), target.Name

	var js *jobState
	if isResume(ctx) {
		js = g.reattachable(ctx, item)
	}
	dir, err := g.jobDir(item)
	if err != nil {
		return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: err.Error()})
	}
	if js == nil {
		var out ExecutionOutcome
		var ok bool
		if js, out, ok = g.startJob(ctx, item, target, forgeOwner, repoName, dir); !ok {
			_ = os.RemoveAll(dir)
			return g.finish(ctx, item, out)
		}
	}
	// The container, the job directory and the broker grant stay until the
	// scheduler has recorded the outcome (Cleanup): a vapulad restart before
	// then finds them, with the outcome saved, and runs nothing again.
	var out ExecutionOutcome
	if js.Stage == stageFinished && js.Outcome != nil {
		out = g.finish(ctx, item, *js.Outcome)
	} else {
		out = g.finish(ctx, item, g.runJob(ctx, item, js, dir, target))
		saved := out
		js.Stage, js.Outcome = stageFinished, &saved
		_ = js.save(dir)
	}
	out.Cleanup = func() {
		revokeGrant(js)
		g.containers().Remove(js.WorkerName)
		_ = os.RemoveAll(dir)
	}
	return out
}

// startJob clones the repo into a fresh job directory, starts the job's
// worker container and saves the job's state.
func (g GitPipelineExecutor) startJob(ctx context.Context, item *store.WorkItem, target adapters.RepoTarget,
	forgeOwner, repoName, dir string) (*jobState, ExecutionOutcome, bool) {
	envBlocked := func(detail string) (*jobState, ExecutionOutcome, bool) {
		return nil, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: detail}, false
	}
	prompt, title, threadID := parseItemPrompt(item)
	threadID = g.ensureBeadThread(ctx, item, title, prompt, threadID)
	g.updateThread(ctx, threadID, "running", "", 0, "")

	_ = os.RemoveAll(dir)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return envBlocked(err.Error())
	}
	askpass, err := writeAskPass(dir, target.GitUser, target.GitToken)
	if err != nil {
		return envBlocked(err.Error())
	}
	var repoMeta adapters.RepoMeta
	err = retryWhileForgeDown(ctx, g.startRetryWindow(), func() (e error) {
		repoMeta, e = g.Forge.GetRepo(ctx, forgeOwner, repoName)
		return e
	})
	if forgeDown(err) {
		return nil, ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseForgeUnavailable, ErrorKind: "forge_unavailable", ErrorDetail: "get repo: " + err.Error()}, false
	}
	if err != nil {
		return envBlocked("get repo: " + err.Error())
	}
	baseBranch := repoMeta.DefaultBranch
	if baseBranch == "" {
		baseBranch = "main"
	}
	repoDir := filepath.Join(dir, "repo")
	err = retryWhileForgeDown(ctx, g.startRetryWindow(), func() error {
		_ = os.RemoveAll(repoDir) // a clone cut off half way
		return gitOp(runGit(ctx, dir, askpass, "clone", "--depth", "1", "--branch", baseBranch, target.CloneURL, repoDir))
	})
	if forgeDown(err) {
		return nil, ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseForgeUnavailable, ErrorKind: "forge_unavailable", ErrorDetail: "git clone failed: " + err.Error()}, false
	}
	if err != nil {
		return envBlocked("git clone failed: " + err.Error())
	}
	branch := BranchName(item.ExternalID)
	if out, err := runGit(ctx, repoDir, askpass, "checkout", "-b", branch); err != nil {
		return envBlocked("git checkout failed: " + out)
	}
	_, _ = runGit(ctx, repoDir, askpass, "config", "user.name", "Vapula Bot")
	_, _ = runGit(ctx, repoDir, askpass, "config", "user.email", "vapula@localhost")

	image := g.WorkerImage
	if image == "" {
		image = "fleet-worker:latest"
	}
	rtCfg, cleanupGrant, err := g.prepareAgentRuntime(ctx, item, image, repoDir, threadID)
	if err != nil {
		return envBlocked(err.Error())
	}
	js := &jobState{
		Layout: jobStateLayout, WorkerName: rtCfg.workerName, RunTag: fmt.Sprintf("r%d", time.Now().Unix()),
		Branch: branch, BaseBranch: baseBranch, ForgeOwner: forgeOwner, RepoName: repoName,
		ThreadID: threadID, Title: title, Prompt: prompt, Engine: rtCfg.eng,
		Runtime: rtCfg.runtimeName, Provider: rtCfg.provName, Model: rtCfg.modelName,
		BrokerURL: rtCfg.brokerURL, BrokerToken: rtCfg.brokerToken, Env: rtCfg.workerEnv, IdleTimeout: rtCfg.idleTimeout,
	}
	spec := js.runSpec(dir)
	spec.Image = image
	// One container per job: the agent, its repair turns and the verify
	// command all run in it.
	if err := g.containers().Start(ctx, spec); err != nil {
		cleanupGrant()
		return nil, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "worker_failed", ErrorKind: string(harnesses.OutcomeStartupEnvError), ErrorDetail: err.Error()}, false
	}
	if err := js.save(dir); err != nil {
		cleanupGrant()
		g.containers().Remove(js.WorkerName)
		return envBlocked("save job state: " + err.Error())
	}
	return js, ExecutionOutcome{}, true
}

// runSpec is the harness spec for the job's agent.
func (js *jobState) runSpec(dir string) harnesses.RunSpec {
	return harnesses.RunSpec{
		WorkerName:   js.WorkerName,
		Runtime:      js.Runtime,
		Model:        js.Model,
		WorkspaceDir: filepath.Join(dir, "repo"),
		ControlDir:   filepath.Join(dir, "ctl"),
		Prompt:       js.Prompt,
		BrokerURL:    js.BrokerURL,
		BrokerToken:  js.BrokerToken,
		Env:          js.Env,
		IdleTimeout:  js.IdleTimeout,
	}
}

// revokeGrant ends the job's broker grant, if it has one.
func revokeGrant(js *jobState) {
	if js.BrokerToken != "" {
		harnesses.DefaultBrokerAdminClient("").Revoke(js.WorkerName)
	}
}

// runJob runs (or continues) the agent with verify after each turn, then
// publishes the result.
func (g GitPipelineExecutor) runJob(ctx context.Context, item *store.WorkItem, js *jobState, dir string, target adapters.RepoTarget) ExecutionOutcome {
	repoDir := filepath.Join(dir, "repo")
	askpass, err := writeAskPass(dir, target.GitUser, target.GitToken)
	if err != nil {
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: err.Error()}
	}
	threadID := js.ThreadID
	g.updateThread(ctx, threadID, "running", "", 0, "")
	stopPresence := g.startWorkerPresence(ctx, threadID, js.Engine, js.Runtime, js.Provider, js.Model, item)
	defer stopPresence()

	maxRepairs := g.MaxRepairs
	if maxRepairs <= 0 {
		maxRepairs = config.DefaultLimits().MaxRepairs
	}
	vs := g.newVerifySession(js.WorkerName, repoDir, askpass, js.Branch, js.BaseBranch, maxRepairs)
	if js.Stage != "" {
		vs.restore(js.Verify)
	} else {
		js.Stage = stageAgent
	}
	vs.onStage = func(stage string) {
		if stage == stageVerify && js.Stage != stageVerify {
			js.VerifyFrom = js.Stage
		}
		js.Stage, js.Verify = stage, vs.snapshot()
		_ = js.save(dir)
	}
	if js.Stage != "" && js.Stage != stageAgent {
		// vapulad's own git may have been killed mid-command; the agent is
		// not working at these stages, so no lock is held legitimately.
		_ = os.Remove(filepath.Join(repoDir, ".git", "index.lock"))
	}
	if js.Stage == stageVerify {
		vs.recoverInterruptedRun(ctx, js.VerifyFrom)
	}
	vs.setStage(js.Stage)
	switch {
	case js.Stage == stagePublish:
		return g.publishWork(ctx, item, vs, repoDir, askpass, js.ForgeOwner, js.RepoName, js.Branch, js.BaseBranch, js.Title, threadID)
	case js.Stage == stageAgentDone && js.AgentResult != nil:
		// The agent finished before the restart; only the checks remain.
		return g.checkAndPublish(ctx, item, js, vs, repoDir, askpass, *js.AgentResult)
	}

	runSpec := js.runSpec(dir)
	runSpec.AfterTurn = func(turnCtx context.Context, emit func(harnesses.Event)) string {
		next := vs.afterTurn(turnCtx, emit)
		if next != "" {
			g.recordPromptEvent(ctx, threadID, js.RunTag, vs.repairs, next)
		}
		return next
	}
	g.recordPromptEvent(ctx, threadID, js.RunTag, 0, js.Prompt)
	hRes := g.Driver.Run(ctx, runSpec, func(ev harnesses.Event) {
		g.recordWorkerEvent(ctx, threadID, js.RunTag, ev)
	})
	js.AgentResult = &hRes
	vs.setStage(stageAgentDone)
	return g.checkAndPublish(ctx, item, js, vs, repoDir, askpass, hRes)
}

// checkAndPublish collects what the agent's run left, checks it once more if
// needed, and publishes it.
func (g GitPipelineExecutor) checkAndPublish(ctx context.Context, item *store.WorkItem, js *jobState, vs *verifySession,
	repoDir, askpass string, hRes harnesses.RunResult) ExecutionOutcome {
	if stopped(ctx) {
		return stoppedOutcome(ExecutionOutcome{})
	}
	// An idle stop still has the worker's changes on disk: collect and
	// verify them like a completed run.
	stoppedByLimit := hRes.Outcome == harnesses.OutcomeIdleTimeout
	if hRes.Outcome != harnesses.OutcomeCompleted && !stoppedByLimit {
		return workerFailureOutcome(hRes)
	}

	hasDirty, hasCommits, _, gerr := collectChangedFiles(ctx, repoDir, askpass, js.BaseBranch)
	if gerr != nil {
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "git", ErrorDetail: gerr.Error()}
	}
	if !hasDirty && !hasCommits {
		if stoppedByLimit {
			return workerFailureOutcome(hRes)
		}
		return noChangesOutcome(repoDir, js.Prompt, item.Repo)
	}
	if stoppedByLimit || vs.state == verifyNotRun {
		vs.finalCheck(ctx, js.IdleTimeout)
	}
	if vs.state == verifyOOM {
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "worker_oom", ErrorKind: string(harnesses.OutcomeOOM),
			ErrorDetail: "the verify command was killed at the worker container's " + harnesses.WorkerMemoryLimit + " memory limit"}
	}
	vs.setStage(stagePublish)
	return g.publishWork(ctx, item, vs, repoDir, askpass, js.ForgeOwner, js.RepoName, js.Branch, js.BaseBranch, js.Title, js.ThreadID)
}

// publishWork squashes the job's work into one commit, pushes its branch and
// opens the PR: through the normal CI and merge path when verify passed, or
// as an unmergeable WIP PR for the owner when it still fails.
func (g GitPipelineExecutor) publishWork(ctx context.Context, item *store.WorkItem, vs *verifySession,
	repoDir, askpass, forgeOwner, repoName, branch, baseBranch, title, threadID string) ExecutionOutcome {
	if stopped(ctx) {
		return stoppedOutcome(ExecutionOutcome{})
	}
	if vs.pr != nil {
		// A restart after the PR was opened: carry on from that PR.
		pr, out, settled := g.resumeOpenedPR(ctx, *vs.pr, forgeOwner, repoName)
		if settled {
			return out
		}
		return g.afterPROpened(ctx, item, vs, repoDir, askpass, forgeOwner, repoName, branch, baseBranch, threadID, pr)
	}
	// The verify turns left work-in-progress commits; publish one commit.
	if out, err := runGit(ctx, repoDir, askpass, "reset", "-q", "--soft", "origin/"+baseBranch); err != nil {
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "git_commit", ErrorKind: "git", ErrorDetail: out}
	}
	if st, _ := runGit(ctx, repoDir, askpass, "status", "--porcelain"); strings.TrimSpace(st) == "" {
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "no_changes", ErrorDetail: "the worker's changes cancel out against the base branch"}
	}
	commitMsg := fmt.Sprintf("%s (%s)", title, item.ExternalID)
	if phase, errKind, detail := commitAndPushBranch(ctx, repoDir, askpass, branch, commitMsg, true, g.publishRetryWindow()); phase != "" {
		state := store.WorkStateFailed
		if errKind == "env_error" {
			state = store.WorkStateNeedsOwner
		}
		return ExecutionOutcome{FinalState: state, Phase: phase, ErrorKind: errKind, ErrorDetail: detail}
	}

	failing := vs.state == verifyFailing || vs.state == verifyIncomplete
	prTitle := commitMsg
	if failing {
		// Forgejo and Gitea refuse to merge a PR whose title starts with WIP:.
		prTitle = "WIP: " + commitMsg
	}
	// OpenOrUpdatePR finds the PR an earlier attempt opened, so it is safe to retry.
	var pr adapters.PullRequest
	err := retryWhileForgeDown(ctx, g.publishRetryWindow(), func() (e error) {
		pr, e = g.Forge.OpenOrUpdatePR(ctx, forgeOwner, repoName, branch, baseBranch, prTitle, prBody(vs))
		return e
	})
	if err != nil {
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "pr_open", ErrorKind: "env_error", ErrorDetail: err.Error()}
	}
	vs.pr = &pr
	vs.setStage(stagePublish) // saves the PR
	return g.afterPROpened(ctx, item, vs, repoDir, askpass, forgeOwner, repoName, branch, baseBranch, threadID, pr)
}

// afterPROpened takes a job's open PR through the WIP, smoke, CI and merge
// steps.
func (g GitPipelineExecutor) afterPROpened(ctx context.Context, item *store.WorkItem, vs *verifySession,
	repoDir, askpass, forgeOwner, repoName, branch, baseBranch, threadID string, pr adapters.PullRequest) ExecutionOutcome {
	if vs.state == verifyFailing || vs.state == verifyIncomplete {
		return ExecutionOutcome{
			FinalState: store.WorkStateNeedsOwner, Phase: "verify_failed_pr_open", ErrorKind: "code_fail",
			ErrorDetail: fmt.Sprintf("%s; PR #%d is open and will not be merged: %s",
				vs.failureSummary(), pr.Number, tailText(vs.lastOutput, 1500)),
			PRNumber: pr.Number, PRURL: pr.URL,
		}
	}
	if smokeErr := g.runPostPRSmoke(ctx, repoDir, threadID); smokeErr != "" {
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "smoke_failed", ErrorKind: "smoke_check", ErrorDetail: smokeErr, PRNumber: pr.Number, PRURL: pr.URL}
	}
	return g.publishAndMergePR(ctx, item, repoDir, askpass, forgeOwner, repoName, branch, baseBranch, pr, vs.reverify)
}

// workerFailureOutcome maps a harness run that did not complete to the item's
// outcome. An OOM kill is an infrastructure fault, not a model failure, so it
// goes to the owner with the out-of-memory reason instead of failing the bead.
func workerFailureOutcome(hRes harnesses.RunResult) ExecutionOutcome {
	switch hRes.Outcome {
	case harnesses.OutcomeStartupEnvError:
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "worker_failed", ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail}
	case harnesses.OutcomeOOM:
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "worker_oom", ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail}
	case harnesses.OutcomeModelUnavailable:
		// Infrastructure, not the job: requeue it to run again later.
		return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: "model_unavailable", ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail}
	default:
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "worker_failed", ErrorKind: string(hRes.Outcome), ErrorDetail: hRes.ErrorDetail}
	}
}

// prBody is the PR description. A failing PR says why it is marked WIP.
func prBody(vs *verifySession) string {
	body := "Automated PR created by Vapula Go core (`vapulad`)."
	if vs == nil || (vs.state != verifyFailing && vs.state != verifyIncomplete) {
		return body
	}
	body += fmt.Sprintf("\n\n**%s.** This PR is marked WIP and Vapula will not merge it.\n\n```\n%s\n```",
		vs.failureSummary(), tailText(vs.lastOutput, 3000))
	if vs.baseOutput != "" {
		body += fmt.Sprintf("\n\nThe same command also fails on `%s` without this change:\n\n```\n%s\n```", vs.baseBranch, tailText(vs.baseOutput, 1500))
	}
	return body
}

func commitAndPushBranch(ctx context.Context, repoDir, askpass, branch, commitMsg string, hasDirty bool, pushWindow time.Duration) (phase, errKind, detail string) {
	if hasDirty {
		if out, err := runGit(ctx, repoDir, askpass, "add", "-A"); err != nil {
			return "git_add", "git", out
		}
		if out, err := runGit(ctx, repoDir, askpass, "commit", "-m", commitMsg); err != nil {
			return "git_commit", "git", out
		}
	}
	// Force: a rerun of the bead replaces the branch an earlier run pushed.
	err := retryWhileForgeDown(ctx, pushWindow, func() error {
		return gitOp(runGit(ctx, repoDir, askpass, "push", "--force", "-u", "origin", branch))
	})
	if err != nil {
		return "git_push", "env_error", err.Error()
	}
	return "", "", ""
}

func collectChangedFiles(ctx context.Context, repoDir, askpass, baseBranch string) (hasDirty, hasCommits bool, changed []string, err error) {
	statusOut, serr := runGit(ctx, repoDir, askpass, "status", "--porcelain")
	if serr != nil {
		return false, false, nil, fmt.Errorf("%s", statusOut)
	}
	hasDirty = strings.TrimSpace(statusOut) != ""
	aheadOut, _ := runGit(ctx, repoDir, askpass, "rev-list", "--count", "origin/"+baseBranch+"..HEAD")
	hasCommits = strings.TrimSpace(aheadOut) != "" && strings.TrimSpace(aheadOut) != "0"
	changed = parsePorcelainPaths(statusOut)
	if !hasDirty && hasCommits {
		if diffOut, derr := runGit(ctx, repoDir, askpass, "diff", "--name-only", "origin/"+baseBranch+"..HEAD"); derr == nil {
			for _, line := range strings.Split(diffOut, "\n") {
				if f := strings.TrimSpace(line); f != "" {
					changed = append(changed, f)
				}
			}
		}
	}
	return hasDirty, hasCommits, changed, nil
}

func (g GitPipelineExecutor) runPostPRSmoke(ctx context.Context, repoDir, threadID string) string {
	sc, err := verify.LoadSmokeCheck(repoDir)
	if err != nil {
		return err.Error()
	}
	if sc == nil {
		return ""
	}
	res := verify.RunSmokeCheck(ctx, sc)
	status := "completed"
	if !res.Passed {
		status = "failed"
	}
	if g.Store != nil && threadID != "" {
		raw, _ := json.Marshal(map[string]any{
			"id": "smoke-check", "type": "tool_call", "tool": "smoke_check",
			"status": status, "output": res.Detail, "timestamp": time.Now().UTC().UnixMilli(),
		})
		_, _ = g.Store.AddEvent(ctx, store.ThreadEvent{ThreadID: threadID, EventID: "smoke-check", BodyJSON: string(raw)})
	}
	if !res.Passed {
		return res.Detail
	}
	return ""
}

func (g GitPipelineExecutor) finish(ctx context.Context, item *store.WorkItem, out ExecutionOutcome) ExecutionOutcome {
	// A job that already merged stays merged, even if the stop came after.
	if stopped(ctx) && out.Phase != PhaseStopped && out.FinalState != store.WorkStateDone {
		out = stoppedOutcome(out)
	}
	threadID := itemThreadID(item)
	st := out.FinalState
	switch {
	case out.Phase == PhaseStopped:
		st = "stopped"
	case out.PRNumber > 0:
		st = "pr"
	}
	// A stopped job's context is cancelled; its record must still be written.
	g.updateThread(context.WithoutCancel(ctx), threadID, st, out.ErrorDetail, out.PRNumber, out.PRURL)
	fmt.Printf("vapulad work_item=%s repo=%s state=%s phase=%s pr=%d url=%s err=%s\n",
		item.ID, item.Repo, out.FinalState, out.Phase, out.PRNumber, out.PRURL, out.ErrorDetail)
	return out
}

func (g GitPipelineExecutor) updateThread(ctx context.Context, threadID, state, reason string, prNum int, prURL string) {
	if g.Store != nil && threadID != "" {
		_ = g.Store.UpdateThreadResult(ctx, threadID, state, reason, prNum, prURL)
	}
}

type preparedRuntime struct {
	eng         harnesses.AgentEngine
	workerName  string
	runtimeName string
	provName    string
	modelName   string
	brokerURL   string
	brokerToken string
	workerEnv   map[string]string
	idleTimeout time.Duration
}

// brokerGrantDeadlineSeconds is 30 days: workers have no wall-clock limit.
const brokerGrantDeadlineSeconds = 30 * 24 * 60 * 60

func (g GitPipelineExecutor) prepareAgentRuntime(ctx context.Context, item *store.WorkItem, image, repoDir, threadID string) (preparedRuntime, func(), error) {
	brokerClient := harnesses.DefaultBrokerAdminClient("")
	eng := harnesses.AgentEngine{AgentID: item.AgentID, Name: item.AgentID, Runtime: "opencode", Provider: "local", Model: g.DefaultModel}
	if g.ResolveAgent != nil && item.AgentID != "" {
		if resolved := g.ResolveAgent(item.AgentID); resolved.Runtime != "" || resolved.Provider != "" {
			eng = resolved
		}
	}
	rtName, provName, modelName := harnesses.ResolveRuntime(eng, g.DefaultModel, brokerClient.Available())
	if ok, smokeErr := verify.CheckRepoWorkerSmoke(ctx, g.SmokeExecutor, g.Store, item.Repo, rtName, image, repoDir); !ok {
		return preparedRuntime{}, func() {}, fmt.Errorf("%s", smokeErr)
	}
	if provName == "local" && g.DefaultModel != "" {
		modelName = g.DefaultModel
	}
	sum := sha256.Sum256([]byte(item.ExternalID))
	workerName := "fleet-worker-" + hex.EncodeToString(sum[:8])
	cleanup := func() {}
	brokerURL, brokerToken := "", ""
	if provName == "claude" || provName == "codex" {
		// The grant is revoked when the run ends; its deadline only bounds a
		// grant leaked by a crash, so it must not act as a run time limit.
		tok, err := brokerClient.Register(workerName, provName, 500000, brokerGrantDeadlineSeconds)
		if err != nil {
			return preparedRuntime{}, cleanup, fmt.Errorf("broker grant failed: %w", err)
		}
		brokerURL = brokerClient.BrokerURL
		brokerToken = tok
		cleanup = func() { brokerClient.Revoke(workerName) }
	}
	env := map[string]string{
		"VAPULA_THREAD_ID": threadID,
		"VAPULA_AGENT_ID":  eng.Name,
		"VAPULA_COORD_URL": g.CoordURL,
	}
	if rtName == "antigravity" {
		if home, err := os.UserHomeDir(); err == nil {
			agyAuth := filepath.Join(home, "agent-fleet", "antigravity", ".gemini")
			if st, err := os.Stat(agyAuth); err == nil && st.IsDir() {
				env["VAPULA_AGY_AUTH_DIR"] = agyAuth
			}
		}
	}
	defaultIdle := config.DefaultLimits().IdleTimeout
	if g.IdleTimeout != nil {
		defaultIdle = *g.IdleTimeout
	}
	idleTimeout := harnesses.ResolveIdleTimeout(eng, defaultIdle)
	return preparedRuntime{
		eng: eng, workerName: workerName, runtimeName: rtName, provName: provName,
		modelName: modelName, brokerURL: brokerURL, brokerToken: brokerToken, workerEnv: env,
		idleTimeout: idleTimeout,
	}, cleanup, nil
}

func (g GitPipelineExecutor) startWorkerPresence(ctx context.Context, threadID string, eng harnesses.AgentEngine, runtimeName, provName, modelName string, item *store.WorkItem) func() {
	if g.Store == nil || threadID == "" {
		return func() {}
	}
	sessID := "worker-" + threadID
	principal := eng.Name
	if principal == "" {
		principal = item.AgentID
	}
	if principal == "" {
		principal = "worker"
	}
	upsert := func(status string, ttl time.Duration) {
		now := time.Now()
		_ = g.Store.UpsertCoordSession(context.Background(), store.CoordSession{
			ID: sessID, PrincipalID: principal, InstanceID: sessID, Generation: 1,
			TokenHash: sessID, Runtime: runtimeName, ModelProvider: provName, ModelID: modelName,
			Repo: item.Repo, Status: status, BeadID: item.ExternalID,
			StartedAt: now.Unix(), LastHeartbeatAt: now.Unix(), ExpiresAt: now.Add(ttl).Unix(),
		})
	}
	upsert("working", 2*time.Minute)
	hbCtx, cancel := context.WithCancel(ctx)
	go func() {
		t := time.NewTicker(30 * time.Second)
		defer t.Stop()
		for {
			select {
			case <-hbCtx.Done():
				return
			case <-t.C:
				upsert("working", 2*time.Minute)
			}
		}
	}()
	return func() {
		cancel()
		upsert("idle", -1*time.Second)
	}
}

func (g GitPipelineExecutor) recordPromptEvent(ctx context.Context, threadID, runTag string, attempt int, prompt string) {
	if g.Store == nil || threadID == "" {
		return
	}
	id := fmt.Sprintf("prompt-%s-a%d", runTag, attempt)
	payload := map[string]any{
		"id":        id,
		"type":      "fleet.prompt",
		"text":      prompt,
		"timestamp": time.Now().UTC().UnixMilli(),
	}
	body, _ := json.Marshal(payload)
	seq, _ := g.Store.AddEvent(ctx, store.ThreadEvent{
		ThreadID: threadID,
		EventID:  id,
		Role:     "",
		BodyJSON: string(body),
	})
	if g.OnPublish != nil && seq > 0 {
		g.OnPublish(threadID, map[string]any{"type": "event", "seq": seq, "series": 0, "bead_seq": 0, "piece_id": "", "role": "", "event": payload})
	}
}

func (g GitPipelineExecutor) recordWorkerEvent(ctx context.Context, threadID, runTag string, ev harnesses.Event) {
	if g.Store == nil || threadID == "" || ev.Kind == "acp_thought" {
		return
	}
	var payload map[string]any
	// Harness event ids are unique within a job and stable when its log is
	// replayed after a restart, so a replayed event is not recorded twice.
	evID := fmt.Sprintf("%s-%s", runTag, ev.ID)
	switch ev.Kind {
	case "acp_tool_call":
		if err := json.Unmarshal([]byte(ev.Text), &payload); err != nil {
			return
		}
	case "verify_output":
		payload = map[string]any{
			"id": evID, "type": "tool_call", "tool": "verify", "status": "running",
			"output": ev.Text, "timestamp": ev.Timestamp.UTC().UnixMilli(),
		}
	case "acp_message":
		if strings.TrimSpace(ev.Text) == "" {
			return
		}
		payload = map[string]any{
			"id":   evID,
			"kind": "MessageEvent",
			"llm_message": map[string]any{
				"role":    "assistant",
				"content": []map[string]string{{"type": "text", "text": ev.Text}},
			},
			"timestamp": ev.Timestamp.UTC().UnixMilli(),
		}
	default:
		if strings.TrimSpace(ev.Text) == "" {
			return
		}
		var ok bool
		payload, ok = TranslateOpenCodeLine(ev.Text, evID, ev.Timestamp)
		if !ok {
			return
		}
	}
	body, _ := json.Marshal(payload)
	seq, _ := g.Store.AddEvent(ctx, store.ThreadEvent{
		ThreadID: threadID,
		EventID:  evID,
		Role:     "",
		BodyJSON: string(body),
	})
	if g.OnPublish != nil && seq > 0 {
		g.OnPublish(threadID, map[string]any{"type": "event", "seq": seq, "series": 0, "bead_seq": 0, "piece_id": "", "role": "", "event": payload})
	}
}

func (g GitPipelineExecutor) ensureBeadThread(ctx context.Context, item *store.WorkItem, title, prompt, threadID string) string {
	if threadID != "" || item.SourceKind != "bead" || g.Store == nil {
		return threadID
	}
	threadID = "bead-" + sanitizeName(item.ExternalID)
	_ = g.Store.CreateThread(ctx, store.Thread{
		ID:          threadID,
		Kind:        "ticket",
		Contact:     item.AgentID,
		Repo:        item.Repo,
		Title:       item.ExternalID + ": " + title,
		Instruction: prompt,
		State:       "running",
	})
	return threadID
}

func parsePorcelainPaths(statusOut string) []string {
	var paths []string
	for _, line := range strings.Split(statusOut, "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" {
			continue
		}
		fields := strings.Fields(trimmed)
		if len(fields) < 2 {
			continue
		}
		p := strings.Trim(fields[len(fields)-1], `"`)
		if p != "" {
			paths = append(paths, p)
		}
	}
	return paths
}

func parseItemPrompt(item *store.WorkItem) (prompt, title, threadID string) {
	var m map[string]any
	_ = json.Unmarshal([]byte(item.PayloadJSON), &m)
	threadID, _ = m["thread_id"].(string)
	instr, _ := m["instruction"].(string)
	t, _ := m["title"].(string)
	desc, _ := m["description"].(string)
	if instr != "" {
		prompt = instr
		title = instr
		if len(title) > 72 {
			title = title[:72]
		}
	} else {
		title = t
		prompt = t + "\n\n" + desc
		if strings.Contains(prompt, ".arch/registry.yaml") && !strings.Contains(strings.ToLower(prompt), "write a test") {
			prompt += "\n\nNote: If your changes only touch .arch/registry.yaml, ARCHITECTURE.md, or architecture/*.c4, verify with `arc render && arc validate && arc gate` and finish immediately — do not run pip install or full pytest suites."
		}
	}
	if title == "" {
		title = "Vapula automated update"
	}
	return prompt, title, threadID
}

func detectVerifyCommand(repoDir string) ([]string, string) {
	p := readRepoPolicyFromDir(repoDir)
	if p.VerifyCommand == nil {
		return nil, ""
	}
	return p.VerifyCommand, "worker"
}

func writeAskPass(dir, user, token string) (string, error) {
	if strings.TrimSpace(user) == "" {
		user = "vapula-bot"
	}
	p := filepath.Join(dir, "askpass.sh")
	body := fmt.Sprintf("#!/bin/sh\ncase \"$1\" in\n*Username*) echo %q ;;\n*) echo %q ;;\nesac\n", user, token)
	if err := os.WriteFile(p, []byte(body), 0o700); err != nil {
		return "", err
	}
	return p, nil
}

func runGit(ctx context.Context, dir, askpass string, args ...string) (string, error) {
	cmd := exec.CommandContext(ctx, "git", args...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), "GIT_TERMINAL_PROMPT=0", "GIT_ASKPASS="+askpass)
	out, err := cmd.CombinedOutput()
	return strings.TrimSpace(string(out)), err
}

func sanitizeName(s string) string {
	var b strings.Builder
	for _, r := range strings.ToLower(s) {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || r == '-' {
			b.WriteRune(r)
		} else {
			b.WriteByte('-')
		}
	}
	return strings.Trim(b.String(), "-")
}

// TranslateOpenCodeLine converts one line of `opencode run --format json` NDJSON
// output into a ThreadView-compatible event (tool_call for collapsible Agent activity
// blocks, MessageEvent for assistant prose, error for errors). Returns ok=false for
// step boundary markers that should not be persisted.
func TranslateOpenCodeLine(line, fallbackID string, ts time.Time) (map[string]any, bool) {
	trimmed := strings.TrimSpace(line)
	if trimmed == "" {
		return nil, false
	}
	tsMs := ts.UTC().UnixMilli()
	if ts.IsZero() {
		tsMs = time.Now().UTC().UnixMilli()
	}
	if !strings.HasPrefix(trimmed, "{") {
		return map[string]any{
			"id":        fallbackID,
			"type":      "tool_call",
			"tool":      "worker",
			"status":    "completed",
			"output":    trimmed,
			"timestamp": tsMs,
		}, true
	}
	var raw struct {
		Type      string `json:"type"`
		Timestamp int64  `json:"timestamp"`
		Error     any    `json:"error"`
		Part      struct {
			ID        string `json:"id"`
			MessageID string `json:"messageID"`
			Tool      string `json:"tool"`
			CallID    string `json:"callID"`
			Text      string `json:"text"`
			State     struct {
				Status string         `json:"status"`
				Input  map[string]any `json:"input"`
				Output string         `json:"output"`
				Title  string         `json:"title"`
			} `json:"state"`
		} `json:"part"`
	}
	if err := json.Unmarshal([]byte(trimmed), &raw); err != nil {
		return map[string]any{
			"id":        fallbackID,
			"type":      "tool_call",
			"tool":      "worker",
			"status":    "completed",
			"output":    trimmed,
			"timestamp": tsMs,
		}, true
	}
	if raw.Timestamp > 0 {
		tsMs = raw.Timestamp
	}
	id := raw.Part.ID
	if id == "" {
		id = fallbackID
	}
	switch raw.Type {
	case "step_start", "step_finish":
		return nil, false
	case "tool_use":
		status := raw.Part.State.Status
		if status == "" {
			status = "completed"
		}
		return map[string]any{
			"id":        id,
			"type":      "tool_call",
			"tool":      raw.Part.Tool,
			"callId":    raw.Part.CallID,
			"messageId": raw.Part.MessageID,
			"status":    status,
			"args":      raw.Part.State.Input,
			"output":    raw.Part.State.Output,
			"title":     raw.Part.State.Title,
			"timestamp": tsMs,
		}, true
	case "text":
		if strings.TrimSpace(raw.Part.Text) == "" {
			return nil, false
		}
		return map[string]any{
			"id":   id,
			"kind": "MessageEvent",
			"llm_message": map[string]any{
				"role":    "assistant",
				"content": []map[string]string{{"type": "text", "text": raw.Part.Text}},
			},
			"timestamp": tsMs,
		}, true
	case "error":
		return map[string]any{
			"id":        id,
			"type":      "error",
			"error":     raw.Error,
			"timestamp": tsMs,
		}, true
	default:
		return nil, false
	}
}

// BranchName is the work branch a job runs on: vapula/<sanitized job id>.
func BranchName(externalID string) string {
	return "vapula/" + sanitizeName(externalID)
}

// itemThreadID is the thread a work item's job reports to: the one its
// payload names, or for a bead without one, "bead-<id>".
func itemThreadID(item *store.WorkItem) string {
	_, _, threadID := parseItemPrompt(item)
	if threadID == "" && item.SourceKind == "bead" {
		threadID = "bead-" + sanitizeName(item.ExternalID)
	}
	return threadID
}

// noChangesOutcome reports a worker that changed nothing; when none of the
// files the bead names exist, it says the bead may be in the wrong repository.
func noChangesOutcome(repoDir, prompt, repo string) ExecutionOutcome {
	missing := missingNamedFiles(repoDir, prompt)
	if len(missing) == 0 {
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "no_changes", ErrorDetail: "worker exited without modifying any files"}
	}
	verb := "do"
	if len(missing) == 1 {
		verb = "does"
	}
	return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "files_missing",
		ErrorDetail: fmt.Sprintf("no changes: the bead names %s, which %s not exist in %s; it may belong to another repository", strings.Join(missing, ", "), verb, repo)}
}

// missingNamedFiles returns the files a bead names that are absent from the
// checkout, when every named file is absent (a bead sent to the wrong repo).
// Files the bead may have meant to create are mixed with existing ones in a
// right-repo bead, so any present file means nothing is reported.
func missingNamedFiles(repoDir, text string) []string {
	var missing []string
	for _, key := range intake.ExtractFileLockKeys("", text) {
		p := strings.TrimPrefix(key, "repo:path::")
		if _, err := os.Stat(filepath.Join(repoDir, p)); err == nil {
			return nil
		}
		missing = append(missing, p)
	}
	return missing
}
