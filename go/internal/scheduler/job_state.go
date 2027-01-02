package scheduler

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"time"
	"vapula.dev/vapula/internal/adapters"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// A job keeps running in its worker container while vapulad restarts. What
// vapulad needs to carry on (the container, branch, run tag, broker grant,
// how far verify got) is in job.json in the job's directory:
//
//	<JobsDir>/<job>/job.json   this state (not mounted into the worker)
//	<JobsDir>/<job>/repo       the checkout, mounted at /workspace
//	<JobsDir>/<job>/ctl        the agent's control files, at /vapula-ctl
//
// On startup vapulad reattaches every job whose state and container are
// intact (Scheduler.ReattachInterrupted) and requeues the rest.

const jobStateLayout = 1

// Job stages, saved so a restart resumes at the right place.
const (
	stageAgent     = "agent"      // the agent is working, or its turn just ended
	stageAgentDone = "agent_done" // the agent's run ended (AgentResult); the work is being checked
	stageVerify    = "verify"     // a verify run (or the base comparison) is in progress
	stagePublish   = "publish"    // the work is checked; the PR is being opened or merged
	stageFinished  = "finished"   // the job ended with Outcome; vapulad is recording it
)

type jobState struct {
	Layout     int    `json:"layout"`
	WorkerName string `json:"worker_name"`
	RunTag     string `json:"run_tag"`
	Branch     string `json:"branch"`
	BaseBranch string `json:"base_branch"`
	// IntegrationBranch is the branch .fleet.json on the default branch names
	// as the integration branch when the job started there; "" otherwise.
	IntegrationBranch string `json:"integration_branch,omitempty"`
	ForgeOwner        string `json:"forge_owner"`
	RepoName          string `json:"repo_name"`
	ThreadID          string `json:"thread_id"`
	Title             string `json:"title"`
	Prompt            string `json:"prompt"`
	// TryIt is the try-it step appended to the first run's prompt (tryit.go);
	// Prompt stays the task alone.
	TryIt    string                `json:"try_it,omitempty"`
	Engine   harnesses.AgentEngine `json:"engine"`
	Runtime  string                `json:"runtime"`
	Provider string                `json:"provider"`
	Model    string                `json:"model"`
	// WriterProvider and WriterModel are who wrote the PR when this run did
	// not: a Review again run (review_again.go) resolves a runtime of its
	// own for any repair turn, but the review and the merge rules go by the
	// writer. "" means this run's Provider and Model wrote it.
	WriterProvider string            `json:"writer_provider,omitempty"`
	WriterModel    string            `json:"writer_model,omitempty"`
	BrokerURL      string            `json:"broker_url,omitempty"`
	BrokerToken    string            `json:"broker_token,omitempty"`
	Env            map[string]string `json:"env"`
	IdleTimeout    time.Duration     `json:"idle_timeout"`
	Stage          string            `json:"stage"`
	// AttemptID is this run's row in vap_attempts (attempts.go), kept so a
	// restart goes on recording the same run.
	AttemptID int64 `json:"attempt_id,omitempty"`
	// DepsSetUp records that the repository's declared dependencies were
	// installed in the worker, so a restart during the install runs it again
	// and one after it does not (worker_setup.go).
	DepsSetUp bool `json:"deps_set_up,omitempty"`
	// VerifyFrom is the stage a verify run started from, where an
	// interrupted run returns to.
	VerifyFrom  string               `json:"verify_from,omitempty"`
	AgentResult *harnesses.RunResult `json:"agent_result,omitempty"`
	// CIRounds counts the CI repair rounds started; CIFailedSHA and CIPrompt
	// are the current round's red commit and prompt (stage_ci.go).
	CIRounds    int    `json:"ci_rounds,omitempty"`
	CIFailedSHA string `json:"ci_failed_sha,omitempty"`
	CIPrompt    string `json:"ci_prompt,omitempty"`
	// CIResult is how the current round's agent run ended, saved when it
	// ends so a restart does not run it again.
	CIResult *harnesses.RunResult `json:"ci_result,omitempty"`
	// RepairKind is what the current repair round fixes: "" for red CI,
	// repairReview for review findings; both use the CI round fields above
	// for the round's base commit, prompt and result.
	RepairKind string `json:"repair_kind,omitempty"`
	// Review is the PR review (stage_review.go).
	Review *reviewState `json:"review,omitempty"`
	// Outcome is how the job ended (stage finished). A vapulad stopped before
	// recording it applies it on start instead of running the job again.
	Outcome *ExecutionOutcome `json:"outcome,omitempty"`
	Verify  verifySnapshot    `json:"verify"`
}

// verifySnapshot is the saved part of a verifySession.
type verifySnapshot struct {
	BaseCommand []string `json:"base_command"`
	// BaseAuthority is the base branch's git_authority, read before the
	// agent ran (vap-ygek.26).
	BaseAuthority *adapters.GitAuthority `json:"base_authority,omitempty"`
	// BaseFleetJSON is the base branch's .fleet.json, read with
	// BaseAuthority; the smoke check comes from it (vap-ygek.28).
	BaseFleetJSON *string     `json:"base_fleet_json,omitempty"`
	Repairs       int         `json:"repairs"`
	State         verifyState `json:"state"`
	LastOutput    string      `json:"last_output"`
	LastExit      int         `json:"last_exit"`
	// Flaky names tests that failed and passed when rerun alone (flaky.go).
	Flaky []string `json:"flaky,omitempty"`
	// TriedIt is the worker's try-it record for the PR body (tryit.go).
	TriedIt string `json:"tried_it,omitempty"`
	// NestedRepos are repositories the worker made inside the checkout,
	// left out of the PR (nested_repos.go).
	NestedRepos []string `json:"nested_repos,omitempty"`
	BaseChecked bool     `json:"base_checked"`
	BasePasses  bool     `json:"base_passes"`
	BaseOutput  string   `json:"base_output"`
	// EnvMissing names what the worker lacks for the verify command
	// (verify_env.go, vap-i355).
	EnvMissing string `json:"env_missing,omitempty"`
	// RepoHasCI is kept so that a restart judges the PR as it was opened.
	RepoHasCI *bool `json:"repo_has_ci,omitempty"`
	// PR is the job's pull request once it is open, so a restart picks it
	// up instead of opening a second one.
	PR *adapters.PullRequest `json:"pr,omitempty"`
	// Pending is the main verify run that has no result yet (vap-yvf0).
	Pending *verifyRun `json:"pending_verify,omitempty"`
}

// jobDir is the item's job directory; the same item always gets the same
// one. Without a JobsDir every run gets a fresh temporary directory and a
// job cannot outlive its vapulad.
func (g GitPipelineExecutor) jobDir(item *store.WorkItem) (string, error) {
	if g.JobsDir == "" {
		return os.MkdirTemp("", "vapula-job-")
	}
	return g.namedJobDir(item), nil
}

func (g GitPipelineExecutor) namedJobDir(item *store.WorkItem) string {
	sum := sha256.Sum256([]byte(item.ID))
	return filepath.Join(g.JobsDir, sanitizeName(item.ExternalID)+"-"+hex.EncodeToString(sum[:6]))
}

// save writes the state atomically; it holds a broker token, so 0600.
func (js *jobState) save(dir string) error {
	raw, err := json.MarshalIndent(js, "", "  ")
	if err != nil {
		return err
	}
	tmp := filepath.Join(dir, "job.json.tmp")
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, filepath.Join(dir, "job.json"))
}

func loadJobState(dir string) (*jobState, error) {
	raw, err := os.ReadFile(filepath.Join(dir, "job.json"))
	if err != nil {
		return nil, err
	}
	var js jobState
	if err := json.Unmarshal(raw, &js); err != nil {
		return nil, err
	}
	return &js, nil
}

// reattachable returns the saved state of item's job when the job can carry
// on: its state has this layout and its worker container still runs.
func (g GitPipelineExecutor) reattachable(ctx context.Context, item *store.WorkItem) *jobState {
	if g.JobsDir == "" {
		return nil
	}
	dir := g.namedJobDir(item)
	js, err := loadJobState(dir)
	if err != nil || js.Layout != jobStateLayout || js.WorkerName == "" {
		return nil
	}
	if js.Stage == stageFinished && js.Outcome != nil {
		// Nothing runs any more: only the outcome is left to record.
		return js
	}
	if harnesses.PrepareControlDir(filepath.Join(dir, "ctl")) != nil {
		return nil
	}
	if !g.containers().Running(ctx, js.WorkerName) {
		return nil
	}
	return js
}

// ResumableWorker reports whether item's job survived a vapulad restart, and
// the name of its worker container.
func (g GitPipelineExecutor) ResumableWorker(ctx context.Context, item *store.WorkItem) (string, bool) {
	if js := g.reattachable(ctx, item); js != nil {
		return js.WorkerName, true
	}
	return "", false
}

// CleanupJobs removes every job directory except those of keep.
func (g GitPipelineExecutor) CleanupJobs(keep []*store.WorkItem) {
	if g.JobsDir == "" {
		return
	}
	spare := map[string]bool{}
	for _, it := range keep {
		spare[filepath.Base(g.namedJobDir(it))] = true
	}
	entries, _ := os.ReadDir(g.JobsDir)
	for _, e := range entries {
		if !spare[e.Name()] {
			_ = os.RemoveAll(filepath.Join(g.JobsDir, e.Name()))
		}
	}
}

type resumeKey struct{}

// withResume marks ctx as continuing an interrupted job.
func withResume(ctx context.Context) context.Context {
	return context.WithValue(ctx, resumeKey{}, true)
}

func isResume(ctx context.Context) bool { v, _ := ctx.Value(resumeKey{}).(bool); return v }
