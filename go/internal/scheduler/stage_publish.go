package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
	"vapula.dev/vapula/internal/verify"
)

// publishStage is the one way into publishing: the check stage, and a
// restart at stagePublish whether or not the PR is open yet, both come here.
func (g GitPipelineExecutor) publishStage(ctx context.Context, run *jobRun) ExecutionOutcome {
	if bj := itemBench(run.item); bj != nil {
		return g.benchStage(ctx, run, bj) // a benchmark never publishes
	}
	js := run.js
	return g.publishWork(ctx, run.item, run.vs, run.repoDir, run.askpass, js.ForgeOwner, js.RepoName, js.Branch, js.BaseBranch, js.Title, js.ThreadID)
}

// publishWork squashes the job's work into one commit, pushes its branch and
// opens the PR: through the normal CI and merge path when verify passed or the
// repository's CI judges it (judgedByCI), else as an unmergeable WIP PR for the
// owner.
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
		if vs.pr.HeadSHA != "" {
			pr.HeadSHA = vs.pr.HeadSHA // what this job last pushed (stage_ci.go)
		}
		return g.afterPROpened(ctx, item, vs, repoDir, askpass, forgeOwner, repoName, branch, baseBranch, threadID, pr)
	}
	// The verify turns left work-in-progress commits; publish one commit.
	if out, err := runGit(ctx, repoDir, askpass, "reset", "-q", "--soft", "origin/"+baseBranch); err != nil {
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "git_commit", ErrorKind: "git", ErrorDetail: out}
	}
	// The try-it record goes on the PR, saved first so a restart keeps it;
	// the evidence directory is never committed.
	if record := readTryItRecord(repoDir); record != "" {
		vs.triedIt = record
		vs.setStage(vs.stage)
	}
	removeTryItEvidence(repoDir)
	_ = os.Remove(filepath.Join(repoDir, reviewResultFile)) // only the reviewer writes it (stage_review.go)
	cores := dropCoreDumps(ctx, repoDir, askpass)
	if nested := dropNestedRepos(ctx, repoDir, askpass); len(nested) > 0 {
		vs.nestedRepos = nested
		vs.setStage(vs.stage)
	}
	// A change that is only the job's own scratch is no change: the PR would
	// carry nothing else (CIT-694). The status leaves both roots out of the
	// pathspecs, so a .gitignore negation cannot make scratch look like work.
	if st, _ := statusExcludingJobScratch(ctx, repoDir, askpass); strings.TrimSpace(st) == "" {
		detail := "the worker's changes cancel out against the base branch"
		if len(cores) > 0 {
			detail = "the worker's only change was core dumps or generated files (" + strings.Join(cores, ", ") + "), which are never published"
		}
		if len(vs.nestedRepos) > 0 {
			detail = "the worker's only change was " + nestedReposNote(vs.nestedRepos)
		}
		if plain, _ := runGit(ctx, repoDir, askpass, "status", "--porcelain"); onlyJobScratch(parsePorcelainPaths(plain)) {
			detail = "the worker's only change was its own scratch (" + scratchNote() + "), which is never published"
		}
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "no_changes", ErrorDetail: detail}
	}
	if out, err := stageJobChanges(ctx, repoDir, askpass); err != nil {
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "git_add", ErrorKind: "git", ErrorDetail: out}
	}
	if stop, ok := publicationGuard(ctx, repoDir, vs.secrets); !ok {
		return stop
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
	judged := g.judgedByCI(ctx, vs, forgeOwner, repoName, baseBranch)
	if failing && !judged {
		// Forgejo and Gitea refuse to merge a PR whose title starts with WIP:.
		prTitle = "WIP: " + commitMsg
	}
	// OpenOrUpdatePR finds the PR an earlier attempt opened, so it is safe to retry.
	var pr adapters.PullRequest
	err := retryWhileForgeDown(ctx, g.publishRetryWindow(), func() (e error) {
		pr, e = g.Forge.OpenOrUpdatePR(ctx, forgeOwner, repoName, branch, baseBranch, prTitle, prBody(vs, judged))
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
	judged := g.judgedByCI(ctx, vs, forgeOwner, repoName, baseBranch)
	if vs.envMissing != "" && !judged {
		return vs.envStopped(pr)
	}
	if judged {
		// The checks that count ran on the commit this job pushed, whatever
		// the forge still says the PR's head is.
		if sha, err := runGit(ctx, repoDir, askpass, "rev-parse", "HEAD"); err == nil {
			pr.HeadSHA = strings.TrimSpace(sha)
		}
	}
	if !judged && (vs.state == verifyFailing || vs.state == verifyIncomplete) {
		return ExecutionOutcome{
			FinalState: store.WorkStateNeedsOwner, Phase: "verify_failed_pr_open", ErrorKind: "code_fail",
			ErrorDetail: fmt.Sprintf("%s; PR #%d is open and will not be merged: %s",
				vs.failureSummary(), pr.Number, tailText(vs.lastOutput, 1500)),
			PRNumber: pr.Number, PRURL: pr.URL,
		}
	}
	if smokeErr := g.runPostPRSmoke(ctx, vs.baseFleet, threadID); smokeErr != "" {
		return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "smoke_failed", ErrorKind: "smoke_check", ErrorDetail: smokeErr, PRNumber: pr.Number, PRURL: pr.URL}
	}
	auth := vs.baseAuthority
	untested := len(vs.baseCommand) == 0
	if untested {
		// Nothing tested this change: the base branch declares no
		// verify_command, so the PR is left for the owner (vap-yk2y.4).
		auth.Merge = "owner"
	}
	if own, ok := g.repairAuthority(item, vs, baseBranch); ok {
		auth, untested = own, false
	}
	out := g.publishAndMergePR(ctx, item, repoDir, askpass, forgeOwner, repoName, branch, baseBranch, auth, pr, vs, vs.ciRepair, vs.review, vs.holdForReview, vs.integrationBranch)
	if untested && out.FinalState == store.WorkStateDone && out.Phase == store.PhasePROpened && out.ErrorDetail == "" {
		out.ErrorDetail = noVerifyCommandNote
	}
	// A repair round comes back through here, and has the note already.
	if judged && out.Phase != "verify_failed_pr_open" && !strings.Contains(out.ErrorDetail, vs.unrunNote()) {
		out.ErrorDetail = strings.TrimSpace(vs.unrunNote() + " " + out.ErrorDetail)
	}
	return out
}

// noVerifyCommandNote says why a PR of a repo with no verify command waits
// for the owner.
const noVerifyCommandNote = "Left for the owner to merge: the base branch's .fleet.json declares no verify_command, so no test checked this change."

// prBody is the PR description. A failing PR says why it is marked WIP, and
// one CI judges says which command did not run.
func prBody(vs *verifySession, judged bool) string {
	body := "Automated PR created by Vapula Go core (`vapulad`)."
	if vs != nil && vs.state == verifyPassed && len(vs.flaky) > 0 {
		body += fmt.Sprintf("\n\nThe verify command failed once, and the failed tests passed when rerun on their own, so the failure was taken as flaky: `%s`.",
			strings.Join(vs.flaky, "`, `"))
	}
	if vs != nil {
		if section := tryItPRSection(vs.triedIt); section != "" {
			body += "\n\n" + section
		}
		if len(vs.nestedRepos) > 0 {
			body += "\n\n**Not published:** " + nestedReposNote(vs.nestedRepos) + "."
		}
	}
	if vs == nil || (vs.state != verifyFailing && vs.state != verifyIncomplete) {
		return body
	}
	if judged {
		return body + fmt.Sprintf("\n\n**%s**\n\n```\n%s\n```", vs.unrunNote(), tailText(vs.lastOutput, 3000))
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
		// The job's scratch roots never enter the commit (job_scratch.go).
		if out, err := stageJobChanges(ctx, repoDir, askpass); err != nil {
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

// runPostPRSmoke runs the smoke check of baseFleet, the base branch's
// .fleet.json read before the agent ran: vapulad probes it from the host,
// which has LAN access a worker lacks, so the job's own tree must not pick
// the URL (vap-ygek.28).
func (g GitPipelineExecutor) runPostPRSmoke(ctx context.Context, baseFleet, threadID string) string {
	if strings.TrimSpace(baseFleet) == "" {
		return ""
	}
	sc, err := verify.ParseSmokeCheck([]byte(baseFleet))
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
