package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"unicode/utf8"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/jobs"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// ownerAskedRefusal answers a scoped client that sends owner_asked: work a
// bot, automation or schedule starts may not carry the owner's mark.
const ownerAskedRefusal = "owner_asked is the owner's"

// ownerOnlyFields checks the job fields only an owner token may use, and
// makes an absent past_usage_gate "inherit". False means it has answered.
func ownerOnlyFields(w http.ResponseWriter, r *http.Request, c *hostconfig.VapulaAPIClient, pastGate *string, ownerAsked string) bool {
	switch *pastGate {
	case "":
		*pastGate = "inherit"
	case "inherit", "off":
	case "on":
		if c.Scoped() {
			writeError(w, r, http.StatusForbidden, "past_usage_gate on is the owner's", "past_usage_gate", nil)
			return false
		}
	default:
		writeError(w, r, http.StatusBadRequest, "past_usage_gate must be inherit, on or off", "past_usage_gate", nil)
		return false
	}
	if ownerAsked != "" && c.Scoped() {
		writeError(w, r, http.StatusForbidden, ownerAskedRefusal, "owner_asked", nil)
		return false
	}
	return true
}

// The bearer-token job API (vap-ygek.10; docs/job-api.md), ported from the
// retired Python controller only as far as its callers use it: Ancilla's
// orchestrator and the operation map list jobs and agents and submit direct
// jobs carrying a work order (handoff: true); bin/vapula agents lists agents.
// Team and goal jobs, callbacks and new_repo were not ported.

const maxInstruction = 8000

func (s *Server) registerJobAPIRoutes(directSvc jobs.DirectService) {
	s.mux.Handle("GET /api/v1/agents", s.requireAuth(http.HandlerFunc(s.handleAPIAgents)))
	s.mux.Handle("GET /api/v1/jobs", s.requireAuth(http.HandlerFunc(s.handleAPIJobs)))
	s.mux.Handle("POST /api/v1/jobs", s.requireAuth(s.handleAPIJobCreate(directSvc)))
	s.registerUsageGuardRoute()
	s.registerLargeBudgetRoute()
}

// apiAgentTier is "local" for an agent on the local model, else "frontier".
func apiAgentTier(a AgentSettings) string {
	if strings.EqualFold(a.Engine.Provider, "local") {
		return "local"
	}
	return "frontier"
}

func hasMode(a AgentSettings, mode string) bool {
	for _, m := range a.Modes {
		if m == mode {
			return true
		}
	}
	return false
}

// apiAgents are the agents the request's client may name as contact, in
// its contacts order (every agent for the owner).
func (s *Server) apiAgents(r *http.Request) ([]AgentSettings, error) {
	cfg, err := s.settings.Load()
	if err != nil {
		return nil, err
	}
	c := requestClient(r)
	if !c.Scoped() {
		return cfg.Agents, nil
	}
	byID := map[string]AgentSettings{}
	for _, a := range cfg.Agents {
		byID[a.ID] = a
	}
	var out []AgentSettings
	for _, id := range c.Contacts {
		if a, ok := byID[id]; ok {
			out = append(out, a)
		}
	}
	return out, nil
}

// handleAPIAgents is GET /api/v1/agents: {"agents": [...], "free_workers": n}.
func (s *Server) handleAPIAgents(w http.ResponseWriter, r *http.Request) {
	agents, err := s.apiAgents(r)
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	running, err := s.store.ActiveAgentCounts(r.Context())
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	slots := s.AgentSlots()
	withArchived := r.URL.Query().Get("archived") == "true"
	out := make([]map[string]any, 0, len(agents))
	free := 0
	for _, a := range agents {
		if a.Archived && !withArchived {
			continue
		}
		n := running[a.ID]
		limit, ok := slots[a.ID]
		if !ok {
			limit = slots["*"]
		}
		waiting := ""
		switch {
		case a.Archived:
			waiting = "archived"
		case !hasMode(a, "direct"):
			waiting = "works tickets only"
		case limit > 0 && n >= limit:
			waiting = fmt.Sprintf("all %d of its slots are in use", limit)
		}
		if !a.Archived && hasMode(a, "direct") && limit > n {
			free += limit - n
		}
		var provider any
		if p := strings.ToLower(a.Engine.Provider); p == "claude" || p == "codex" || p == "antigravity" {
			provider = p
		}
		engine := a.Engine.Runtime
		if a.Engine.Provider == "codex" {
			engine = "codex"
		}
		modes := a.Modes
		if modes == nil {
			modes = []string{}
		}
		handle := a.Handle
		if handle == "" {
			handle = a.ID
		}
		out = append(out, map[string]any{
			"id": a.ID, "name": a.Name, "handle": handle, "tier": apiAgentTier(a), "provider": provider,
			"engine": engine, "modes": modes, "archived": a.Archived, "running": n,
			"available": waiting == "", "waiting": waiting,
		})
	}
	writeJSON(w, http.StatusOK, map[string]any{"agents": out, "free_workers": free})
}

// apiJobState is a thread's state in the job API's words. A thread that
// ended with a pull request reads as that pull request's state: pr-open,
// merged, or needs-you once it was closed unmerged.
func apiJobState(th store.Thread, prState string) string {
	switch th.State {
	case "pr":
		switch prState {
		case "merged":
			return "merged"
		case "closed":
			return "needs-you"
		}
		return "pr-open"
	case "needs_owner":
		return "needs-you"
	case "held":
		return "queued"
	}
	return th.State
}

// apiJobOpen reports whether a job in thread state is still to run: queued,
// held for room, or running.
func apiJobOpen(state string) bool {
	return state == "queued" || state == "held" || state == "running"
}

// apiJob is the job body: the fields docs/job-api.md lists for a job.
func (s *Server) apiJob(ctx context.Context, th store.Thread, prState string) map[string]any {
	var prNum, prURL, ps, ref any
	if th.PRNumber > 0 {
		prNum, ps = th.PRNumber, prState
	}
	if th.PRURL != "" {
		prURL = th.PRURL
	}
	if th.ClientRef != "" {
		ref = th.ClientRef
	}
	pastGate := th.PastGate
	if pastGate == "" {
		pastGate = "inherit"
	}
	var branch any
	if th.Kind == "direct" && th.State != "queued" {
		branch = scheduler.BranchName(th.ID)
	}
	job := map[string]any{
		"id": th.ID, "kind": th.Kind, "contact": th.Contact, "repo": th.Repo, "state": apiJobState(th, prState),
		"done": !apiJobOpen(th.State), "reason": th.Reason, "kept": s.store.ThreadKept(ctx, th.ID),
		"pr_number": prNum, "pr_url": prURL, "pr_state": ps, "branch": branch, "summary": nil,
		"client_ref": ref, "past_usage_gate": pastGate,
		"created_at": th.CreatedAt, "updated_at": th.UpdatedAt, "url": nil,
	}
	if th.BaseBranch != "" {
		job["base_branch"] = th.BaseBranch
	}
	if th.State == "running" {
		job["last_activity_at"], job["last_activity"] = s.lastActivity(ctx, th.ID)
		job["checkin"] = s.latestCheckin(ctx, th.ID)
	}
	if link := s.threadURL(th); link != "" {
		job["url"] = link
	}
	return job
}

// apiJobs builds the bodies of threads, asking the forge for each pull
// request's state at the same time.
func (s *Server) apiJobs(r *http.Request, threads []store.Thread) []map[string]any {
	states := make([]string, len(threads))
	var wg sync.WaitGroup
	for i, th := range threads {
		if th.PRNumber <= 0 {
			continue
		}
		wg.Add(1)
		go func(i int, th store.Thread) {
			defer wg.Done()
			states[i] = s.prState(r.Context(), th)
		}(i, th)
	}
	wg.Wait()
	out := make([]map[string]any, 0, len(threads))
	for i, th := range threads {
		out = append(out, s.apiJob(r.Context(), th, states[i]))
	}
	return out
}

// handleAPIJobs is GET /api/v1/jobs: the client's own jobs (every job for
// the owner), newest first. ?done=true|false filters, ?limit= caps (1-100,
// default 20).
func (s *Server) handleAPIJobs(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	f := store.APIJobFilter{Limit: 20}
	if c := requestClient(r); c.Scoped() {
		f.Client = c.Name
	} else {
		f.All = true
	}
	switch q.Get("done") {
	case "":
	case "true", "false":
		done := q.Get("done") == "true"
		f.Done = &done
	default:
		writeError(w, r, http.StatusBadRequest, "done must be true or false", "done", nil)
		return
	}
	if l := q.Get("limit"); l != "" {
		n, err := strconv.Atoi(l)
		if err != nil || n < 1 || n > 100 {
			writeError(w, r, http.StatusBadRequest, "limit must be 1-100", "limit", nil)
			return
		}
		f.Limit = n
	}
	threads, err := s.store.ListAPIJobs(r.Context(), f)
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"jobs": s.apiJobs(r, threads)})
}

type apiJobRequest struct {
	Kind        string `json:"kind"`
	Contact     string `json:"contact"`
	Tier        string `json:"tier"`
	Repo        string `json:"repo"`
	Instruction string `json:"instruction"`
	ClientRef   string `json:"client_ref"`
	Handoff     bool   `json:"handoff"`
	BaseBranch  string `json:"base_branch"`
	// StartFrom is a branch of repo the job starts from (vap-oedy).
	StartFrom string `json:"start_from"`
	// Drill marks a test run: its end reaches only the submitter (store.DrillKey).
	Drill         bool   `json:"drill"`
	PastUsageGate string `json:"past_usage_gate"`
	OwnerAsked    string `json:"owner_asked"`
	// Large marks a large job, counted against the day's large-job budget
	// (large_budget.go); it must name a frontier agent.
	Large bool `json:"large"`
}

// validBranchName is a conservative git branch name check; the forge then
// says whether the branch exists.
var validBranchName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$`)

// unknownFieldRe pulls the name out of encoding/json's unknown field error.
var unknownFieldRe = regexp.MustCompile(`unknown field "([^"]+)"`)

// handleAPIJobCreate is POST /api/v1/jobs: queue a direct job. A repeated
// client_ref returns the job it already made with 200; a new job is 201.
func (s *Server) handleAPIJobCreate(directSvc jobs.DirectService) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c := requestClient(r)
		if c.Scoped() && c.MaySubmitJobs != nil && !*c.MaySubmitJobs {
			writeError(w, r, http.StatusForbidden, "this token may not submit jobs", "", nil)
			return
		}
		var body apiJobRequest
		dec := json.NewDecoder(io.LimitReader(r.Body, 1<<20))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&body); err != nil {
			if m := unknownFieldRe.FindStringSubmatch(err.Error()); m != nil {
				writeError(w, r, http.StatusBadRequest, m[1]+" is not supported by this job API", m[1], nil)
				return
			}
			writeError(w, r, http.StatusBadRequest, "body must be a JSON object: "+err.Error(), "", nil)
			return
		}
		if body.Kind != "" && body.Kind != "direct" {
			writeError(w, r, http.StatusBadRequest, "only direct jobs are supported", "kind", nil)
			return
		}
		repo := strings.TrimSpace(body.Repo)
		if !strings.Contains(repo, "/") {
			writeError(w, r, http.StatusBadRequest, "repo must be owner/name", "repo", nil)
			return
		}
		if n := utf8.RuneCountInString(strings.TrimSpace(body.Instruction)); n == 0 || n > maxInstruction {
			writeError(w, r, http.StatusBadRequest, fmt.Sprintf("instruction must be 1-%d characters", maxInstruction), "instruction", nil)
			return
		}
		ref := body.ClientRef
		if len(ref) > jobs.WorkIDLimit || !printableRef(ref) {
			writeError(w, r, http.StatusBadRequest, fmt.Sprintf("client_ref must be a printable string of at most %d characters", jobs.WorkIDLimit), "client_ref", nil)
			return
		}
		var order *jobs.WorkOrder
		if body.Handoff {
			var err error
			order, err = jobs.ExtractWorkOrder(body.Instruction)
			var woErr *jobs.WorkOrderError
			switch {
			case errors.As(err, &woErr):
				writeError(w, r, http.StatusBadRequest, woErr.Message, woErr.Field, nil)
				return
			case order == nil:
				writeError(w, r, http.StatusBadRequest, "handoff: true requires a fenced json opmodel-handoff work order", "handoff", nil)
				return
			case ref != "" && ref != order.WorkID:
				writeError(w, r, http.StatusBadRequest, "client_ref must match handoff work_id", "client_ref", nil)
				return
			}
			ref = order.WorkID
		}
		if !ownerOnlyFields(w, r, c, &body.PastUsageGate, body.OwnerAsked) {
			return
		}
		if body.BaseBranch != "" && (!validBranchName.MatchString(body.BaseBranch) || strings.Contains(body.BaseBranch, "..")) {
			writeError(w, r, http.StatusBadRequest, "base_branch must be a valid Git branch name", "base_branch", nil)
			return
		}

		// Scope first, so the branch check cannot probe other repositories.
		if c.Scoped() && !c.AllowsRepo(repo) {
			writeError(w, r, http.StatusForbidden, "this token may not work in "+repo, "", nil)
			return
		}
		// Asked before the lock, so a slow forge holds up no other client.
		if body.BaseBranch != "" {
			if status, msg := s.checkBaseBranch(r, repo, body.BaseBranch); status != 0 {
				writeError(w, r, status, msg, "base_branch", nil)
				return
			}
		}
		if status, msg := s.checkStartFrom(r, repo, body.StartFrom); status != 0 {
			writeError(w, r, status, msg, store.StartFromKey, nil)
			return
		}

		// Asked before the locks too: it runs bd.
		sizeL := s.namesLargeBead(r.Context(), repo, body.Instruction)

		// The client_ref lookup, the open-job count and the insert are one
		// step, so a resent POST never makes a second job.
		if body.Large || sizeL { // before submitMu, the order every large submit takes them in
			s.largeMu.Lock()
			defer s.largeMu.Unlock()
		}
		s.submitMu.Lock()
		defer s.submitMu.Unlock()
		replaces := ""
		if existing, err := s.store.ThreadByClientRef(r.Context(), clientName(r), ref); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		} else if existing != nil {
			if order == nil || !reissuedHandoff(*existing, order) {
				writeJSON(w, http.StatusOK, s.apiJobs(r, []store.Thread{*existing})[0])
				return
			}
			replaces = existing.ID
		}
		contact, why := s.apiContact(r, body.Contact, body.Tier)
		if why != "" {
			writeError(w, r, http.StatusBadRequest, why, "contact", nil)
			return
		}
		if why := c.SubmitRefusal(contact, repo, false); why != "" {
			writeError(w, r, http.StatusForbidden, why, "", nil)
			return
		}
		var large *largeBudget
		if s.isLargeJob(contact, body.Large, sizeL) {
			if large = s.admitLargeREST(w, r, contact); large == nil {
				return
			}
		}
		if c.Scoped() {
			open, limit, err := s.openJobs(r, c)
			if err != nil {
				writeError(w, r, http.StatusInternalServerError, "could not count this token's open jobs: "+err.Error(), "", nil)
				return
			}
			if open >= limit {
				writeOpenJobsRefusal(w, r, c.Name, open, limit)
				return
			}
		}
		th, err := directSvc.SubmitDirectJob(r.Context(), jobs.DirectJob{
			Contact: contact, Repo: repo, Instruction: body.Instruction, PastGate: body.PastUsageGate,
			Client: clientName(r), OwnerAsked: usageReason(body.OwnerAsked), Basic: s.basicClient(clientName(r)), ClientRef: ref, BaseBranch: body.BaseBranch, Handoff: body.Handoff, StartFrom: body.StartFrom, Drill: body.Drill,
			ReplacesThread: replaces,
		})
		if err != nil {
			writeError(w, r, http.StatusBadRequest, err.Error(), "", nil)
			return
		}
		s.writeCreatedJob(w, r, th, large)
	})
}

// reissuedHandoff reports whether order re-issues the work of an earlier
// job that was stopped or failed, under a new approval: that starts a new
// job, which takes over the client_ref.
func reissuedHandoff(existing store.Thread, order *jobs.WorkOrder) bool {
	if existing.State != "stopped" && existing.State != "failed" {
		return false
	}
	old, err := jobs.ExtractWorkOrder(existing.Instruction)
	return err != nil || old == nil || old.ApprovalID != order.ApprovalID
}

// apiContact is the agent a submission runs on: contact, or without one the
// first agent of tier the client may use. why says what is wrong.
func (s *Server) apiContact(r *http.Request, contact, tier string) (string, string) {
	agents, err := s.apiAgents(r)
	if err != nil {
		return "", err.Error()
	}
	for _, a := range agents {
		usable := !a.Archived && hasMode(a, "direct")
		if contact != "" && a.ID == contact {
			if !usable {
				return "", "agent " + contact + " does not take direct jobs"
			}
			return contact, ""
		}
		if contact == "" && tier != "" && usable && apiAgentTier(a) == tier {
			return a.ID, ""
		}
	}
	switch {
	case contact != "":
		if c := requestClient(r); c.Scoped() && !c.AllowsContact(contact) {
			return "", "this token may not use agent " + contact
		}
		return "", "unknown agent " + contact
	case tier != "":
		return "", "no agent of tier " + tier + " takes direct jobs for this token"
	}
	return "", "contact or tier is required"
}

// checkBaseBranch asks the forge whether branch exists in repo: 400 when it
// does not, 503 when the forge cannot say.
func (s *Server) checkBaseBranch(r *http.Request, repo, branch string) (int, string) {
	return s.checkBranch(r, repo, branch, "base_branch", "base branch")
}

// checkBranch says whether branch exists in repo; field and what name it
// in the refusal.
func (s *Server) checkBranch(r *http.Request, repo, branch, field, what string) (int, string) {
	bc, ok := s.forge.(adapters.BranchChecker)
	if !ok {
		return http.StatusServiceUnavailable, "this forge cannot check " + field
	}
	target, err := adapters.ParseRepoTarget(repo, "", "", "")
	if err != nil {
		return http.StatusBadRequest, err.Error()
	}
	exists, err := bc.BranchExists(r.Context(), target.ForgeOwner(), target.Name, branch)
	switch {
	case err != nil:
		return http.StatusServiceUnavailable, fmt.Sprintf("could not verify %s %q in %s", what, branch, repo)
	case !exists:
		return http.StatusBadRequest, fmt.Sprintf("unknown %s %q in %s", what, branch, repo)
	}
	return 0, ""
}

func printableRef(s string) bool {
	for _, r := range s {
		if r < 0x20 || r == 0x7f {
			return false
		}
	}
	return utf8.ValidString(s)
}

// admitLargeREST is today's large-job budget when contact may take one more
// large job; otherwise it writes the refusal and returns nil.
func (s *Server) admitLargeREST(w http.ResponseWriter, r *http.Request, contact string) *largeBudget {
	b, why, err := s.admitLarge(r.Context(), contact)
	switch {
	case why != "":
		writeError(w, r, http.StatusBadRequest, why, "large", nil)
		return nil
	case err != nil:
		writeError(w, r, http.StatusInternalServerError, "could not read the large-job budget: "+err.Error(), "", nil)
		return nil
	case b.Remaining <= 0:
		writeLargeBudgetRefusal(w, r, b)
		return nil
	}
	return &b
}

// writeCreatedJob writes th as created (201), counting it against large
// when it is a large job.
func (s *Server) writeCreatedJob(w http.ResponseWriter, r *http.Request, th store.Thread, large *largeBudget) {
	job := s.apiJob(r.Context(), th, "")
	if large != nil {
		if err := s.countLarge(r.Context(), th.ID, large); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		job["large_budget"] = large
	}
	writeJSON(w, http.StatusCreated, job)
}
