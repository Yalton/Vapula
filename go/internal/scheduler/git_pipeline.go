package scheduler

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/store"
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
