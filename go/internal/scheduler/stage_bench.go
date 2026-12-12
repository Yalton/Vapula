package scheduler

import (
	"context"
	"encoding/json"
	"os"
	"strconv"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/bench"
	"vapula.dev/vapula/internal/store"
)

// A benchmark job (work item source kind "bench") runs one task of a suite
// like any job up to the check stage, from a checkout pinned to the task's
// base commit. It never publishes: in place of the publish stage it applies
// the task's accepted tests and records whether they pass.

// SourceKindBench is the work item kind of a benchmark task.
const SourceKindBench = "bench"

// benchBaseBranch names the pinned base commit inside a benchmark checkout
// (refs/remotes/origin/bench-base), so the check stage can compare against
// it as it compares a normal job against its base branch.
const benchBaseBranch = "bench-base"

// BenchJob is the "bench" part of a benchmark work item's payload.
type BenchJob struct {
	RunID         string     `json:"run_id"`
	Suite         string     `json:"suite"`
	Configuration string     `json:"configuration"`
	Task          bench.Task `json:"task"`
}

// BenchPayload builds a benchmark work item's payload: the task's prompt as
// the instruction, and the task itself.
func BenchPayload(job BenchJob) (string, error) {
	raw, err := json.Marshal(map[string]any{"instruction": job.Task.Prompt, "bench": job})
	return string(raw), err
}

// itemBench returns the benchmark job of a "bench" work item, else nil.
func itemBench(item *store.WorkItem) *BenchJob {
	if item == nil || item.SourceKind != SourceKindBench {
		return nil
	}
	var p struct {
		Bench *BenchJob `json:"bench"`
	}
	if json.Unmarshal([]byte(item.PayloadJSON), &p) != nil {
		return nil
	}
	return p.Bench
}

// clonePinned makes a benchmark job's checkout: exactly sha, with no remote,
// so the agent can neither push nor fetch the later history holding the
// accepted fix. It is retried while the forge is down, like cloneBase.
func (g GitPipelineExecutor) clonePinned(ctx context.Context, askpass, cloneURL, sha, repoDir string) error {
	git := bench.Git{Env: []string{"GIT_ASKPASS=" + askpass}}
	return retryWhileForgeDown(ctx, g.startRetryWindow(), func() error {
		_ = os.RemoveAll(repoDir)
		if err := git.CheckoutPinned(ctx, cloneURL, sha, repoDir); err != nil {
			return err
		}
		return gitOp(runGit(ctx, repoDir, askpass, "update-ref", "refs/remotes/origin/"+benchBaseBranch, sha))
	})
}

// benchStage takes the place of publishing for a benchmark job: it copies
// the task's accepted test files over the agent's result, runs the
// fail_to_pass and pass_to_pass tests in the job's worker, and records the
// result.
func (g GitPipelineExecutor) benchStage(ctx context.Context, run *jobRun, bj *BenchJob) ExecutionOutcome {
	if stopped(ctx) {
		return stoppedOutcome(ExecutionOutcome{})
	}
	t := bj.Task
	res := store.BenchResult{RunID: bj.RunID, TaskID: t.ID, Model: run.js.Model, Image: g.workerImage(),
		VerifyState: verifyStateName(run.vs.state), StartedAt: jobStartedAt(run.js), EndedAt: time.Now().Unix()}
	target, err := adapters.ParseRepoTarget(run.item.Repo, g.ForgeURL, g.ForgeToken, g.GitHubToken)
	if err == nil {
		// The agent has finished: what it left uncommitted is part of its
		// result, and the accepted test files replace whatever it wrote there.
		git := bench.Git{Env: append([]string{"GIT_ASKPASS=" + run.askpass}, hostGitCmdEnv(run.repoDir)...)}
		err = git.OverlayFiles(ctx, target.CloneURL, t.ReferenceSHA, run.repoDir, t.TestFiles)
	}
	if err != nil {
		res.Outcome, res.Detail = store.BenchError, "apply the accepted tests: "+err.Error()
		return g.endBench(ctx, res)
	}
	f2p, f2pOut, err := g.benchTests(ctx, run.js.WorkerName, t, t.FailToPass)
	if err != nil {
		res.Outcome, res.Detail = store.BenchError, "run fail_to_pass: "+err.Error()
		return g.endBench(ctx, res)
	}
	p2p, p2pOut := true, ""
	if len(t.PassToPass) > 0 {
		if p2p, p2pOut, err = g.benchTests(ctx, run.js.WorkerName, t, t.PassToPass); err != nil {
			res.Outcome, res.Detail = store.BenchError, "run pass_to_pass: "+err.Error()
			return g.endBench(ctx, res)
		}
	}
	res.FailToPassOK, res.PassToPassOK = &f2p, &p2p
	res.EndedAt = time.Now().Unix()
	res.Outcome = store.BenchFailed
	if f2p && p2p {
		res.Outcome = store.BenchPassed
	}
	var detail []string
	if !f2p {
		detail = append(detail, "fail_to_pass still fails:\n"+tailText(f2pOut, 2000))
	}
	if !p2p {
		detail = append(detail, "pass_to_pass broke:\n"+tailText(p2pOut, 2000))
	}
	res.Detail = strings.Join(detail, "\n")
	return g.endBench(ctx, res)
}

// benchTests runs the named tests in the worker and reports whether they
// passed.
func (g GitPipelineExecutor) benchTests(ctx context.Context, worker string, t bench.Task, tests []string) (bool, string, error) {
	out, err := g.containers().Run(ctx, worker, []string{"sh", "-c", t.TestRun(tests)}, nil)
	if err != nil {
		return false, out.Output, err
	}
	return out.ExitCode == 0, out.Output, nil
}

// endBench records a benchmark result and ends the job. A benchmark job is
// done once it has a result, whatever the result is.
func (g GitPipelineExecutor) endBench(ctx context.Context, res store.BenchResult) ExecutionOutcome {
	if g.Store != nil {
		_ = g.Store.FinishBenchResult(context.WithoutCancel(ctx), res)
	}
	out := ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "bench_" + res.Outcome}
	if res.Outcome != store.BenchPassed {
		out.ErrorDetail = res.Detail
	}
	return out
}

// recordBenchEnd records a benchmark job that ended before its tests ran.
// FinishBenchResult keeps a result already recorded by benchStage.
func (g GitPipelineExecutor) recordBenchEnd(ctx context.Context, item *store.WorkItem, out ExecutionOutcome) {
	bj := itemBench(item)
	if bj == nil || g.Store == nil || strings.HasPrefix(out.Phase, "bench_") {
		return
	}
	outcome := store.BenchError
	if out.Phase == "no_changes" {
		outcome = store.BenchFailed // the agent changed nothing
	}
	detail := out.Phase
	if out.ErrorDetail != "" {
		detail += ": " + out.ErrorDetail
	}
	_ = g.Store.FinishBenchResult(context.WithoutCancel(ctx), store.BenchResult{
		RunID: bj.RunID, TaskID: bj.Task.ID, Outcome: outcome, EndedAt: time.Now().Unix(), Detail: detail,
	})
}

func verifyStateName(s verifyState) string {
	switch s {
	case verifyPassed:
		return "passed"
	case verifyFailing:
		return "failing"
	case verifyOOM:
		return "oom"
	case verifyIncomplete:
		return "incomplete"
	default:
		return "not_run"
	}
}

// jobStartedAt reads the job's start time from its run tag ("r<unix>").
func jobStartedAt(js *jobState) int64 {
	n, err := strconv.ParseInt(strings.TrimPrefix(js.RunTag, "r"), 10, 64)
	if err != nil {
		return 0
	}
	return n
}
