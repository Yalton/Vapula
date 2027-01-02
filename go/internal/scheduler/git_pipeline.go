package scheduler

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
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
	// Models is the fleet's record of named models that do not work and
	// their medium-tier substitutes (vap-m8ue); nil substitutes nothing.
	Models       *harnesses.ModelSubstitutes
	ForgeURL     string
	ForgeToken   string
	GitHubToken  string
	WorkerImage  string
	DefaultModel string
	CoordURL     string
	BrokerURL    string
	// CatalogURL is where a worker reaches vapulad's read-only forge
	// catalog; empty when the catalog is off (vap-y6sk, jobCatalogURL).
	CatalogURL   string
	ResolveAgent func(agentID string) harnesses.AgentEngine
	// ResolveMarked is ResolveAgent for a job marked as basic or as asked for
	// by the owner (Server.ResolveMarkedAgent); nil: ResolveAgent.
	ResolveMarked func(agentID, mark string) harnesses.AgentEngine
	Driver        harnesses.Driver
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
	// MaxCIRepairs is how many agent rounds a PR whose CI failed gets
	// before the job fails (0: the default limit).
	MaxCIRepairs int
	// MaxReviewRepairs is how many agent rounds fix what the PR reviewer
	// asked to change (0: the default limit).
	MaxReviewRepairs int
	// ReviewAgent names the agent that reviews a PR the author agent opened
	// (Server.ReviewAgent); nil turns the review off (tests only).
	ReviewAgent  func(author string) string
	RepairListed func(repo string) bool // still in the repair setting; nil: none
	// ProviderSignedOut is told the provider of a review that refused its
	// sign-in, so the fleet counts it out and the page offers a sign-in
	// (Server.ProviderSignedOut, vap-tbsm); nil records nothing.
	ProviderSignedOut func(provider string)
	// ReviewModels is, per frontier provider, the model reviews run on
	// (Server.ReviewModels, vap-52rg); nil keeps each reviewer's model.
	ReviewModels func() map[string]string
	// UsageHandover is why a running job should move to another provider
	// now, or "" to keep running (Server.UsageHandover, usage_handover.go);
	// nil never hands a job over.
	UsageHandover func(ctx context.Context, item *store.WorkItem, provider string) string
	// HeldReviewLabel is the label a PR held for review gets (local_hold.go);
	// nil means DefaultHeldReviewLabel, "" no label.
	HeldReviewLabel func() string
	// FileFollowUp files a bead for a reviewer's follow-up (vap-bc0j); nil
	// files none, and the review comment says so.
	FileFollowUp FollowUpFiler
	// ReviewBroker gives a reviewer on another provider its broker grant;
	// nil means the broker's admin socket.
	ReviewBroker reviewGrants
	// IdleTimeout stops a worker with no activity for this long when its
	// agent sets no idle_minutes; nil means the default, 0 never stops.
	IdleTimeout *time.Duration
	// CheckinInterval is how often a running agent's job gets a check-in
	// line (checkin.go); nil means the default, 0 never.
	CheckinInterval *time.Duration
	// JobsDir holds one directory per job (see job_state.go); a job keeps
	// it across vapulad restarts.
	JobsDir string

	PrivateScan PrivateScan // checked before a push to a public repository
	// CommitName and CommitEmail are the author and committer of the commits
	// vapulad makes; empty takes config's default.
	CommitName, CommitEmail string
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
	hold := holdsWork(item, out.FinalState)
	if keepsWork(item, js, out) && !stopped(ctx) {
		note, keep := g.keepWork(ctx, item, js, dir, target)
		out.ErrorDetail = strings.TrimSpace(out.ErrorDetail + " " + note)
		hold = hold || keep
		if stopped(ctx) { // a stop ended the wait for the forge: do not requeue
			out = g.finish(ctx, item, out)
			stop := out
			js.Outcome = &stop // a restart must not replay the requeue
			_ = js.save(dir)
		}
	}
	g.finishAttempt(context.WithoutCancel(ctx), js, out)
	g.noteFleetPull(ctx, item, js, dir, out)
	if hold {
		out.Kept = g.holdWork(context.WithoutCancel(ctx), item, dir, js)
	}
	out.Cleanup = func(stored string) {
		ctx := context.WithoutCancel(ctx)
		// A message that waited for this end queued the job instead, or the
		// scheduler gave up on a job that was to go back to the queue.
		late := holdsWork(item, stored)
		if stored == store.WorkStateQueued && out.FinalState != store.WorkStateQueued {
			late = g.keepForNextAttempt(ctx, item, js, dir, target, out)
			if hold { // the save's note must not replace the bundle's record
				g.recordKept(ctx, item.ID, out.Kept)
			}
		}
		if late && !hold {
			fmt.Printf("vapulad kept work item=%s %s\n", item.ID, g.holdWork(ctx, item, dir, js))
		}
		revokeGrant(js)
		g.containers().Remove(js.WorkerName)
		g.keepTranscript(dir, js.BrokerToken)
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
	g.updateThread(ctx, js.ThreadID, "running", "", 0, "")
	stopPresence := g.startWorkerPresence(ctx, js.ThreadID, js.Engine, js.Runtime, js.Provider, js.Model, item)
	defer stopPresence()

	maxRepairs := g.MaxRepairs
	if maxRepairs <= 0 {
		maxRepairs = config.DefaultLimits().MaxRepairs
	}
	vs := g.newVerifySession(js.WorkerName, repoDir, askpass, js.Branch, js.BaseBranch, maxRepairs)
	vs.secrets = []string{js.BrokerToken}
	vs.ctlDir = filepath.Join(dir, "ctl")
	if js.Stage != "" {
		vs.restore(js.Verify)
	} else if !g.reviewOnlyStart(ctx, item, js, vs, dir) {
		js.Stage = stageAgent
	}
	g.startAttempt(ctx, item, js, dir)
	vs.onStage = func(stage string) {
		if stage == stageVerify && js.Stage != stageVerify {
			js.VerifyFrom = js.Stage
		}
		js.Stage, js.Verify = stage, vs.snapshot()
		_ = js.save(dir)
		g.attemptStage(ctx, js, vs, stage)
	}
	if js.Stage != "" && js.Stage != stageAgent && !(js.Stage == stageCIRepair && js.CIResult == nil) {
		// vapulad's own git may have been killed mid-command; the agent is
		// not working at these stages (a CI round's agent is, until its
		// result is saved), so no lock is held legitimately.
		gitDir := filepath.Join(repoDir, ".git")
		if hostGitEnv(repoDir) != nil {
			gitDir = hostGitDir(repoDir)
		}
		_ = os.Remove(filepath.Join(gitDir, "index.lock"))
	}
	if js.Stage == stageVerify {
		vs.recoverInterruptedRun(ctx, js.VerifyFrom)
	}
	vs.setStage(js.Stage)
	g.ensureDeps(ctx, js, dir, repoDir)
	run := &jobRun{item: item, js: js, vs: vs, dir: dir, repoDir: repoDir, askpass: askpass}
	vs.integrationBranch = js.IntegrationBranch
	vs.ciRepair = func(ctx context.Context, pr adapters.PullRequest, failedSHA string) (ExecutionOutcome, bool) {
		return g.startCIRepair(ctx, run, pr, failedSHA)
	}
	vs.review = func(ctx context.Context, headSHA string) (ExecutionOutcome, bool) {
		return g.reviewGate(ctx, run, headSHA)
	}
	vs.holdForReview = func() string { return localHoldReason(js) }
	vs.keepApproval = func(from, to string) {
		if js.Review != nil && js.Review.Approved == from {
			js.Review.Approved = to
		}
	}
	return resumeHandler(js)(g, ctx, run)
}

// jobRun is what every stage handler of one job works with.
type jobRun struct {
	item    *store.WorkItem
	js      *jobState
	vs      *verifySession
	dir     string
	repoDir string
	askpass string
}

// A stageHandler carries a job on from one stage to its end and returns how
// the job ended. From the agent stage on, each stage runs the next one
// itself; startJob returns to ExecuteWorkItem, which calls runJob. Every
// stage keeps one contract:
//
//   - State: it reads what it needs from run.js and records its progress
//     with run.vs.setStage, which saves job.json. A step that must not run
//     twice is recorded before vapulad moves past it.
//   - Restart: vapulad may stop at any point. On start it reattaches the job
//     and calls the handler for the stage job.json records (resumeHandler),
//     which carries on from there.
//   - Forge: a step it repeats finds what an earlier attempt left on the
//     forge (OpenOrUpdatePR; the PR saved in verifySnapshot.PR) instead of
//     making it again.
//   - Errors: transient ones are retried, and other errors end the job. A
//     forge that is away is waited for where the job is, with no limit
//     (retryWhileForgeDown, waitForCI). A forge that answers and fails is
//     retried for a window; before any work exists the item is then requeued
//     (PhaseForgeUnavailable), and once the work is committed it waits longer
//     (publishRetryWindow) and goes to the owner, because a requeue would
//     throw the work away. A model server that is down requeues the item
//     (model_unavailable).
//
// Stages, in order: start (stage_start.go: clone, worker, saved state), agent
// (stage_agent.go), check and repair (stage_check.go with worker_verify.go),
// publish (stage_publish.go), CI and merge (stage_merge.go). A benchmark job
// (stage_bench.go) runs the accepted tests in place of publishing.
type stageHandler func(g GitPipelineExecutor, ctx context.Context, run *jobRun) ExecutionOutcome

// stageHandlers maps each saved stage to the handler that continues from it.
// stageVerify is not here: runJob has already turned an interrupted verify
// run back into the stage it started from (recoverInterruptedRun).
var stageHandlers = map[string]stageHandler{
	stageAgent:     GitPipelineExecutor.agentStage,
	stageAgentDone: GitPipelineExecutor.checkStage,
	stagePublish:   GitPipelineExecutor.publishStage,
	stageCIRepair:  GitPipelineExecutor.ciRepairStage,
	stageReview:    GitPipelineExecutor.reviewStage,
}

// resumeHandler is the handler for the job's saved stage. A job without a
// known stage, or whose agent finished without a saved result, runs the
// agent.
func resumeHandler(js *jobState) stageHandler {
	if js.Stage == stageAgentDone && js.AgentResult == nil {
		return GitPipelineExecutor.agentStage
	}
	if h, ok := stageHandlers[js.Stage]; ok {
		return h
	}
	return GitPipelineExecutor.agentStage
}

func (g GitPipelineExecutor) finish(ctx context.Context, item *store.WorkItem, out ExecutionOutcome) ExecutionOutcome {
	// A job that already merged stays merged, even if the stop came after.
	if stopped(ctx) && out.Phase != PhaseStopped && out.FinalState != store.WorkStateDone {
		out = stoppedOutcome(out)
	}
	g.recordBenchEnd(ctx, item, out)
	threadID := itemThreadID(item)
	st := out.FinalState
	switch {
	case out.Phase == PhaseStopped:
		st = "stopped"
	case out.PRNumber > 0 && out.FinalState != store.WorkStateNeedsOwner:
		// A PR that waits for the owner (a review that did not finish) says
		// so on the job page, not "done" (vap-iu4c).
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
