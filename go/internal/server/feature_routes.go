package server

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/jobs"
	"vapula.dev/vapula/internal/ownertext"
	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
	"vapula.dev/vapula/internal/teams"
)

func (s *Server) registerFeatureRoutes() {
	directSvc := jobs.DirectService{Store: s.store, Now: time.Now}
	teamEng := teams.Engine{Store: s.store, Now: time.Now}

	s.registerThreadRoutes(directSvc)
	s.registerJobAPIRoutes(directSvc)
	s.registerMaintenanceRoutes()
	s.registerProjectRoutes()
	s.registerRepoResolveRoute()

	s.mux.Handle("POST /api/threads", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Kind           string            `json:"kind"`
			Instruction    string            `json:"instruction"`
			Repos          []string          `json:"repos"`
			Pieces         []teams.PieceSpec `json:"pieces"`
			StandingTeamID string            `json:"standing_team_id"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return
		}
		repo := ""
		if len(body.Repos) > 0 {
			repo = body.Repos[0]
		}
		var th store.Thread
		var err error
		if body.Kind == "team" && len(body.Pieces) > 0 {
			th, err = directSvc.CreateTeamThread(r.Context(), repo, body.Instruction, body.StandingTeamID)
		} else if body.Kind == "team" {
			th, err = directSvc.SubmitTeam(r.Context(), repo, body.Instruction, body.StandingTeamID)
		} else {
			th, err = directSvc.SubmitDirect(r.Context(), "local", repo, body.Instruction, "inherit", "")
		}
		if err != nil {
			writeError(w, r, http.StatusBadRequest, err.Error(), "", nil)
			return
		}
		if len(body.Pieces) > 0 {
			_, _ = teamEng.EnqueuePieces(r.Context(), th.ID, body.Pieces)
		}
		writeJSON(w, http.StatusOK, map[string]any{"thread": s.threadToUI(th)})
	})))

	s.mux.Handle("GET /api/standing-teams", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, []any{})
	})))
}

func (s *Server) registerThreadRoutes(directSvc jobs.DirectService) {
	s.mux.Handle("GET /api/contacts/{contact}/threads", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		threads, err := s.store.ListThreadsByContact(r.Context(), r.PathValue("contact"))
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		out := make([]map[string]any, 0, len(threads))
		for _, th := range threads {
			out = append(out, s.threadToUI(th))
		}
		writeJSON(w, http.StatusOK, out)
	})))

	s.mux.Handle("POST /api/contacts/{contact}/threads", s.requireAuth(s.submitContactThread(directSvc)))

	s.mux.Handle("GET /api/threads/{id}", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		th, err := s.store.GetThread(r.Context(), r.PathValue("id"))
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		if th == nil {
			writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
			return
		}
		out := s.threadToUI(*th)
		if th.State == "queued" {
			// Why it has not started, so a dispatcher can tell waiting from broken.
			if qw, err := s.store.QueueWaitForThread(r.Context(), th.ID, th.Repo, threadExternalID(*th), s.AgentSlots(), s.UsageHolds(), time.Now()); err == nil && qw != nil {
				out["queue"] = qw
			}
		}
		if th.PRNumber > 0 {
			out["pr_state"] = s.prState(r.Context(), *th)
			out["review_again"] = s.reviewAgainOffered(r.Context(), *th) // vap-iu4c
		}
		if u := s.liveUsage(r.Context(), *th); u != nil {
			out["live_usage"] = u
		}
		out["messages"] = s.ownerMessages(r.Context(), th.ID)
		writeJSON(w, http.StatusOK, out)
	})))

	s.mux.Handle("DELETE /api/threads/{id}", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := s.store.DeleteThread(r.Context(), r.PathValue("id")); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})))

	s.mux.Handle("POST /api/threads/{id}/stop", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		th, err := s.store.GetThread(r.Context(), id)
		if err != nil || th == nil {
			writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
			return
		}
		// Record the stop first: a running job then writes its own end over
		// it, keeping its PR if it opened one.
		if err := s.store.UpdateThreadResult(r.Context(), id, "stopped", "stopped by operator", th.PRNumber, th.PRURL); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		if s.sessions != nil {
			s.sessions.Cancel(id)
		}
		// A running job ends at whatever stage it is in (verify, publish, CI
		// wait) and is not reattached after a restart; a job still waiting
		// for a slot never launches.
		if s.jobStops == nil || !s.jobStops.Stop(id) {
			if _, err := s.store.StopQueuedWorkItemForThread(r.Context(), id, th.Repo, threadExternalID(*th), time.Now()); err != nil {
				writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
				return
			}
		}
		if th, err = s.store.GetThread(r.Context(), id); err != nil || th == nil {
			writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
			return
		}
		writeJSON(w, http.StatusOK, s.threadToUI(*th))
	})))

	s.mux.Handle("POST /api/threads/{id}/release", s.requireAuth(http.HandlerFunc(s.handleThreadRelease)))
	s.mux.Handle("POST /api/threads/{id}/retry", s.requireAuth(http.HandlerFunc(s.handleThreadRetry)))
	s.mux.Handle("POST /api/threads/{id}/review-again", s.requireAuth(http.HandlerFunc(s.handleThreadReviewAgain)))
	s.mux.Handle("POST /api/threads/{id}/handoff", s.requireAuth(http.HandlerFunc(s.handleThreadHandoff)))

	s.mux.Handle("POST /api/threads/{id}/messages", s.requireAuth(http.HandlerFunc(s.handleThreadMessage)))

	s.mux.Handle("POST /api/threads/{id}/agent-messages", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		var body struct {
			To   string `json:"to"`
			Text string `json:"text"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || strings.TrimSpace(body.Text) == "" {
			writeError(w, r, http.StatusBadRequest, "text required", "text", nil)
			return
		}
		delivery := "next-run"
		if s.sessions != nil && s.sessions.Steer(id, body.Text) {
			delivery = "inbox"
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":       true,
			"messages": []map[string]any{{"id": 1, "to": body.To, "delivery": delivery}},
			"skipped":  []any{},
		})
	})))

	s.mux.Handle("GET /api/threads", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		threads, err := s.store.ListThreadsByKind(r.Context(), r.URL.Query().Get("kind"))
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		var own map[string]bool // a scoped client lists only its own jobs
		if c := requestClient(r); c.scoped() {
			if own, err = s.store.ThreadIDsOfClient(r.Context(), c.Name); err != nil {
				writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
				return
			}
		}
		out := make([]map[string]any, 0, len(threads))
		for _, th := range threads {
			if own == nil || own[th.ID] {
				out = append(out, s.threadToUI(th))
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{"threads": out})
	})))
}

func (s *Server) handleThreadMessage(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	var body struct {
		Text string `json:"text"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || strings.TrimSpace(body.Text) == "" {
		writeError(w, r, http.StatusBadRequest, "message text required", "text", nil)
		return
	}
	th, err := s.store.GetThread(r.Context(), id)
	if err != nil || th == nil {
		writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
		return
	}
	if releasedConflict(w, r, th) {
		return
	}
	// The message joins the thread only once it is delivered or queued: a
	// refused one is not shown as sent (vap-wbar.2).
	record := func(delivery string) {
		evID, evPayload, raw := ownerMessageEvent(body.Text, delivery, time.Now())
		seq, _ := s.store.AddEvent(r.Context(), store.ThreadEvent{ThreadID: id, EventID: evID, BodyJSON: raw})
		if seq > 0 {
			s.hub.Publish(id, map[string]any{"type": "event", "seq": seq, "series": 0, "bead_seq": 0, "piece_id": "", "role": "", "origin": "owner", "event": evPayload})
		}
	}
	if s.sessions != nil && s.sessions.Steer(id, body.Text) {
		record("delivered")
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "result": "delivered"})
		return
	}
	if th.Kind != "direct" {
		writeError(w, r, http.StatusConflict, "this job's agent is not taking messages right now; send it again while the job runs", "id", nil)
		return
	}
	// No session is running to take it: the job's next attempt carries it (vap-ygek.36).
	// Once the job's pull request merged or closed its branch is spent, and a message
	// would redo the job (vap-dk2e).
	if ps := s.prState(r.Context(), *th); ps == "merged" || ps == "closed" {
		if active, _ := s.store.ActiveExternalIDForThread(r.Context(), id, th.Repo, threadExternalID(*th)); active == "" {
			writeError(w, r, http.StatusConflict, "this job is finished: its pull request is "+ps+"; submit a new job instead", "id", nil)
			return
		}
	}
	prior, taken, err := s.store.AddFollowUpForThread(r.Context(), id, th.Repo, threadExternalID(*th), body.Text, time.Now())
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if !taken {
		why := "this job has no work item to carry the message"
		if prior == store.WorkStateDone {
			why = "this job is finished: its pull request merged; submit a new job instead"
		}
		writeError(w, r, http.StatusConflict, why, "id", nil)
		return
	}
	if prior == store.WorkStateDone || prior == store.WorkStateBlocked || prior == store.WorkStateNeedsOwner || prior == store.WorkStateFailed || prior == store.WorkStateHeld {
		_ = s.store.UpdateThreadResult(r.Context(), id, "queued", "", th.PRNumber, th.PRURL)
	}
	record("queued")
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "result": "queued"})
}

func (s *Server) handleThreadRetry(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	th, err := s.store.GetThread(r.Context(), id)
	if err != nil || th == nil {
		writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
		return
	}
	if releasedConflict(w, r, th) {
		return
	}
	startFrom, ok := s.retryStartFrom(w, r, th.Repo)
	if !ok {
		return
	}
	extID := threadExternalID(*th)
	now := time.Now()
	requeued, err := s.store.RequeueWorkItemForThread(r.Context(), id, th.Repo, extID, now)
	if err == nil && requeued && startFrom != "" {
		err = s.store.SetStartFromForThread(r.Context(), id, th.Repo, extID, startFrom)
	}
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if !requeued {
		body := map[string]any{
			"thread_id":   id,
			"contact":     th.Contact,
			"instruction": th.Instruction,
		}
		if startFrom != "" {
			body[store.StartFromKey] = startFrom
		}
		if th.BaseBranch != "" { // the base the job API client chose
			body["base_branch"] = th.BaseBranch
		}
		payload, _ := json.Marshal(body)
		_ = s.store.EnqueueWorkItem(r.Context(), store.WorkItem{
			ID:          "retry:" + id + ":" + now.UTC().Format("20060102T150405.000000000"),
			SourceKind:  "direct",
			Repo:        th.Repo,
			ExternalID:  id + "-retry-" + now.UTC().Format("150405"),
			AgentID:     th.Contact,
			Priority:    1,
			PayloadJSON: string(payload),
		}, now)
	}
	_ = s.store.UpdateThreadResult(r.Context(), id, "queued", "", th.PRNumber, th.PRURL)
	if updated, err := s.store.GetThread(r.Context(), id); err == nil && updated != nil {
		writeJSON(w, http.StatusOK, s.threadToUI(*updated))
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "state": "queued"})
}

func (s *Server) handleThreadHandoff(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	var body struct {
		Contact string `json:"contact"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || strings.TrimSpace(body.Contact) == "" {
		writeError(w, r, http.StatusBadRequest, "contact is required", "contact", nil)
		return
	}
	target := strings.TrimSpace(body.Contact)
	th, err := s.store.GetThread(r.Context(), id)
	if err != nil || th == nil {
		writeError(w, r, http.StatusNotFound, "thread not found", "id", nil)
		return
	}
	if releasedConflict(w, r, th) {
		return
	}
	extID := strings.TrimPrefix(id, "bead-")
	if prefix, _, ok := strings.Cut(th.Title, ": "); ok && strings.TrimSpace(prefix) != "" {
		extID = strings.TrimSpace(prefix)
	}
	now := time.Now()
	reassigned, err := s.store.ReassignWorkItemForThread(r.Context(), id, th.Repo, extID, target, now)
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if !reassigned {
		body := map[string]any{
			"thread_id":   id,
			"contact":     target,
			"instruction": th.Instruction,
		}
		if th.BaseBranch != "" { // the base the job API client chose
			body["base_branch"] = th.BaseBranch
		}
		payload, _ := json.Marshal(body)
		_ = s.store.EnqueueWorkItem(r.Context(), store.WorkItem{
			ID:          "handoff:" + id + ":" + now.UTC().Format("20060102T150405.000000000"),
			SourceKind:  "direct",
			Repo:        th.Repo,
			ExternalID:  id + "-handoff-" + now.UTC().Format("150405"),
			AgentID:     target,
			Priority:    1,
			PayloadJSON: string(payload),
		}, now)
	}
	if err := s.store.ReassignThread(r.Context(), id, target, "queued", ""); err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if updated, err := s.store.GetThread(r.Context(), id); err == nil && updated != nil {
		writeJSON(w, http.StatusOK, s.threadToUI(*updated))
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "contact": target, "state": "queued"})
}

func (s *Server) threadToUI(th store.Thread) map[string]any {
	var prNum any
	if th.PRNumber > 0 {
		prNum = th.PRNumber
	}
	var prURL any
	if th.PRURL != "" {
		prURL = th.PRURL
	}
	var repoURL any
	if th.Repo != "" {
		if strings.HasPrefix(strings.ToLower(th.Repo), "github.com/") {
			repoURL = "https://" + th.Repo
		} else if s.cfg.ForgeURL != "" {
			repoURL = strings.TrimRight(s.cfg.ForgeURL, "/") + "/" + th.Repo
		}
	}
	pastGate := th.PastGate
	if pastGate == "" {
		pastGate = "inherit"
	}
	uiState := th.State
	switch uiState {
	case "pr":
		uiState = "done"
	case "needs_owner":
		uiState = "needs-you"
	}
	deletable := th.State != "running" && th.State != "queued"
	// The latest agent run (vap-dqju.11): its model, and while its work is
	// checked or published, how far that got; the job page shows that as
	// "publishing".
	model, stage, verifyCommand := "", "", ""
	runs := []map[string]any{}
	kept := ""
	if s.store != nil {
		runs, kept = threadRuns(s.store, th.ID), s.store.ThreadKept(context.Background(), th.ID)
		if a, err := s.store.LatestAttempt(context.Background(), th.ID); err == nil && a != nil {
			model = a.Model
			if th.State == "running" && a.FinishedAt == "" && a.Stage != "" {
				uiState, stage, verifyCommand = "publishing", a.Stage, a.VerifyCommand
			}
		}
	}
	out := map[string]any{
		"id":              th.ID,
		"kind":            th.Kind,
		"contact":         th.Contact,
		"repo":            th.Repo,
		"title":           th.Title,
		"issue":           nil,
		"instruction":     th.Instruction,
		"state":           uiState,
		"reason":          th.Reason,
		"pr_number":       prNum,
		"pr_url":          prURL,
		"followups":       0,
		"repo_created":    th.RepoCreated,
		"created_at":      th.CreatedAt,
		"updated_at":      th.UpdatedAt,
		"readonly":        false,
		"planner":         "",
		"bead_seq":        0,
		"beads":           []any{},
		"bead_plans":      []any{},
		"messages":        []any{},
		"pieces":          []any{},
		"reviews":         []any{},
		"past_usage_gate": pastGate,
		"deletable":       deletable,
		"repo_url":        repoURL,
		"ticket_bead":     th.TicketBead,
		"api_client":      apiClientOrNil(th.Client),
		"version":         th.Version,
		"activity":        s.threadActivity(th),
		"model":           model,
		"runs":            runs,
		"kept":            kept,
		"stage":           stage,
		"verify_command":  verifyCommand,
	}
	// Always set, so a page that merges a newer copy of the job over the one
	// it holds drops a hand-off the job has since left.
	out["stop_route"] = nil
	if route := s.stopRouteUI(context.Background(), th); route != nil {
		// An agent or the job's sender has it, not the owner (vap-wulp): the
		// page says what happened, and asks the owner to do nothing.
		out["stop_route"] = route
		out["summary"], out["summary_cue"] = ownertext.Outcome(s.threadFacts(context.Background(), th)), ownertext.CueFYI
	} else if summary, cue := s.ownerSummary(context.Background(), th); summary != "" {
		out["summary"], out["summary_cue"] = summary, cue
	}
	if th.Kind == "team" {
		teamObj, pieces := s.buildTeamUI(th)
		out["team"] = teamObj
		out["pieces"] = pieces
	}
	if th.ReleasedBranch != "" {
		out["released_branch"] = th.ReleasedBranch
	}
	return out
}

func (s *Server) threadActivity(th store.Thread) map[string]any {
	if s.store == nil {
		return map[string]any{"last_event_at": nil, "tool": nil}
	}
	ev, err := s.store.LatestThreadEventExcept(context.Background(), th.ID, scheduler.CheckinEventPrefix)
	if err != nil || ev == nil {
		return map[string]any{"last_event_at": nil, "tool": nil}
	}
	var lastAt any
	if ev.CreatedAt != "" {
		lastAt = ev.CreatedAt
	}
	var activeTool any
	var body map[string]any
	if json.Unmarshal([]byte(ev.BodyJSON), &body) == nil {
		if st, _ := body["status"].(string); st == "in_progress" || st == "pending" {
			if tool, _ := body["tool"].(string); tool != "" {
				activeTool = tool
			}
		}
	}
	return map[string]any{"last_event_at": lastAt, "tool": activeTool}
}

func (s *Server) buildTeamUI(th store.Thread) (map[string]any, []map[string]any) {
	items, _ := s.store.ListWorkItemsByEpic(context.Background(), th.ID)
	prefix := "team:" + th.ID + ":"
	builderSet := map[string]bool{}
	pieces := make([]map[string]any, 0, len(items))
	for _, w := range items {
		var pm map[string]any
		_ = json.Unmarshal([]byte(w.PayloadJSON), &pm)
		pid, _ := pm["piece_id"].(string)
		if pid == "" {
			pid = strings.TrimPrefix(w.ID, prefix)
		}
		title, _ := pm["title"].(string)
		desc, _ := pm["description"].(string)
		deps := make([]string, 0, len(w.DependsOn))
		for _, d := range w.DependsOn {
			deps = append(deps, strings.TrimPrefix(d, prefix))
		}
		pState := "pending"
		switch w.State {
		case store.WorkStateRunning:
			pState = "building"
		case store.WorkStateDone:
			pState = "done"
		case store.WorkStateFailed, store.WorkStateNeedsOwner:
			pState = "stuck"
		}
		agent := w.AgentID
		if agent == "" {
			agent = "local"
		}
		builderSet[agent] = true
		pieces = append(pieces, map[string]any{
			"id":            pid,
			"repo":          w.Repo,
			"title":         title,
			"description":   desc,
			"acceptance":    "",
			"builder":       agent,
			"depends_on":    deps,
			"state":         pState,
			"note":          w.ErrorDetail,
			"branch":        "vapula/" + strings.ToLower(strings.ReplaceAll(w.ExternalID, ":", "-")),
			"pr_number":     nil,
			"pr_url":        "",
			"review_rounds": 0,
			"rebases":       0,
		})
	}
	builders := make([]string, 0, len(builderSet))
	for b := range builderSet {
		builders = append(builders, b)
	}
	if len(builders) == 0 {
		builders = []string{"local"}
	}
	teamObj := map[string]any{
		"lead":           "local",
		"builders":       builders,
		"piece_reviewer": "local",
		"final_reviewer": "local",
		"max_parallel":   2,
	}
	return teamObj, pieces
}

// threadExternalID is the work item external id of a thread: a bead
// thread's bead id (from its "<id>: title"), else the thread id less any
// "bead-" prefix.
func threadExternalID(th store.Thread) string {
	if prefix, _, ok := strings.Cut(th.Title, ": "); ok && strings.TrimSpace(prefix) != "" {
		return strings.TrimSpace(prefix)
	}
	return strings.TrimPrefix(th.ID, "bead-")
}

// submitContactThread queues a direct job for an agent, within a scoped
// client's agents, repos and max_open_jobs.
func (s *Server) submitContactThread(directSvc jobs.DirectService) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Repo        string `json:"repo"`
			Instruction string `json:"instruction"`
			PastGate    string `json:"past_usage_gate"`
			// Large is submit_job's large (large_budget.go).
			Large bool `json:"large"`
			// StartFrom is a branch of repo the job starts from (vap-oedy).
			StartFrom string `json:"start_from"`
			// Drill marks a test run (store.DrillKey).
			Drill bool `json:"drill"`
			// OwnerAsked is why the owner asked for the job (store.UsageMark).
			OwnerAsked string `json:"owner_asked"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return
		}
		if body.OwnerAsked != "" && requestClient(r).scoped() {
			writeError(w, r, http.StatusForbidden, ownerAskedRefusal, "owner_asked", nil)
			return
		}
		repo := strings.TrimSpace(body.Repo)
		newRepo := repo == "" || !strings.Contains(repo, "/")
		contact := r.PathValue("contact")
		if why := requestClient(r).submitRefusal(contact, repo, newRepo); why != "" {
			writeError(w, r, http.StatusForbidden, why, "", nil)
			return
		}
		if body.StartFrom != "" {
			status, msg := s.checkStartFrom(r, repo, body.StartFrom)
			if newRepo {
				status, msg = http.StatusBadRequest, "start_from needs an existing repository"
			}
			if status != 0 {
				writeError(w, r, status, msg, store.StartFromKey, nil)
				return
			}
		}
		// A new repository has no beads yet.
		sizeL := !newRepo && s.namesLargeBead(r.Context(), repo, body.Instruction)
		var large *largeBudget
		if s.isLargeJob(contact, body.Large, sizeL) {
			s.largeMu.Lock() // before submitMu
			defer s.largeMu.Unlock()
			if large = s.admitLargeREST(w, r, contact); large == nil {
				return
			}
		}
		if c := requestClient(r); c.scoped() {
			s.submitMu.Lock()
			defer s.submitMu.Unlock()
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
		created := false
		if newRepo {
			createdRepo, made, err := s.ensureRepo(r.Context(), repo, body.Instruction)
			if err != nil {
				writeError(w, r, http.StatusBadGateway, "create repository failed: "+err.Error(), "repo", nil)
				return
			}
			repo, created = createdRepo, made
		}
		th, err := directSvc.SubmitDirectJob(r.Context(), jobs.DirectJob{Contact: contact, Repo: repo, Instruction: body.Instruction,
			PastGate: body.PastGate, Client: clientName(r), StartFrom: body.StartFrom, Drill: body.Drill,
			OwnerAsked: usageReason(body.OwnerAsked), Basic: s.basicClient(clientName(r))})
		if err != nil {
			writeError(w, r, http.StatusBadRequest, err.Error(), "", nil)
			return
		}
		if created && s.store != nil {
			// The job page marks the repository new and links to it once
			// merged (vap-wbar.6).
			if err := s.store.MarkRepoCreated(r.Context(), th.ID, repo); err != nil {
				writeError(w, r, http.StatusInternalServerError, "could not record the created repository: "+err.Error(), "", nil)
				return
			}
			th.RepoCreated = true
		}
		view := s.threadToUI(th)
		if large != nil {
			if err := s.countLarge(r.Context(), th.ID, large); err != nil {
				writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
				return
			}
			view["large_budget"] = large
		}
		writeJSON(w, http.StatusOK, view)
	})
}

// liveUsage is the running worker's broker grant usage, for the thread's
// live usage bar; nil when no frontier worker runs for it.
func (s *Server) liveUsage(ctx context.Context, th store.Thread) *harnesses.LiveUsage {
	switch th.State {
	case "starting", "planning", "running":
	default:
		return nil
	}
	ext, err := s.store.ActiveExternalIDForThread(ctx, th.ID, th.Repo, threadExternalID(th))
	if err != nil || ext == "" {
		return nil
	}
	u, err := s.broker.Usage(harnesses.WorkerName(ext))
	if err != nil {
		return nil
	}
	return u
}

// apiClientOrNil is the thread's submitting API client for the UI's
// "via <client>" mark, or null for the owner's and the fleet's threads.
func apiClientOrNil(client string) any {
	if client == "" {
		return nil
	}
	return client
}
