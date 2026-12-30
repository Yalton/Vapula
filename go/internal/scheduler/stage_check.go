package scheduler

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/store"
)

// checkStage collects what the agent's run (js.AgentResult) left, checks it
// once more if needed, and publishes it. A walk's result is judged instead
// (walkStage).
func (g GitPipelineExecutor) checkStage(ctx context.Context, run *jobRun) ExecutionOutcome {
	if itemWalk(run.item) != nil {
		return g.walkStage(ctx, run)
	}
	item, js, vs, repoDir, askpass := run.item, run.js, run.vs, run.repoDir, run.askpass
	hRes := *js.AgentResult
	if stopped(ctx) {
		return stoppedOutcome(ExecutionOutcome{})
	}
	// An idle stop still has the worker's changes on disk: collect and
	// verify them like a completed run.
	stoppedByLimit := hRes.Outcome == harnesses.OutcomeIdleTimeout
	if hRes.Outcome != harnesses.OutcomeCompleted && !stoppedByLimit {
		return providerFailureOutcome(hRes, js.Provider, js.Model)
	}

	hasDirty, hasCommits, _, gerr := collectChangedFiles(ctx, repoDir, askpass, js.BaseBranch)
	if gerr != nil {
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "git", ErrorDetail: gerr.Error()}
	}
	if !hasDirty && !hasCommits {
		if stoppedByLimit {
			return providerFailureOutcome(hRes, js.Provider, js.Model)
		}
		if item.SourceKind == "direct" {
			if out, ok := checkAlreadyDone(ctx, repoDir, askpass, js.BaseBranch, clipAnswer(hRes.FinalMessage)); ok {
				return out
			}
		}
		return noChangesOutcome(item, repoDir, js.Prompt, hRes.FinalMessage)
	}
	if stoppedByLimit || vs.state == verifyNotRun {
		vs.finalCheck(ctx, js.IdleTimeout)
	}
	if vs.state == verifyOOM {
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "worker_oom", ErrorKind: string(harnesses.OutcomeOOM),
			ErrorDetail: "the verify command was killed at the worker container's " + harnesses.WorkerMemoryLimit + " memory limit"}
	}
	vs.setStage(stagePublish)
	return g.publishStage(ctx, run)
}

// collectChangedFiles reports what a job left that could be published: the
// status leaves both scratch roots out of the pathspecs (job_scratch.go), so
// a .gitignore negation cannot make a scratch-only turn look like work.
func collectChangedFiles(ctx context.Context, repoDir, askpass, baseBranch string) (hasDirty, hasCommits bool, changed []string, err error) {
	statusOut, serr := statusExcludingJobScratch(ctx, repoDir, askpass)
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

// PhaseNoChangeNeeded is a direct job whose agent finished without changing
// anything: it decided, and says in its answer, that no change is needed. The
// job ends blocked (CIT-215), not done.
const PhaseNoChangeNeeded = "no_change_needed"

// noChangesOutcome reports a worker that changed nothing and left no pull
// request. A direct job ends blocked with the agent's own answer: it decided
// no change is needed, and an owner or supervisor reads that as a decision to
// check, not work finished (d-870a1f8f038a ended done and was treated as
// such). A bead, team piece or benchmark task was sent to change something, so
// it fails, quoting the agent; when none of the files the bead names exist, it
// says the bead may be in the wrong repository.
func noChangesOutcome(item *store.WorkItem, repoDir, prompt, answer string) ExecutionOutcome {
	answer = clipAnswer(answer)
	if item.SourceKind == "direct" {
		detail := "No change made."
		if answer != "" {
			detail = "No change made: " + answer
		}
		return ExecutionOutcome{FinalState: store.WorkStateBlocked, Phase: PhaseNoChangeNeeded, ErrorDetail: detail}
	}
	missing := missingNamedFiles(repoDir, prompt)
	if len(missing) == 0 {
		detail := "worker exited without modifying any files"
		// The worker may have written only its own scratch, which the
		// checkout's excludes keep out of every change (job_scratch.go).
		if scratch := existingJobScratch(repoDir); len(scratch) > 0 {
			detail = "the worker's only change was its own scratch (" + strings.Join(scratch, ", ") + "), which is never published"
		}
		if answer != "" {
			detail += "; the agent said: " + answer
		}
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "no_changes", ErrorDetail: detail}
	}
	verb := "do"
	if len(missing) == 1 {
		verb = "does"
	}
	return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "files_missing",
		ErrorDetail: fmt.Sprintf("no changes: the bead names %s, which %s not exist in %s; it may belong to another repository", strings.Join(missing, ", "), verb, item.Repo)}
}

// clipAnswer is the agent's final answer, trimmed and cut to 1500 bytes.
func clipAnswer(answer string) string {
	answer = strings.TrimSpace(answer)
	if len(answer) > 1500 {
		answer = strings.ToValidUTF8(answer[:1500], "") + "…"
	}
	return answer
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
