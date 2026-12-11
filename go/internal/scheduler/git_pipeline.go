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
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
	"vapula.dev/vapula/internal/verify"
)

// GitPipelineExecutor executes a WorkItem end-to-end:
// clone -> branch -> container harness -> offline verify -> commit/push -> Forge PR.
type GitPipelineExecutor struct {
	ForgeURL       string
	ForgeToken     string
	GitHubToken    string
	WorkerImage    string
	DefaultModel   string
	CoordURL       string
	BrokerURL      string
	ResolveAgent   func(agentID string) harnesses.AgentEngine
	Driver         harnesses.Driver
	Verifier       verify.Verifier
	Forge          adapters.Forge
	Store          *store.Store
	OnPublish      func(threadID string, payload any)
	MaxRepairs     int
	CIPollInterval time.Duration
	CIWaitTimeout  time.Duration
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

	prompt, title, threadID := parseItemPrompt(item)
	threadID = g.ensureBeadThread(ctx, item, title, prompt, threadID)
	g.updateThread(ctx, threadID, "running", "", 0, "")

	wsRoot, err := os.MkdirTemp("", "vapula-ws-"+item.ExternalID+"-")
	if err != nil {
		return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: err.Error()})
	}
	defer os.RemoveAll(wsRoot)

	askpass, err := writeAskPass(wsRoot, target.GitUser, target.GitToken)
	if err != nil {
		return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: err.Error()})
	}

	repoMeta, err := g.Forge.GetRepo(ctx, forgeOwner, repoName)
	if err != nil {
		return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: "get repo: " + err.Error()})
	}
	baseBranch := repoMeta.DefaultBranch
	if baseBranch == "" {
		baseBranch = "main"
	}

	repoDir := filepath.Join(wsRoot, "repo")
	if out, err := runGit(ctx, wsRoot, askpass, "clone", "--depth", "1", "--branch", baseBranch, target.CloneURL, repoDir); err != nil {
		return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: "git clone failed: " + out})
	}

	branch := "vapula/" + sanitizeName(item.ExternalID)
	if out, err := runGit(ctx, repoDir, askpass, "checkout", "-b", branch); err != nil {
		return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: "git checkout failed: " + out})
	}
	_, _ = runGit(ctx, repoDir, askpass, "config", "user.name", "Vapula Bot")
	_, _ = runGit(ctx, repoDir, askpass, "config", "user.email", "vapula@localhost")

	image := g.WorkerImage
	if image == "" {
		image = "fleet-worker:latest"
	}
	maxRepairs := g.MaxRepairs
	if maxRepairs <= 0 {
		maxRepairs = 2
	}

	rtCfg, cleanupGrant, err := g.prepareAgentRuntime(ctx, item, image, repoDir, threadID)
	if err != nil {
		return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: err.Error()})
	}
	defer cleanupGrant()
	stopPresence := g.startWorkerPresence(ctx, threadID, rtCfg.eng, rtCfg.runtimeName, rtCfg.provName, rtCfg.modelName, item)
	defer stopPresence()

	runTag := fmt.Sprintf("r%d", time.Now().Unix())
	curPrompt := prompt
	verifyNote := ""
	for attempt := 0; attempt <= maxRepairs; attempt++ {
		g.recordPromptEvent(ctx, threadID, runTag, attempt, curPrompt)
		hRes := g.Driver.Run(ctx, harnesses.RunSpec{
			WorkerName:   rtCfg.workerName,
			Runtime:      rtCfg.runtimeName,
			Model:        rtCfg.modelName,
			Image:        image,
			WorkspaceDir: repoDir,
			Prompt:       curPrompt,
			BrokerURL:    rtCfg.brokerURL,
			BrokerToken:  rtCfg.brokerToken,
			Env:          rtCfg.workerEnv,
			IdleTimeout:  rtCfg.idleTimeout,
		}, func(ev harnesses.Event) {
			g.recordWorkerEvent(ctx, threadID, runTag, attempt, ev)
		})
		// An idle stop still has the worker's changes on disk: collect and
		// verify them like a completed run.
		stoppedByLimit := hRes.Outcome == harnesses.OutcomeIdleTimeout
		if hRes.Outcome != harnesses.OutcomeCompleted && !stoppedByLimit {
			return g.finish(ctx, item, workerFailureOutcome(hRes))
		}

		hasDirty, hasCommits, changedFiles, gerr := collectChangedFiles(ctx, repoDir, askpass, baseBranch)
		if gerr != nil {
			return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "git", ErrorDetail: gerr.Error()})
		}
		if !hasDirty && !hasCommits {
			if stoppedByLimit {
				return g.finish(ctx, item, workerFailureOutcome(hRes))
			}
			return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes", ErrorKind: "no_changes", ErrorDetail: "worker exited without modifying any files"})
		}

		if vRes, ok := g.verifyCandidate(ctx, item, repoDir, baseBranch, changedFiles); ok {
			switch vRes.Outcome {
			case verify.OutcomePass:
				// Passing with a detail means only tests that already fail on
				// the base branch failed; say so on the PR.
				verifyNote = vRes.Detail
			case verify.OutcomeEnvError:
				return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "env_blocked", ErrorKind: "env_error", ErrorDetail: vRes.Detail})
			case verify.OutcomeTimeout:
				return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: "timeout_requeue", ErrorKind: "timeout", ErrorDetail: vRes.Detail})
			case verify.OutcomeCodeFail:
				if attempt == maxRepairs {
					return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "verify_failed", ErrorKind: "code_fail", ErrorDetail: vRes.Detail})
				}
				curPrompt = buildVerifyRepairPrompt(vRes)
				continue
			}
		}

		commitMsg := fmt.Sprintf("%s (%s)", title, item.ExternalID)
		if phase, errKind, detail := commitAndPushBranch(ctx, repoDir, askpass, branch, commitMsg, hasDirty); phase != "" {
			state := store.WorkStateFailed
			if errKind == "env_error" {
				state = store.WorkStateNeedsOwner
			}
			return g.finish(ctx, item, ExecutionOutcome{FinalState: state, Phase: phase, ErrorKind: errKind, ErrorDetail: detail})
		}

		pr, err := g.Forge.OpenOrUpdatePR(ctx, forgeOwner, repoName, branch, baseBranch, commitMsg, prBody(verifyNote))
		if err != nil {
			return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "pr_open", ErrorKind: "env_error", ErrorDetail: err.Error()})
		}
		if smokeErr := g.runPostPRSmoke(ctx, repoDir, threadID); smokeErr != "" {
			return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "smoke_failed", ErrorKind: "smoke_check", ErrorDetail: smokeErr, PRNumber: pr.Number, PRURL: pr.URL})
		}
		return g.finish(ctx, item, g.publishAndMergePR(ctx, item, repoDir, askpass, forgeOwner, repoName, branch, baseBranch, pr))
	}
	return g.finish(ctx, item, ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "exhausted"})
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

// verifyCandidate runs the repo's verify command on the worker's changes; ok
// is false when the repo has no verify command. BaseRef lets the verifier
// tell tests that already fail on the base branch from new failures.
func (g GitPipelineExecutor) verifyCandidate(ctx context.Context, item *store.WorkItem, repoDir, baseBranch string, changedFiles []string) (verify.Result, bool) {
	verifyCmd, requires := detectVerifyCommand(repoDir)
	if len(verifyCmd) == 0 {
		return verify.Result{}, false
	}
	return g.Verifier.Verify(ctx, verify.Candidate{
		RunID:                  sanitizeName(item.ExternalID),
		Repo:                   item.Repo,
		WorkspaceDir:           repoDir,
		VerifyCommand:          verifyCmd,
		Requires:               requires,
		ChangedFiles:           changedFiles,
		AllowStaticArcFastPath: true,
		BaseRef:                "origin/" + baseBranch,
	}), true
}

// prBody is the PR description; a verify note (tests that only fail on the
// base branch too) is added so the reviewer sees it.
func prBody(verifyNote string) string {
	body := "Automated PR created by Vapula Go core (`vapulad`)."
	if verifyNote != "" {
		body += "\n\nVerify: " + verifyNote
	}
	return body
}

func buildVerifyRepairPrompt(vRes verify.Result) string {
	out := strings.TrimSpace(vRes.Output)
	if out == "" {
		out = vRes.Detail
	}
	if len(out) > 3000 {
		out = out[len(out)-3000:]
	}
	return fmt.Sprintf("Verification failed:\n%s\n\nFix the issue and keep changes minimal.", out)
}

func commitAndPushBranch(ctx context.Context, repoDir, askpass, branch, commitMsg string, hasDirty bool) (phase, errKind, detail string) {
	if hasDirty {
		if out, err := runGit(ctx, repoDir, askpass, "add", "-A"); err != nil {
			return "git_add", "git", out
		}
		if out, err := runGit(ctx, repoDir, askpass, "commit", "-m", commitMsg); err != nil {
			return "git_commit", "git", out
		}
	}
	var lastOut string
	for attempt := 0; attempt < 3; attempt++ {
		out, err := runGit(ctx, repoDir, askpass, "push", "-u", "origin", branch)
		if err == nil {
			return "", "", ""
		}
		lastOut = out
		if !isTransientGitNetError(out) || attempt == 2 {
			break
		}
		select {
		case <-ctx.Done():
			return "git_push", "env_error", lastOut
		case <-time.After(time.Duration(attempt+1) * 2 * time.Second):
		}
	}
	return "git_push", "env_error", lastOut
}

func isTransientGitNetError(out string) bool {
	lower := strings.ToLower(out)
	for _, needle := range []string{
		"gnutls_handshake",
		"tls connection was non-properly terminated",
		"connection reset by peer",
		"unexpected eof",
		"could not resolve host",
		"the requested url returned error: 502",
		"the requested url returned error: 503",
		"the requested url returned error: 504",
	} {
		if strings.Contains(lower, needle) {
			return true
		}
	}
	return false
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
	_, _, threadID := parseItemPrompt(item)
	if threadID == "" && item.SourceKind == "bead" {
		threadID = "bead-" + sanitizeName(item.ExternalID)
	}
	st := out.FinalState
	if out.PRNumber > 0 {
		st = "pr"
	}
	g.updateThread(ctx, threadID, st, out.ErrorDetail, out.PRNumber, out.PRURL)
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
	if ok, smokeErr := verify.CheckRepoWorkerSmoke(ctx, g.Verifier.Executor, g.Store, item.Repo, rtName, image, repoDir); !ok {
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
	idleTimeout := harnesses.ResolveIdleTimeout(eng)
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

func (g GitPipelineExecutor) recordWorkerEvent(ctx context.Context, threadID, runTag string, attempt int, ev harnesses.Event) {
	if g.Store == nil || threadID == "" || ev.Kind == "acp_thought" {
		return
	}
	var payload map[string]any
	evID := fmt.Sprintf("%s-a%d-%s", runTag, attempt, ev.ID)
	switch ev.Kind {
	case "acp_tool_call":
		if err := json.Unmarshal([]byte(ev.Text), &payload); err != nil {
			return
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
	if raw, err := os.ReadFile(filepath.Join(repoDir, ".fleet.json")); err == nil {
		var fj struct {
			VerifyCommand string `json:"verify_command"`
		}
		if json.Unmarshal(raw, &fj) == nil && strings.TrimSpace(fj.VerifyCommand) != "" {
			return []string{"sh", "-c", fj.VerifyCommand}, "worker"
		}
	}
	if _, err := os.Stat(filepath.Join(repoDir, "tests")); err == nil {
		return []string{"python3", "-m", "pytest", "-q"}, "worker"
	}
	if _, err := os.Stat(filepath.Join(repoDir, "go.mod")); err == nil {
		return []string{"go", "test", "./..."}, "worker"
	}
	return nil, ""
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
