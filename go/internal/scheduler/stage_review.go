package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// The PR review (vap-fx5p). Every PR a job opens is reviewed by a reviewer
// agent (GitPipelineExecutor.ReviewAgent) once its CI is green, before it is
// merged or handed to the owner. The reviewer runs in the job's worker on the
// PR's head commit and writes its verdict to reviewResultFile; Vapula posts
// the verdict on the PR and in the thread. On approval the PR goes on to
// merge, or to the owner where git authority leaves merging to the owner. On
// request-changes the findings go to the author agent as a repair round
// (ciRepairStage, RepairKind repairReview), whose push is checked by CI and
// reviewed again; after MaxReviewRepairs rounds the PR goes to the owner. A
// reviewer stopped by its provider's usage limit reviews again on another
// provider, and on local when none is left (maxReviewSwitches times). A
// reviewer that fails otherwise, or leaves no valid verdict, never counts as
// approval: the PR goes to the owner.
//
// The gate is Vapula's own saved verdict (jobState.Review), not the forge's
// review state: the reviewer posts with the bot account that opened the PR,
// and forges refuse an approval on one's own PR.

const stageReview = "review" // the reviewer agent is reviewing the PR

// reviewResultFile is where the reviewer writes its verdict, at the root of
// the checkout; it is removed before the review and never committed.
const reviewResultFile = ".fleet-review.json"

const reviewResultBytes = 64 << 10

// reviewDiffFile holds the diff under review, written by vapulad: the
// worker's own git directory is a copy that does not follow the commits
// vapulad makes and pushes (vap-ygek.30). Removed with the verdict file.
const reviewDiffFile = ".fleet-review.diff"

// maxReviewSwitches is how many times one review moves to another provider
// after a usage limit; past that, or once on local, the PR goes to the owner.
const maxReviewSwitches = 3

// maxReviewFailures bounds the reviewer runs one review may lose to its
// providers, counting the medium-tier models tried on one provider.
const maxReviewFailures = 8

// Phases of a job the review stopped.
const (
	PhaseReviewFailed           = store.PhaseReviewFailed
	PhaseReviewChangesRequested = "review_changes_requested"
)

// repairReview marks a repair round that fixes review findings
// (jobState.RepairKind); "" is a CI repair round.
const repairReview = "review"

// The stable causes of a review that could not finish (PhaseReviewFailed),
// carried on the outcome's Cause into the agent bead and the owner's
// paging (vap-i6ch): every provider the reviewer may use refused or failed
// it, Vapula's own machinery stopped the review before or after it ran, or
// the reviewer ran but left no usable verdict. One cause is one trouble on
// the phone however many pull requests and repositories it stops; two
// causes of one phase are never one (server.faultAlertKey).
const (
	reviewCauseRefused        = "refused"
	reviewCauseInfrastructure = "infrastructure"
	reviewCauseNoVerdict      = "no_verdict"
)

// reviewState is the job's review, saved in job.json.
type reviewState struct {
	// Reviews counts reviewer runs started, Repairs the repair rounds.
	Reviews int `json:"reviews"`
	Repairs int `json:"repairs,omitempty"`
	// SHA is the commit under review; Nonce is the token the reviewer must
	// copy into its verdict, so a verdict file the author planted is refused.
	SHA      string `json:"sha"`
	Nonce    string `json:"nonce"`
	Reviewer string `json:"reviewer"`
	// Grant and GrantToken are the reviewer's own broker grant, saved so a
	// restart reattaches the reviewer with it instead of replacing it.
	Grant      string `json:"grant,omitempty"`
	GrantToken string `json:"grant_token,omitempty"`
	// Runtime, Provider and Model are where the reviewer runs, chosen once
	// per review: a frontier reviewer picks its provider by usage, and a
	// restart must not move it to another provider than its grant's.
	Runtime  string `json:"runtime,omitempty"`
	Provider string `json:"provider,omitempty"`
	Model    string `json:"model,omitempty"`
	// Refused are the providers that failed this review (a usage limit,
	// vap-plz7, or any other provider failure, vap-m8ue); the reviewer is
	// chosen again without them. Failures says what each one said.
	Refused  []string                    `json:"refused,omitempty"`
	Failures []harnesses.ProviderFailure `json:"failures,omitempty"`
	// Result is how the reviewer run ended, Verdict what it decided; Posted
	// records that the verdict is on the PR.
	Result  *harnesses.RunResult `json:"result,omitempty"`
	Verdict *reviewVerdict       `json:"verdict,omitempty"`
	Posted  bool                 `json:"posted,omitempty"`
	// FollowUps maps each follow-up title the reviewers named to the bead
	// filed for it, or to why none was (review_followups.go). It is kept
	// across the job's reviews, so a follow-up is filed once.
	FollowUps map[string]string `json:"follow_ups,omitempty"`
	// Approved is the commit the reviewer approved.
	Approved string `json:"approved,omitempty"`
}

type reviewFinding struct {
	File    string  `json:"file"`
	Line    lineNum `json:"line,omitempty"`
	Problem string  `json:"problem"`
	Fix     string  `json:"fix,omitempty"`
}

type reviewVerdict struct {
	Nonce    string          `json:"nonce"`
	Verdict  string          `json:"verdict"` // "approve" or "request_changes"
	Summary  string          `json:"summary"`
	Findings []reviewFinding `json:"findings,omitempty"`
	// FollowUps is work the task asks for that the worker cannot do from
	// its checkout; each becomes a bead, not a repair (review_followups.go).
	FollowUps []reviewFollowUp `json:"follow_ups,omitempty"`
}

// lineNum is a line number written as a number or a string ("12").
type lineNum int

func (n *lineNum) UnmarshalJSON(b []byte) error {
	var v any
	if err := json.Unmarshal(b, &v); err != nil {
		return err
	}
	switch x := v.(type) {
	case float64:
		*n = lineNum(x)
	case string:
		var i int
		if _, err := fmt.Sscanf(strings.TrimSpace(x), "%d", &i); err == nil {
			*n = lineNum(i)
		}
	}
	return nil
}

// judgeReview parses the reviewer's verdict file; problem says why it is not
// a verdict.
func judgeReview(raw, nonce string) (v reviewVerdict, problem string) {
	if strings.TrimSpace(raw) == "" {
		return v, "the reviewer wrote no " + reviewResultFile
	}
	raw = strings.TrimSpace(raw)
	if i, j := strings.Index(raw, "{"), strings.LastIndex(raw, "}"); i >= 0 && j > i {
		raw = raw[i : j+1] // a fenced or explained verdict
	}
	if err := json.Unmarshal([]byte(raw), &v); err != nil {
		return v, reviewResultFile + " is not valid JSON: " + err.Error()
	}
	if v.Nonce != nonce {
		return v, reviewResultFile + " does not carry this review's nonce"
	}
	switch v.Verdict {
	case "approve":
	case "request_changes":
		kept := v.Findings[:0]
		for _, f := range v.Findings {
			if strings.TrimSpace(f.Problem) != "" {
				kept = append(kept, f)
			}
		}
		if v.Findings = kept; len(kept) == 0 {
			return v, "the reviewer asked for changes but named no finding"
		}
	default:
		return v, fmt.Sprintf("verdict %q is neither approve nor request_changes", v.Verdict)
	}
	v.Summary = strings.TrimSpace(v.Summary)
	v.FollowUps = cleanFollowUps(v.FollowUps)
	return v, ""
}

func reviewPrompt(task, baseBranch, sha, nonce string, pr adapters.PullRequest) string {
	var b strings.Builder
	fmt.Fprintf(&b, "You are the reviewer of pull request #%d. Another agent wrote it for this task:\n\n%s\n\n", pr.Number, strings.TrimSpace(task))
	fmt.Fprintf(&b, "The change is in %s at the root of the checkout: the diff from %s to commit %s, whose files are checked out here. "+
		"Read the diff and the code around it; do not rely on git in this checkout, whose history is out of date. Review it for defects that would hurt in use: wrong behavior, missed parts of the task, "+
		"broken edge cases, tests that do not test what they claim or were weakened, security problems, and leftover debug code. "+
		"Do not ask for style changes or for work the task did not ask for.\n\n", reviewDiffFile, baseBranch, sha)
	b.WriteString("Do not change, commit or push anything: you only review. When done, write your verdict to " + reviewResultFile +
		" at the root of the checkout, as JSON (if a hook or rule in this repository stops you writing that file, end your answer with the JSON instead):\n\n")
	fmt.Fprintf(&b, "{\"nonce\": %q, \"verdict\": \"approve\" or \"request_changes\", \"summary\": \"one or two sentences\", "+
		"\"findings\": [{\"file\": \"path\", \"line\": 12, \"problem\": \"what is wrong\", \"fix\": \"what to change\"}]}\n\n", nonce)
	b.WriteString("Approve when nothing would hurt in use; findings are for request_changes only, one per defect, each specific enough to fix without asking.\n\n")
	b.WriteString("The author works in this checkout only: it cannot reach hosts, use credentials it was not given, change another repository, or file beads. " +
		"When the task asks for such work (a change on a host, a credential, another repository, or a new bead for later work), it is not a finding: " +
		"list it under \"follow_ups\" instead, as [{\"title\": \"short title of the work\", \"description\": \"what to do and why\", \"hands_on\": true}] " +
		"(hands_on true when it needs a host, a credential or another repository the worker cannot reach). Vapula files each as its own bead, " +
		"and the PR is judged on the rest: approve when what the checkout can hold is right.")
	return b.String()
}

func reviewRepairPrompt(task string, pr adapters.PullRequest, v reviewVerdict, round, max int) string {
	var b strings.Builder
	fmt.Fprintf(&b, "A reviewer asked for changes on pull request #%d, which holds your change for this task:\n\n%s\n\n", pr.Number, strings.TrimSpace(task))
	b.WriteString(reviewFindingsText(v))
	fmt.Fprintf(&b, "\n\nThis is review repair round %d of %d. Fix each finding, or leave it with a short reason in your final message when "+
		"it is wrong. Keep the change to what the task asks, and run the tests before you finish. Do not disable or skip a check.", round, max)
	return b.String()
}

func reviewFindingsText(v reviewVerdict) string {
	var b strings.Builder
	if v.Summary != "" {
		b.WriteString(v.Summary + "\n")
	}
	for i, f := range v.Findings {
		where := f.File
		if f.Line > 0 {
			where = fmt.Sprintf("%s:%d", f.File, f.Line)
		}
		fmt.Fprintf(&b, "\n%d. %s: %s", i+1, cmpOr(where, "(no file)"), strings.TrimSpace(f.Problem))
		if fix := strings.TrimSpace(f.Fix); fix != "" {
			b.WriteString(" Fix: " + fix)
		}
	}
	return strings.TrimSpace(b.String())
}

func cmpOr(s, def string) string {
	if strings.TrimSpace(s) == "" {
		return def
	}
	return s
}

// reviewComment is the verdict as posted on the PR.
func reviewComment(rs *reviewState) string {
	v := rs.Verdict
	head := "**Vapula review: approved**"
	if v.Verdict == "request_changes" {
		head = "**Vapula review: changes requested**"
	}
	short := rs.SHA
	if len(short) > 12 {
		short = short[:12]
	}
	// The provider is named beside the agent: an agent that picks its
	// provider (Nova) may have reviewed on its local fallback (vap-mglj).
	// The model too, since reviews run on review models (vap-52rg).
	reviewer := rs.Reviewer
	if p := strings.TrimSpace(rs.Provider); p != "" {
		reviewer += " on " + p
		if m := strings.TrimSpace(rs.Model); m != "" {
			reviewer += " (" + m + ")"
		}
	}
	text := fmt.Sprintf("%s (reviewer: %s, commit %s)\n\n%s", head, reviewer, short, reviewFindingsText(*v))
	if f := followUpsText(*v, rs.FollowUps); f != "" {
		text += "\n\n" + f
	}
	return text
}

// reviewGate is called by publishAndMergePR once CI is green on headSHA. It
// returns false when the PR may go on (review off, or headSHA approved);
// otherwise it reviews the PR and carries the job on to its end.
func (g GitPipelineExecutor) reviewGate(ctx context.Context, run *jobRun, headSHA string) (ExecutionOutcome, bool) {
	if g.ReviewAgent == nil || g.Driver == nil || headSHA == "" {
		return ExecutionOutcome{}, false
	}
	js := run.js
	if js.Review == nil {
		js.Review = &reviewState{}
	}
	rs := js.Review
	if rs.Approved == headSHA {
		return ExecutionOutcome{}, false
	}
	if rs.SHA != headSHA {
		rs.Reviews++
		rs.SHA, rs.Nonce, rs.Reviewer = headSHA, newRunID(), g.ReviewAgent(run.item.AgentID)
		rs.Runtime, rs.Provider, rs.Model, rs.Refused, rs.Failures = "", "", "", nil, nil
		rs.Result, rs.Verdict, rs.Posted = nil, nil, false
	}
	run.vs.setStage(stageReview) // saves the review before the reviewer starts
	return g.reviewStage(ctx, run), true
}

// reviewStage runs (or, after a restart, follows) the review of the PR's
// head and acts on its verdict.
func (g GitPipelineExecutor) reviewStage(ctx context.Context, run *jobRun) ExecutionOutcome {
	js, vs, rs := run.js, run.vs, run.js.Review
	pr := ExecutionOutcome{}
	var openPR adapters.PullRequest
	if vs.pr != nil {
		openPR = *vs.pr
		pr.PRNumber, pr.PRURL = vs.pr.Number, vs.pr.URL
	}
	toOwner := func(cause, phase, detail string) ExecutionOutcome {
		pr.FinalState, pr.Phase, pr.ErrorKind, pr.ErrorDetail = store.WorkStateNeedsOwner, phase, phase, detail
		pr.Cause = cause
		return pr
	}
	if rs == nil || rs.SHA == "" {
		return toOwner(reviewCauseInfrastructure, PhaseReviewFailed, "the job's saved review is missing")
	}
	for rs.Verdict == nil {
		for rs.Result == nil {
			_ = os.Remove(filepath.Join(run.repoDir, reviewResultFile))
			if err := retryWhileForgeDown(ctx, g.publishRetryWindow(), func() error {
				return reviewHistory(ctx, run.repoDir, run.askpass, js.BaseBranch, rs.SHA)
			}); err != nil {
				// Only after the forge stayed down past the retry window, or the
				// branches truly share no history; Review again resumes here.
				return toOwner(reviewCauseInfrastructure, PhaseReviewFailed, "the review could not read the pull request's history: "+err.Error())
			}
			diff, err := runGit(ctx, run.repoDir, run.askpass, "diff", "origin/"+js.BaseBranch+"..."+rs.SHA)
			if err == nil {
				err = os.WriteFile(filepath.Join(run.repoDir, reviewDiffFile), []byte(diff), 0o644)
			}
			if err != nil {
				return toOwner(reviewCauseInfrastructure, PhaseReviewFailed, fmt.Sprintf("the diff for the review could not be written: %v %s", err, tailText(diff, 500)))
			}
			spec, revoke, err := g.reviewerSpec(run, rs)
			if err != nil {
				return toOwner(reviewCauseInfrastructure, PhaseReviewFailed, fmt.Sprintf("the reviewer %s could not start: %v", rs.Reviewer, err))
			}
			name := fmt.Sprintf("review%d", rs.Reviews)
			spec.RunName, spec.FreshSession = name, true
			spec.Prompt = reviewPrompt(js.Prompt, js.BaseBranch, rs.SHA, rs.Nonce, openPR)
			tag := js.RunTag + "-" + name
			asked := false
			spec.AfterTurn = func(context.Context, func(harnesses.Event)) string {
				// One more turn for a verdict that is not usable yet.
				_, problem := judgeReview(readWorkerFile(run.repoDir, reviewResultFile, reviewResultBytes), rs.Nonce)
				if problem == "" || asked {
					return ""
				}
				asked = true
				next := fmt.Sprintf("Your verdict cannot be used: %s. Write %s again as the JSON described above, with \"nonce\": %q. "+
					"If a hook or rule in this repository stops you writing it, end your answer with that JSON instead: Vapula reads it from there.", problem, reviewResultFile, rs.Nonce)
				g.recordPromptEvent(ctx, js.ThreadID, tag, 1, next)
				return next
			}
			g.recordPromptEvent(ctx, js.ThreadID, tag, 0, spec.Prompt)
			hRes := g.runAgent(ctx, js.ThreadID, tag, spec)
			if stopped(ctx) {
				return stoppedOutcome(pr) // the grant stays for the reattached reviewer
			}
			revoke()
			if g.reviewerProviderFailed(ctx, run, rs, tag, hRes) {
				continue
			}
			rs.Result = &hRes
			vs.setStage(stageReview) // saves the result: a restart judges it
		}
		raw := readWorkerFile(run.repoDir, reviewResultFile, reviewResultBytes)
		if detail := g.restoreReviewed(ctx, run, rs.SHA); detail != "" {
			return toOwner(reviewCauseInfrastructure, PhaseReviewFailed, "after the review the checkout could not be put back: "+detail)
		}
		if o := rs.Result.Outcome; o != harnesses.OutcomeCompleted && o != harnesses.OutcomeIdleTimeout {
			if len(rs.Failures) > 0 {
				pr.Provider = rs.Provider // the provider that last failed it, part of the cause
				return toOwner(reviewCauseRefused, PhaseReviewFailed, fmt.Sprintf("no provider the reviewer %s may use could review PR #%d, so it is not merged unreviewed: %s; last: %s",
					rs.Reviewer, pr.PRNumber, harnesses.FailuresSummary(rs.Failures), tailText(rs.Result.ErrorDetail, 300)))
			}
			cause := reviewCauseInfrastructure
			if harnesses.IsProviderFailure(o) {
				// A provider failure the reviewer never moved off — its
				// provider is local or none — is still a refusal.
				cause = reviewCauseRefused
			}
			return toOwner(cause, PhaseReviewFailed, fmt.Sprintf("the reviewer %s did not finish (%s): %s; PR #%d is not merged unreviewed",
				rs.Reviewer, o, tailText(rs.Result.ErrorDetail, 1000), pr.PRNumber))
		}
		v, problem := verdictFrom(raw, rs.Result.FinalMessage, rs.Nonce)
		if problem != "" {
			if g.reviewerLeftNoVerdict(ctx, run, rs, problem) {
				continue // the review runs again on another provider
			}
			return toOwner(reviewCauseNoVerdict, PhaseReviewFailed, fmt.Sprintf("the reviewer %s left no verdict: %s%s; PR #%d is not merged unreviewed",
				rs.Reviewer, problem, triedProviders(rs), pr.PRNumber))
		}
		rs.Verdict = &v
		vs.setStage(stageReview)
	}
	if !rs.Posted {
		g.fileFollowUps(ctx, run, rs)
		g.postReview(ctx, run, rs)
		rs.Posted = true
		vs.setStage(stageReview)
	}
	if rs.Verdict.Verdict == "approve" {
		rs.Approved = rs.SHA
		vs.setStage(stagePublish)
		return g.publishStage(ctx, run) // CI is already green: on to merge or the owner
	}
	max := g.MaxReviewRepairs
	if max <= 0 {
		max = config.DefaultLimits().MaxReviewRepairs
	}
	if rs.Repairs >= max {
		return toOwner("", PhaseReviewChangesRequested, fmt.Sprintf("the reviewer %s still asks for changes on PR #%d after %d repair rounds: %s",
			rs.Reviewer, pr.PRNumber, rs.Repairs, tailText(reviewFindingsText(*rs.Verdict), 1500)))
	}
	rs.Repairs++
	js.RepairKind = repairReview
	js.CIFailedSHA = rs.SHA
	js.CIPrompt = reviewRepairPrompt(js.Prompt, openPR, *rs.Verdict, rs.Repairs, max)
	js.CIResult = nil
	vs.repairs, vs.state = 0, verifyNotRun
	vs.setStage(stageCIRepair) // saves the round before the agent starts
	return g.ciRepairStage(ctx, run)
}

// reviewerSpec is the run spec of the reviewer: the job's own worker and
// agent when the reviewer is the author, else the reviewer agent's runtime
// and model with its own broker grant; done revokes that grant.
func (g GitPipelineExecutor) reviewerSpec(run *jobRun, rs *reviewState) (harnesses.RunSpec, func(), error) {
	js := run.js
	spec := js.runSpec(run.dir)
	spec.Env = maps.Clone(js.Env)
	// An author that picks its provider is not reviewed by the model that
	// wrote the work: it reviews on another of its providers (vap-m8ue).
	if rs.Reviewer == "" || (rs.Reviewer == run.item.AgentID && len(rs.Refused) == 0 && !js.Engine.Picks()) {
		rs.Provider = js.Provider
		if m := g.ownReviewModel(js.Provider); m != "" {
			spec.Model, rs.Model = m, m
		}
		return spec, func() {}, nil
	}
	eng := harnesses.AgentEngine{AgentID: rs.Reviewer, Name: rs.Reviewer}
	if rs.Reviewer == run.item.AgentID && (js.Engine.Runtime != "" || js.Engine.Provider != "") {
		eng = js.Engine
	}
	if g.ResolveAgent != nil {
		if resolved := g.resolveFor(run.item, rs.Reviewer); resolved.Runtime != "" || resolved.Provider != "" {
			eng = resolved
		}
	}
	if len(eng.Models) > 0 {
		eng.Models = maps.Clone(eng.Models)
		for _, p := range rs.Refused {
			delete(eng.Models, p)
		}
		// The model that wrote the work does not review it.
		if wp, wm := js.writer(); eng.Picks() && wp != "" && strings.TrimSpace(eng.Models[wp]) == wm {
			delete(eng.Models, wp)
		}
		// In a Review again run a repair turn writes on this run's runtime:
		// once one has, that model does not review its own fix either.
		if js.WriterProvider != "" && js.CIRounds > 0 && eng.Picks() && strings.TrimSpace(eng.Models[js.Provider]) == js.Model {
			delete(eng.Models, js.Provider)
		}
	}
	// Reviews run on the review models, chosen after the writer's provider
	// is left out above (vap-52rg).
	eng = g.withReviewModels(eng)
	// A named model that does not work reviews as its medium-tier
	// substitute, never the model that wrote the work (vap-m8ue).
	eng = g.Models.Apply(eng, js.Provider, js.Model)
	broker := g.reviewBroker()
	if rs.Runtime == "" {
		rt, prov, model := harnesses.ResolveRuntime(eng, g.DefaultModel, broker.Available())
		if slices.Contains(rs.Refused, prov) {
			// An agent pinned to the provider that refused: its local fallback.
			rt, prov, model = harnesses.ResolveRuntime(harnesses.AgentEngine{Runtime: "auto", FallbackModel: eng.FallbackModel}, g.DefaultModel, false)
		}
		if prov == "local" && g.DefaultModel != "" {
			model = g.DefaultModel
		}
		rs.Runtime, rs.Provider, rs.Model = rt, prov, model
		run.vs.setStage(stageReview)
	}
	rt, prov, model := rs.Runtime, rs.Provider, rs.Model
	spec.Runtime, spec.Model, spec.BrokerURL, spec.BrokerToken = rt, model, "", ""
	spec.IdleTimeout = harnesses.ResolveIdleTimeout(eng, js.IdleTimeout)
	if spec.Env == nil {
		spec.Env = map[string]string{}
	}
	spec.Env["VAPULA_AGENT_ID"] = eng.Name
	if rt == "antigravity" || prov == "antigravity" {
		// The worker container is restarted with the sign-in mounted when
		// it was started without it (vap-tbsm).
		if dir := harnesses.AgyAuthDir(); dir != "" {
			spec.Env[harnesses.AgyAuthEnv] = dir
		}
	}
	if prov != "claude" && prov != "codex" {
		return spec, func() {}, nil
	}
	// Its own grant: a second grant under the worker's name would replace
	// the author's, which a repair round still needs. It is saved, so a
	// restart reattaches the reviewer with the same grant.
	if rs.GrantToken == "" {
		grant := reviewGrantName(js.WorkerName)
		tok, err := broker.Register(grant, prov, int((6 * time.Hour).Seconds()))
		if err != nil {
			return spec, func() {}, fmt.Errorf("broker grant failed: %w", err)
		}
		rs.Grant, rs.GrantToken = grant, tok
		run.vs.setStage(stageReview)
	}
	run.vs.secrets = append(run.vs.secrets, rs.GrantToken)
	spec.BrokerURL, spec.BrokerToken = broker.URL(), rs.GrantToken
	return spec, func() {
		broker.Revoke(rs.Grant)
		rs.Grant, rs.GrantToken = "", ""
	}, nil
}

// reviewBroker is the broker a reviewer's grant comes from.
func (g GitPipelineExecutor) reviewBroker() reviewGrants {
	if g.ReviewBroker != nil {
		return g.ReviewBroker
	}
	return adminGrants{harnesses.DefaultBrokerAdminClient("")}
}

type adminGrants struct{ harnesses.BrokerAdminClient }

func (a adminGrants) URL() string { return a.BrokerURL }

// reviewGrants is the part of the broker admin client a review uses.
type reviewGrants interface {
	Available() bool
	Register(worker, provider string, deadlineSec int) (string, error)
	Revoke(worker string)
	URL() string
}

// reviewGrantName is the broker grant name of a job's reviewer, in the
// broker's vapula-worker- form.
func reviewGrantName(worker string) string {
	id := worker[strings.LastIndex(worker, "-")+1:]
	return "vapula-worker-review-" + strings.ToLower(id)
}

// restoreReviewed puts the checkout back at sha, as the reviewer found it,
// and removes the verdict file; "" when it worked.
func (g GitPipelineExecutor) restoreReviewed(ctx context.Context, run *jobRun, sha string) string {
	_ = os.Remove(filepath.Join(run.repoDir, reviewResultFile))
	_ = os.Remove(filepath.Join(run.repoDir, reviewDiffFile))
	if out, err := runGit(ctx, run.repoDir, run.askpass, "reset", "-q", "--hard", sha); err != nil {
		return "git reset: " + out
	}
	if out, err := runGit(ctx, run.repoDir, run.askpass, "clean", "-fdq"); err != nil {
		return "git clean: " + out
	}
	return ""
}

// postReview puts the verdict on the PR and in the thread. A forge that
// cannot take the comment does not stop the job: the gate is the saved
// verdict.
func (g GitPipelineExecutor) postReview(ctx context.Context, run *jobRun, rs *reviewState) {
	body := reviewComment(rs)
	if c, ok := g.Forge.(adapters.PRCommenter); ok && run.vs.pr != nil {
		// Not past the window: a comment whose answer was lost posts again.
		_ = retryWhileForgeDown(withForgeWaitEnding(ctx), g.publishRetryWindow(), func() error {
			return c.CommentPR(ctx, run.js.ForgeOwner, run.js.RepoName, run.vs.pr.Number, body)
		})
	}
	if g.Store == nil || run.js.ThreadID == "" {
		return
	}
	id := fmt.Sprintf("review-%s-%d", run.js.RunTag, rs.Reviews)
	payload := map[string]any{
		"id": id, "type": "tool_call", "tool": "pr_review", "status": "completed",
		"output": body, "timestamp": time.Now().UTC().UnixMilli(),
	}
	raw, _ := json.Marshal(payload)
	seq, _ := g.Store.AddEvent(ctx, store.ThreadEvent{ThreadID: run.js.ThreadID, EventID: id, BodyJSON: string(raw)})
	if g.OnPublish != nil && seq > 0 {
		g.OnPublish(run.js.ThreadID, map[string]any{"type": "event", "seq": seq, "series": 0, "bead_seq": 0, "piece_id": "", "role": "", "event": payload})
	}
}

// reviewerProviderFailed handles a reviewer run its provider failed (a
// refused model or sign-in, a usage limit, an outage): the review moves to
// the reviewer's next provider, or local when none is left, up to
// maxReviewSwitches times. It reports whether the review runs again.
// verdictFrom is the review's verdict from its file or, when the file is
// missing or unusable, from the reviewer's final message: a repository's own
// hook can refuse the file (vap-wvlb), and the nonce shows the message is
// this review's. The problem named is the file's.
func verdictFrom(raw, final, nonce string) (reviewVerdict, string) {
	v, problem := judgeReview(raw, nonce)
	if problem == "" || strings.TrimSpace(final) == "" {
		return v, problem
	}
	if fv, fp := judgeReview(final, nonce); fp == "" {
		return fv, ""
	}
	return v, problem
}

// reviewerLeftNoVerdict moves a review whose reviewer finished without a
// usable verdict to another provider, as a provider failure does, and
// reports whether it will run again (vap-wvlb). The local model, or a
// review out of switches, stays where it is.
func (g GitPipelineExecutor) reviewerLeftNoVerdict(ctx context.Context, run *jobRun, rs *reviewState, problem string) bool {
	if rs.Provider == "" || rs.Provider == "local" || len(rs.Refused) >= maxReviewSwitches || len(rs.Failures) > maxReviewFailures {
		return false
	}
	rs.Failures = append(rs.Failures, harnesses.ProviderFailure{Provider: rs.Provider, Model: rs.Model, Outcome: harnesses.OutcomeCompleted,
		Detail: "no verdict: " + problem, At: time.Now().UTC()})
	g.recordPromptEvent(ctx, run.js.ThreadID, run.js.RunTag+fmt.Sprintf("-review%d", rs.Reviews), 1,
		fmt.Sprintf("The reviewer on %s (%s) finished without a usable verdict (%s); the review moves to another provider.",
			rs.Provider, cmpOr(rs.Model, "the default model"), problem))
	rs.Refused = append(rs.Refused, rs.Provider)
	rs.Runtime, rs.Provider, rs.Model, rs.Result = "", "", "", nil
	run.vs.setStage(stageReview)
	return true
}

// triedProviders names the providers a review already moved off, for the
// owner's line: ", after claude and codex", or "".
func triedProviders(rs *reviewState) string {
	if len(rs.Refused) == 0 {
		return ""
	}
	return ", after " + strings.Join(rs.Refused, " and ")
}

func (g GitPipelineExecutor) reviewerProviderFailed(ctx context.Context, run *jobRun, rs *reviewState, tag string, hRes harnesses.RunResult) bool {
	if !harnesses.IsProviderFailure(hRes.Outcome) || rs.Provider == "" || rs.Provider == "local" {
		return false
	}
	rs.Failures = append(rs.Failures, harnesses.ProviderFailure{Provider: rs.Provider, Model: rs.Model, Outcome: hRes.Outcome,
		Detail: tailText(hRes.ErrorDetail, 500), At: time.Now().UTC()})
	if hRes.Outcome == harnesses.OutcomeSignInFailed && g.ProviderSignedOut != nil {
		// Counted out for the fleet: the next review or job leaves it out
		// without spending a turn on it (vap-tbsm).
		g.ProviderSignedOut(rs.Provider)
	}
	if len(rs.Refused) >= maxReviewSwitches || len(rs.Failures) > maxReviewFailures {
		return false
	}
	if hRes.Outcome == harnesses.OutcomeModelRefused && g.Models != nil {
		g.Models.Refused(rs.Provider, rs.Model, hRes.ErrorDetail)
	}
	avoid := ""
	if rs.Provider == run.js.Provider {
		avoid = run.js.Model
	}
	if _, ok := g.Models.Use(rs.Provider, rs.Model, avoid); ok && hRes.Outcome == harnesses.OutcomeModelRefused && g.Models != nil {
		// The provider refused the model: the review runs again on the
		// provider's medium-tier model; with none it moves on below.
		g.recordPromptEvent(ctx, run.js.ThreadID, tag, 1, fmt.Sprintf("The reviewer's provider %s refused the model %s (%s); the review runs again on another model.",
			rs.Provider, cmpOr(rs.Model, "(the default)"), tailText(hRes.ErrorDetail, 300)))
		rs.Runtime, rs.Provider, rs.Model = "", "", ""
		run.vs.setStage(stageReview)
		return true
	}
	g.recordPromptEvent(ctx, run.js.ThreadID, tag, 1, fmt.Sprintf("The reviewer's provider %s failed (%s: %s); the review moves to another provider.",
		rs.Provider, hRes.Outcome, tailText(hRes.ErrorDetail, 300)))
	rs.Refused = append(rs.Refused, rs.Provider)
	rs.Runtime, rs.Provider, rs.Model = "", "", ""
	run.vs.setStage(stageReview)
	return true
}
