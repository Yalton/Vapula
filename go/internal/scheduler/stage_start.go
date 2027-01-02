package scheduler

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/store"
	"vapula.dev/vapula/internal/verify"
)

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
	baseBranch := cmp.Or(repoMeta.DefaultBranch, "main")
	// A job API client may choose the branch (vap-ygek.10): the job starts
	// from it and its pull request targets it, instead of the integration
	// branch. Choosing the default branch is no choice: callers send it when
	// they mean "the usual place", which is the integration branch if the
	// repository has one.
	chosen := itemBaseBranch(item)
	if chosen == baseBranch {
		chosen = ""
	}
	if chosen != "" {
		baseBranch = chosen
	}
	repoDir := filepath.Join(dir, "repo")
	if bj := itemBench(item); bj != nil {
		baseBranch = benchBaseBranch
		err = g.clonePinned(ctx, askpass, target.CloneURL, bj.Task.BaseSHA, repoDir)
	} else {
		err = g.cloneBase(ctx, dir, askpass, target.CloneURL, baseBranch, repoDir)
	}
	integrationBranch := ""
	if err == nil && itemBench(item) == nil && chosen == "" {
		var problem string
		integrationBranch, problem, err = g.switchToIntegrationBranch(ctx, dir, askpass, target.CloneURL, baseBranch, repoDir)
		if integrationBranch != "" {
			baseBranch = integrationBranch
		}
		if problem != "" {
			return nil, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "integration_branch", ErrorKind: "integration_branch", ErrorDetail: problem}, false
		}
	}
	if forgeDown(err) {
		return nil, ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseForgeUnavailable, ErrorKind: "forge_unavailable", ErrorDetail: "git clone failed: " + err.Error()}, false
	}
	if err != nil {
		return envBlocked("git clone failed: " + err.Error())
	}
	if err := errors.Join(isolateGitDir(ctx, repoDir), markPrivateScan(g.PrivateScan, repoDir, baseBranch, item.PayloadJSON, g.unpublished(ctx, forgeOwner+"/"+repoName, repoMeta.Private))); err != nil {
		return envBlocked("could not set up the checkout: " + err.Error())
	}
	defaultBranch := cmp.Or(repoMeta.DefaultBranch, "main")
	if out := g.setJobCommitIdentity(ctx, repoDir, askpass, defaultBranch, itemBench(item) == nil); out.FinalState != "" {
		return nil, out, false
	}
	branch := BranchName(item.ExternalID)
	continued, out, err := g.takeUpBranch(ctx, item, repoDir, askpass, branch, baseBranch)
	if err != nil {
		return nil, checkoutFailed(branch, out, err), false
	}
	if from := store.StartFrom(item.PayloadJSON); from != "" && itemBench(item) == nil {
		if problem := g.startFromBranch(ctx, item, repoDir, askpass, branch, from); problem != "" {
			return envBlocked(problem)
		}
		continued = true
	}
	if continued {
		prompt += continuedBranchNote
	}
	if err := excludeJobScratch(repoDir); err != nil {
		return envBlocked("could not set up the checkout: " + err.Error())
	}

	// The pre-flight access check (CIT-227 leg 1): a job whose worker would
	// discover a missing credential hours from now is refused here, before any
	// agent work. First the push every publishing job exists to make; bench
	// and walk jobs never push and are skipped.
	if itemBench(item) == nil && itemWalk(item) == nil {
		if out := g.preflightGitPush(ctx, item, askpass, repoDir); out.FinalState != "" {
			return nil, out, false
		}
	}

	prompt, tryIt, err := promptSteps(item, repoDir, baseBranch, prompt)
	if err != nil {
		return envBlocked("could not set up the checkout: " + err.Error())
	}
	image := g.workerImage()
	rtCfg, cleanupGrant, err := g.prepareAgentRuntime(ctx, item, image, repoDir, threadID)
	if errors.Is(err, errNoFrontier) {
		return nil, ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseNoFrontier, ErrorKind: PhaseNoFrontier, ErrorDetail: err.Error()}, false
	}
	if errors.Is(err, errAllProvidersFailed) {
		return nil, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: PhaseProviderFailed + "_exhausted", ErrorKind: PhaseProviderFailed, ErrorDetail: err.Error()}, false
	}
	if err != nil {
		return envBlocked(err.Error())
	}
	js := &jobState{
		Layout: jobStateLayout, WorkerName: rtCfg.workerName, RunTag: fmt.Sprintf("r%d", time.Now().Unix()),
		Branch: branch, BaseBranch: baseBranch, IntegrationBranch: integrationBranch, ForgeOwner: forgeOwner, RepoName: repoName,
		ThreadID: threadID, Title: title, Prompt: prompt, TryIt: tryIt, Engine: rtCfg.eng,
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
	// Then the systems the job's text names (an SSH host, a Jenkins, a
	// Cloudflare), probed inside the worker container itself — the network and
	// the credential-less environment the work would run in — before the agent
	// is given any of it. A probe that fails refuses the job; the container and
	// its grant are removed and the reason goes to the owner.
	if detail, denied := g.preflightNamedAccess(ctx, item, js.WorkerName); denied {
		cleanupGrant()
		g.containers().Remove(js.WorkerName)
		return nil, ExecutionOutcome{FinalState: store.WorkStateBlocked, Phase: PhasePreflightDenied, ErrorKind: "access_denied", ErrorDetail: detail}, false
	}
	if err := js.save(dir); err != nil {
		cleanupGrant()
		g.containers().Remove(js.WorkerName)
		return envBlocked("save job state: " + err.Error())
	}
	return js, ExecutionOutcome{}, true
}

// workerImage is the image job workers run.
func (g GitPipelineExecutor) workerImage() string {
	if g.WorkerImage == "" {
		return "fleet-worker:latest"
	}
	return g.WorkerImage
}

// switchToIntegrationBranch moves a checkout of the default branch to the
// integration branch its .fleet.json names, and returns that branch ("" when
// there is none). The default branch's tip is first pushed to it without
// force: that makes a missing branch and brings one that is only behind up
// to date, and is refused, harmlessly, when the branch holds work the default
// branch does not. problem is set when .fleet.json names the default branch
// itself: Vapula would then merge into it, past the owner.
func (g GitPipelineExecutor) switchToIntegrationBranch(ctx context.Context, dir, askpass, cloneURL, defaultBranch, repoDir string) (string, string, error) {
	ib := readRepoPolicyFromDir(repoDir).IntegrationBranch
	if ib == "" {
		return "", "", nil
	}
	if ib == defaultBranch {
		return "", ".fleet.json integration_branch is " + ib + ", the default branch; Vapula never merges into the default branch, so name a separate integration branch", nil
	}
	err := retryWhileForgeDown(ctx, g.startRetryWindow(), func() error {
		out, err := runGit(ctx, repoDir, askpass, "push", "-q", "origin", "HEAD:refs/heads/"+ib)
		if err != nil && pushRefused(out) {
			return nil
		}
		return gitOp(out, err)
	})
	if err != nil {
		return "", "", fmt.Errorf("integration branch %s: %w", ib, err)
	}
	return ib, "", g.cloneBase(ctx, dir, askpass, cloneURL, ib, repoDir)
}

// pushRefused reports whether git push output says the remote refused a
// push that is not a fast-forward.
func pushRefused(out string) bool {
	for _, s := range []string{"[rejected]", "non-fast-forward", "fetch first"} {
		if strings.Contains(out, s) {
			return true
		}
	}
	return false
}

// cloneBase makes the job's checkout: the tip of baseBranch at depth 1, in
// repoDir. It is the one place a checkout is made, retried while the forge is
// down.
func (g GitPipelineExecutor) cloneBase(ctx context.Context, dir, askpass, cloneURL, baseBranch, repoDir string) error {
	return retryWhileForgeDown(ctx, g.startRetryWindow(), func() error {
		_ = os.RemoveAll(repoDir) // a clone cut off half way
		return gitOp(runGit(ctx, dir, askpass, "clone", "--depth", "1", "--branch", baseBranch, cloneURL, repoDir))
	})
}

// runSpec is the harness spec for the job's agent.
func (js *jobState) runSpec(dir string) harnesses.RunSpec {
	return harnesses.RunSpec{
		WorkerName:   js.WorkerName,
		Runtime:      js.Runtime,
		Model:        js.Model,
		WorkspaceDir: filepath.Join(dir, "repo"),
		ControlDir:   filepath.Join(dir, "ctl"),
		Prompt:       js.Prompt + js.TryIt,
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

// PhaseNoFrontier is a job not safe for the local model whose agent found no
// frontier provider with usage when it started: it is requeued to wait.
const PhaseNoFrontier = "no_frontier"

// errNoFrontier is prepareAgentRuntime's refusal to run such a job on the
// local model.
var errNoFrontier = errors.New("this job is not safe for the local model and waits for a frontier provider")

// errAllProvidersFailed is prepareAgentRuntime's refusal of a job every
// frontier provider of its agent has failed: it goes to the owner with what
// each one said.
var errAllProvidersFailed = errors.New("no provider could run the job")

// brokerGrantDeadlineSeconds is 30 days: workers have no wall-clock limit.
const brokerGrantDeadlineSeconds = 30 * 24 * 60 * 60

func (g GitPipelineExecutor) prepareAgentRuntime(ctx context.Context, item *store.WorkItem, image, repoDir, threadID string) (preparedRuntime, func(), error) {
	brokerClient := harnesses.DefaultBrokerAdminClient("")
	eng := harnesses.AgentEngine{AgentID: item.AgentID, Name: item.AgentID, Runtime: "opencode", Provider: "local", Model: g.DefaultModel}
	picks := false
	if g.ResolveAgent != nil && item.AgentID != "" {
		if resolved := g.resolveFor(item, item.AgentID); resolved.Runtime != "" || resolved.Provider != "" {
			eng = resolved
			rt := strings.TrimSpace(eng.Runtime)
			picks = rt == "" || rt == "auto" || strings.TrimSpace(eng.Provider) == "frontier"
		}
	}
	// A named model that does not work runs as its medium-tier substitute,
	// and the providers that already failed this job are left out (vap-m8ue).
	named := len(eng.Models)
	eng = g.Models.Apply(eng, "", "")
	eng = eng.WithoutFailed(providerFailures(item.PayloadJSON), time.Now())
	rtName, provName, modelName := harnesses.ResolveRuntime(eng, g.DefaultModel, brokerClient.Available())
	logOwnerAsked(item, provName)
	// The usage holds keep an unsafe job off an agent whose frontier
	// providers are all out; this catches the rest (the broker unreadable,
	// a provider that went out since the claim).
	// An unknown end never moves a job to the local model.
	unknown := unknownEnds(item.PayloadJSON) > 0
	if picks && provName == "local" && g.Store != nil && (unknown || !g.Store.WorkItemSafeForLocal(ctx, item)) {
		if named > 0 && len(eng.Models) == 0 {
			return preparedRuntime{}, func() {}, fmt.Errorf("%w: %s", errAllProvidersFailed, allProvidersFailedDetail(item.AgentID, item.PayloadJSON, "no provider is left"))
		}
		return preparedRuntime{}, func() {}, fmt.Errorf("%w: %s has no frontier provider with usage now", errNoFrontier, item.AgentID)
	}
	if ok, smokeErr := verify.CheckRepoWorkerSmoke(ctx, g.SmokeExecutor, g.Store, item.Repo, rtName, image, repoDir); !ok {
		return preparedRuntime{}, func() {}, fmt.Errorf("%s", smokeErr)
	}
	if provName == "local" && g.DefaultModel != "" {
		modelName = g.DefaultModel
	}
	workerName := harnesses.WorkerName(item.ExternalID)
	cleanup := func() {}
	brokerURL, brokerToken := "", ""
	if provName == "claude" || provName == "codex" {
		// The grant is revoked when the run ends; its deadline only bounds a
		// grant leaked by a crash, so it must not act as a run time limit.
		tok, err := brokerClient.Register(workerName, provName, brokerGrantDeadlineSeconds)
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
	if catalog := g.jobCatalogURL(provName); catalog != "" {
		env["FLEET_CATALOG_URL"] = catalog
	}
	// The PR reviewer runs in this container too, so the Antigravity login
	// is mounted when the reviewer may run on Antigravity (vap-isog).
	if rtName == "antigravity" || g.reviewerMayUseAntigravity(item.AgentID) {
		if agyAuth := harnesses.AgyAuthDir(); agyAuth != "" {
			env[harnesses.AgyAuthEnv] = agyAuth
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

// jobCatalogURL is the catalog a job on provider is given as
// FLEET_CATALOG_URL, or "" for none. Every job gets it while the catalog is
// on. Rule for later (docs/design.md, Backends): a job on a pay-per-use API
// provider must get no catalog, or one limited to the owner's allow list;
// no provider is billed per use today, so none is left out yet.
func (g GitPipelineExecutor) jobCatalogURL(provider string) string {
	_ = provider
	return g.CatalogURL
}

// reviewerMayUseAntigravity reports whether the agent that reviews author's
// PRs may run on Antigravity: pinned to it, or picking it from its models.
func (g GitPipelineExecutor) reviewerMayUseAntigravity(author string) bool {
	if g.ReviewAgent == nil || g.ResolveAgent == nil || author == "" {
		return false
	}
	reviewer := g.ReviewAgent(author)
	if reviewer == "" {
		return false
	}
	eng := g.ResolveAgent(reviewer)
	return eng.Runtime == "antigravity" || eng.Provider == "antigravity" || strings.TrimSpace(eng.Models["antigravity"]) != ""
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

func (g GitPipelineExecutor) ensureBeadThread(ctx context.Context, item *store.WorkItem, title, prompt, threadID string) string {
	if threadID != "" || (item.SourceKind != "bead" && item.SourceKind != SourceKindWalk) || g.Store == nil {
		return threadID
	}
	threadID = store.BeadThreadID(item.ExternalID)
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
	if review, _ := m[store.FrontierReviewKey].(string); review != "" {
		prompt += "\n\n" + review
	}
	return store.FollowUpPrompt(prompt, m), title, threadID
}

// itemBaseBranch is the branch a direct job's submitter chose to start
// from ("" for the default or integration branch).
func itemBaseBranch(item *store.WorkItem) string {
	if item == nil || item.SourceKind != "direct" {
		return ""
	}
	var m struct {
		BaseBranch string `json:"base_branch"`
	}
	_ = json.Unmarshal([]byte(item.PayloadJSON), &m)
	return strings.TrimSpace(m.BaseBranch)
}

// itemThreadID is the thread a work item's job reports to: the one its
// payload names, or for a bead without one, "bead-<id>".
func itemThreadID(item *store.WorkItem) string {
	_, _, threadID := parseItemPrompt(item)
	if threadID == "" && (item.SourceKind == "bead" || item.SourceKind == SourceKindWalk) {
		threadID = store.BeadThreadID(item.ExternalID)
	}
	return threadID
}

// BranchName is the work branch a job runs on: vapula/<sanitized job id>.
func BranchName(externalID string) string {
	return "vapula/" + sanitizeName(externalID)
}

// promptSteps is the job's prompt and the steps appended to it: a walk is
// told how the program starts in its own prompt, and its result file is
// never a change; other runs but benchmarks get the try-it step, read from
// the fresh clone of the base branch before the agent runs, and a direct job
// also the already-done note (vap-9jlf).
func promptSteps(item *store.WorkItem, repoDir, baseBranch, prompt string) (string, string, error) {
	if walk := itemWalk(item); walk != nil {
		prompt = intake.WalkPrompt(item.Repo, *walk, readRepoPolicyFromDir(repoDir).TryCommand)
		return prompt, "", excludeFromCommits(repoDir, "/"+intake.WalkResultFile)
	}
	if itemBench(item) != nil {
		return prompt, "", nil
	}
	tryIt := tryItInstruction(readRepoPolicyFromDir(repoDir).TryCommand)
	if item.SourceKind == "direct" {
		tryIt += alreadyDoneInstruction(baseBranch)
	}
	return prompt, tryIt, nil
}

// checkoutFailed is how a job ends whose branch could not be taken up: queued
// again while the forge is down, else blocked on its environment.
func checkoutFailed(branch, out string, err error) ExecutionOutcome {
	detail := "git checkout of " + branch + " failed: " + out
	if forgeDown(err) {
		return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseForgeUnavailable, ErrorKind: "forge_unavailable", ErrorDetail: detail}
	}
	return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: detail}
}
