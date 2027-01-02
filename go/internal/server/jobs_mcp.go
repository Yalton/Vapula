package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"

	"vapula.dev/vapula/internal/coord"
	"vapula.dev/vapula/internal/scheduler"
)

// The jobs MCP (POST /mcp) lets other agents dispatch work to the fleet. Each
// tool is a thin wrapper: it replays the caller's request, with the caller's
// own Authorization and Cookie headers, onto the matching vapulad HTTP route
// in-process, so validation, auth and side effects stay in one place.

const jobsMCPInstructions = "Dispatch coding jobs to the Vapula agent fleet and follow them to a pull request. " +
	"submit_job queues a task in one repository (or a new one with new_repo); job_status shows its state, " +
	"branch and PR; send_message steers it (a running job gets the text at once, a finished one runs again); " +
	"stop_job stops it; list_jobs lists recent jobs. handoff_project enrolls a repository's beads epics so the " +
	"fleet works them in order; list_beads and show_bead read a repository's beads; create_bead, add_label and note_bead write them. A client token sees and acts only on the jobs it submitted, within the agents and " +
	"repositories its api_clients entry allows; the owner sees every job."

var jobIDSchema = map[string]any{"type": "string", "description": "The job id submit_job returned, e.g. d-3f2a9c"}

func jobsMCPTools() []map[string]any {
	obj := func(props map[string]any, required ...string) map[string]any {
		s := map[string]any{"type": "object", "properties": props, "additionalProperties": false}
		if len(required) > 0 {
			s["required"] = required
		}
		return s
	}
	str := func(desc string) map[string]any { return map[string]any{"type": "string", "description": desc} }
	return append([]map[string]any{
		{
			"name":  "submit_job",
			"title": "Submit a fleet job",
			"description": "Queue a coding task. The agent works on a branch in the repository and opens a pull request. " +
				"Give repo as owner/name, or set new_repo true and give repo as the new repository's name (or leave it " +
				"empty to name it from the task). Returns the job (see job_status).",
			"inputSchema": obj(map[string]any{
				"repo":       str("owner/name of an existing repository, or the new repository's name with new_repo"),
				"new_repo":   map[string]any{"type": "boolean", "description": "Create a new repository for this job"},
				"task":       str("What to do, in plain words"),
				"contact":    str("Agent id to run it (default local); see GET /api/contacts"),
				"drill":      map[string]any{"type": "boolean", "description": "A test run: its end reaches no owner Inbox, page or fault bead; read it with job_status"},
				"start_from": str("A branch of repo to start from, such as saved earlier work; Vapula fetches it for the worker. The job still works on its own branch"),
				"owner_asked": str("Only when the owner asked for this job: what they asked for, in a few words. " +
					"It then passes Claude's weekly usage line (not the five-hour line) and the start is logged. " +
					"Leave it out for work an automation, a schedule or another bot started on its own. " +
					"Only an owner token may set it; a scoped token is refused"),
				"large": map[string]any{"type": "boolean", "description": "A large job: counted against the day's large-job budget " +
					"(see large_job_budget) and refused with large_budget_exhausted past it. Needs a frontier agent (frontier, Nova) as contact. A frontier job whose task names a size:l bead (a bead: <id> line) counts as large without it"},
			}, "task"),
		},
		{
			"name":        "large_job_budget",
			"title":       "Large-job budget",
			"description": "Today's budget for large jobs: daily_cap scaled by the frontier providers' usage (budget), used_today, remaining, and next_day_at when it renews. The same object as GET /api/v1/large-jobs/budget.",
			"inputSchema": obj(map[string]any{}),
		},
		{
			"name":        "job_status",
			"title":       "Job status",
			"description": "The job's state (queued, running, done, blocked — it ended with no commit and no pull request, waiting on an owner or supervisor — failed, stopped, needs-you, ...), done (true once it is neither queued nor running), its branch, PR url, pr_state (open, merged, closed or unknown when the forge cannot be read; null without a PR) and reason. A queued job also has queue: why it has not started (blocker slots, dependencies or lock; reason in words; running and slots of its agent; ahead, the jobs for that agent queued before it).",
			"inputSchema": obj(map[string]any{"job_id": jobIDSchema}, "job_id"),
		},
		{
			"name":        "send_message",
			"title":       "Message a job",
			"description": "Steer a job: a running agent gets the text at once; otherwise the job's next attempt carries it, and a finished or stalled job runs again, continuing its pull request's branch. Refused for a finished job whose pull request merged or closed: submit a new job instead.",
			"inputSchema": obj(map[string]any{"job_id": jobIDSchema, "text": str("The message")}, "job_id", "text"),
		},
		{
			"name":        "stop_job",
			"title":       "Stop a job",
			"description": "Stop the job and its worker. Repeating it is safe.",
			"inputSchema": obj(map[string]any{"job_id": jobIDSchema}, "job_id"),
		},
		{
			"name":        "list_jobs",
			"title":       "List jobs",
			"description": "Recent jobs, most recently updated first, optionally only one repository's or one state's.",
			"inputSchema": obj(map[string]any{
				"repo":  str("Only jobs in this owner/name repository"),
				"state": str("Only jobs in this state, e.g. running"),
				"limit": map[string]any{"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
			}),
		},
		{
			"name":  "list_beads",
			"title": "List a repository's beads",
			"description": "Read-only. The beads (work items) of a repository enrolled with Vapula: id, title, status, " +
				"priority, issue_type, labels, parent epic and assignee (left out when unassigned, null with full). By default every bead that is " +
				"not closed; ready true lists only the beads ready to work, status only beads in that status (e.g. closed). " +
				"Without full, at most 100 ready beads are shown and truncated says when some were left out. " +
				"ready true leaves out blocked beads and direct children of an epic deferred to a future date, but not other " +
				"descendants of a deferred epic, so check the parents' status and defer_until (list without ready, full true).",
			"inputSchema": obj(map[string]any{
				"repo":   str("owner/name"),
				"status": str("Only beads in this status: open, in_progress, blocked, deferred or closed"),
				"ready":  map[string]any{"type": "boolean", "description": "Only beads ready to work (no open blockers)"},
				"full": map[string]any{"type": "boolean", "description": "Also return description (never cut), created_at, updated_at and " +
					"defer_until (null when empty), and every ready bead. The reply can be large: hundreds of KB"},
			}, "repo"),
		},
		{
			"name":        "show_bead",
			"title":       "Show a bead",
			"description": "Read-only. One bead with its description, labels, parent and dependencies.",
			"inputSchema": obj(map[string]any{"repo": str("owner/name"), "id": str("The bead id, e.g. vap-gl41")}, "repo", "id"),
		},
		{
			"name":  "create_bead",
			"title": "File a bead",
			"description": "File a bead (work item) in a repository enrolled with Vapula and return it. A client token " +
				"needs may_write_beads and may write only in its own repositories. The fleet works fleet-marked beads " +
				"(labels agent:<id> and fleet) on its own, so a token that may not submit jobs gets no fleet marks: " +
				"the ones it names are refused, and any the new bead inherits from its parent are taken off.",
			"inputSchema": obj(map[string]any{
				"repo":        str("owner/name"),
				"title":       str("One-line title"),
				"description": str("What to change, which files, and the test command that proves it is done"),
				"priority":    map[string]any{"type": "integer", "minimum": 0, "maximum": 4, "description": "0 is highest; default 2"},
				"issue_type":  str("bug, feature, task (default), epic, chore, decision, spike, story or milestone"),
				"labels":      map[string]any{"type": "array", "items": map[string]any{"type": "string"}, "description": "Labels to set"},
				"parent":      str("Parent epic id, if any"),
			}, "repo", "title"),
		},
		{
			"name":        "add_label",
			"title":       "Label a bead",
			"description": "Add one label to a bead and return the bead. A client token needs may_write_beads and may label only in its own repositories; a token that may not submit jobs may not add a fleet mark (fleet, agent:<id>).",
			"inputSchema": obj(map[string]any{"repo": str("owner/name"), "id": str("The bead id"), "label": str("The label")}, "repo", "id", "label"),
		},
		{
			"name":  "note_bead",
			"title": "Add a note to a bead",
			"description": "Append text (up to 2048 bytes) to a bead's notes and return the bead. A client token needs " +
				"may_write_beads and may note only in its own repositories.",
			"inputSchema": obj(map[string]any{"repo": str("owner/name"), "id": str("The bead id"), "text": str("The note to append, e.g. a timestamped line")}, "repo", "id", "text"),
		},
		{
			"name":  "handoff_project",
			"title": "Hand off a repository's epics",
			"description": "Enroll a repository whose beads live on the shared beads server as a fleet project: the fleet " +
				"picks up the ready beads under the named epics (all epics when none are named) and works them.",
			"inputSchema": obj(map[string]any{
				"repo":  str("owner/name"),
				"epics": map[string]any{"type": "array", "items": map[string]any{"type": "string"}, "description": "Epic bead ids; empty means every epic"},
				"agent": str("Agent id to work the beads (default local)"),
			}, "repo"),
		},
	}, jobsWaitTools()...)
}

// registerMCPRoutes serves the jobs MCP at /mcp and the vapula-mail MCP at
// /mail-mcp. Both are stateless Streamable HTTP: POST only, JSON replies.
func (s *Server) registerMCPRoutes(mail coord.Service) {
	s.mux.Handle("POST /mcp", s.mcpEndpoint(func(r *http.Request, req coord.MCPRequest) map[string]any {
		return coord.MCPServer{
			Name: "vapula-jobs", Title: "Vapula fleet jobs", Version: "2.0.0",
			Instructions: jobsMCPInstructions,
			Tools:        jobsMCPTools,
			Call: func(_ context.Context, name string, args map[string]any) (any, error) {
				out, err := s.callJobTool(r, name, args)
				var re *replayError
				if errors.As(err, &re) {
					// The tool's caller gets the route's own message, not the
					// internal route it was replayed on.
					return out, errors.New(re.msg)
				}
				return out, err
			},
		}.Handle(r.Context(), req)
	}))
	s.mux.Handle("POST /mail-mcp", s.mcpEndpoint(func(r *http.Request, req coord.MCPRequest) map[string]any {
		if c := requestClient(r); c.scoped() {
			return s.scopedMailMCP(r, c, req)
		}
		return mail.HandleMCP(r.Context(), s.ownerMailArgs(req))
	}))
	for _, p := range []string{"/mcp", "/mail-mcp"} {
		for _, m := range []string{"GET", "DELETE"} {
			s.mux.HandleFunc(m+" "+p, func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Allow", "POST")
				writeError(w, r, http.StatusMethodNotAllowed, "this MCP endpoint takes POST only (no SSE stream)", "", nil)
			})
		}
	}
}

// mcpEndpoint decodes one JSON-RPC message behind requireAuth, refuses a
// cross-site browser Origin (DNS rebinding), and answers a notification with
// 202 and no body.
func (s *Server) mcpEndpoint(handle func(*http.Request, coord.MCPRequest) map[string]any) http.Handler {
	return s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if origin := r.Header.Get("Origin"); origin != "" {
			u, err := url.Parse(origin)
			if err != nil || !strings.EqualFold(u.Host, r.Host) {
				writeError(w, r, http.StatusForbidden, "origin not allowed", "", nil)
				return
			}
		}
		var req coord.MCPRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid MCP JSON-RPC request", "", nil)
			return
		}
		reply := handle(r, req)
		if reply == nil {
			w.WriteHeader(http.StatusAccepted)
			return
		}
		writeJSON(w, http.StatusOK, reply)
	}))
}

func (s *Server) callJobTool(outer *http.Request, name string, args map[string]any) (any, error) {
	str := func(k string) string { v, _ := args[k].(string); return strings.TrimSpace(v) }
	jobID := func() (string, error) {
		id := str("job_id")
		if id == "" {
			return "", errors.New("job_id is required")
		}
		return url.PathEscape(id), nil
	}
	switch name {
	case "submit_job":
		return s.mcpSubmitJob(outer, args)
	case "large_job_budget":
		return s.largeJobBudget(outer.Context())
	case "job_status":
		id, err := jobID()
		if err != nil {
			return nil, err
		}
		var th map[string]any
		if err := s.replay(outer, http.MethodGet, "/api/threads/"+id, nil, &th); err != nil {
			return nil, err
		}
		return s.withActivity(outer.Context(), jobView(th)), nil
	case "send_message":
		id, err := jobID()
		if err != nil {
			return nil, err
		}
		// A message to a finished job runs it again on its branch. Once its PR
		// merged or closed that branch is spent, so refuse rather than redo
		// the job (vap-dk2e).
		var th map[string]any
		if err := s.replay(outer, http.MethodGet, "/api/threads/"+id, nil, &th); err != nil {
			return nil, err
		}
		if ps, _ := th["pr_state"].(string); (ps == "merged" || ps == "closed") && th["state"] != "running" && th["state"] != "queued" {
			return nil, fmt.Errorf("job %s is finished: its pull request %v is %s, so a message would redo it; submit a new job instead", id, th["pr_url"], ps)
		}
		var out map[string]any
		if err := s.replay(outer, http.MethodPost, "/api/threads/"+id+"/messages", map[string]any{"text": str("text")}, &out); err != nil {
			return nil, err
		}
		return out, nil
	case "wait_for_job":
		id, err := jobID()
		if err != nil {
			return nil, err
		}
		return s.waitForJob(outer, id, args)
	case "list_agents":
		return s.listAgents(outer, args)
	case "stop_job":
		id, err := jobID()
		if err != nil {
			return nil, err
		}
		var th map[string]any
		if err := s.replay(outer, http.MethodPost, "/api/threads/"+id+"/stop", map[string]any{}, &th); err != nil {
			return nil, err
		}
		return jobView(th), nil
	case "list_beads", "show_bead", "create_bead", "add_label", "note_bead":
		return s.callBeadTool(outer, name, args)
	case "list_jobs":
		var out struct {
			Threads []map[string]any `json:"threads"`
		}
		if err := s.replay(outer, http.MethodGet, "/api/threads", nil, &out); err != nil {
			return nil, err
		}
		limit := 20
		if f, ok := args["limit"].(float64); ok && f >= 1 && f <= 200 {
			limit = int(f)
		}
		repo, state := str("repo"), str("state")
		jobs := []map[string]any{}
		for _, th := range out.Threads {
			if len(jobs) == limit {
				break
			}
			v := jobView(th)
			if (repo == "" || strings.EqualFold(fmt.Sprint(v["repo"]), repo)) && (state == "" || v["state"] == state) {
				jobs = append(jobs, s.withActivity(outer.Context(), v))
			}
		}
		return map[string]any{"jobs": jobs}, nil
	case "handoff_project":
		repo := str("repo")
		if !strings.Contains(repo, "/") {
			return nil, errors.New("repo must be owner/name")
		}
		agent := str("agent")
		if agent == "" {
			agent = "local"
		}
		if err := s.checkContact(outer, agent); err != nil {
			return nil, err
		}
		epics := []string{}
		if raw, ok := args["epics"].([]any); ok {
			for _, e := range raw {
				if es, ok := e.(string); ok && strings.TrimSpace(es) != "" {
					epics = append(epics, strings.TrimSpace(es))
				}
			}
		}
		var existing struct {
			Projects []map[string]any `json:"projects"`
		}
		if err := s.replay(outer, http.MethodGet, "/api/projects?repo="+url.QueryEscape(repo), nil, &existing); err != nil {
			return nil, err
		}
		for _, p := range existing.Projects {
			if p["state"] == "active" {
				return map[string]any{"project": p, "existing": true}, nil
			}
		}
		var out map[string]any
		if err := s.replay(outer, http.MethodPost, "/api/projects",
			map[string]any{"repo": repo, "epics": epics, "agent": agent, "past_usage_gate": "inherit"}, &out); err != nil {
			return nil, err
		}
		return out, nil
	default:
		return nil, fmt.Errorf("unknown tool %q", name)
	}
}

// checkContact refuses an agent id the fleet does not have, so a typo cannot
// queue a job no agent will ever pick up.
func (s *Server) checkContact(outer *http.Request, id string) error {
	var contacts []struct {
		ID string `json:"id"`
	}
	if err := s.replay(outer, http.MethodGet, "/api/contacts", nil, &contacts); err != nil {
		return err
	}
	known := make([]string, 0, len(contacts))
	for _, c := range contacts {
		if c.ID == id {
			return nil
		}
		known = append(known, c.ID)
	}
	return fmt.Errorf("unknown agent %q; the fleet has: %s", id, strings.Join(known, ", "))
}

// replay sends one request through vapulad's own routes in-process, carrying
// the MCP caller's credentials, and decodes the JSON reply into out. A non-2xx
// reply becomes an error holding the route's message.
func (s *Server) replay(outer *http.Request, method, path string, body any, out any) error {
	var rdr *bytes.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return err
		}
		rdr = bytes.NewReader(raw)
	} else {
		rdr = bytes.NewReader(nil)
	}
	req := httptest.NewRequestWithContext(outer.Context(), method, path, rdr)
	req.Header.Set("Content-Type", "application/json")
	for _, h := range []string{"Authorization", "Cookie"} {
		if v := outer.Header.Get(h); v != "" {
			req.Header.Set(h, v)
		}
	}
	req.Host = outer.Host
	rec := httptest.NewRecorder()
	s.mux.ServeHTTP(rec, req)
	if rec.Code < 200 || rec.Code > 299 {
		var e struct {
			Error     string `json:"error"`
			Code      string `json:"code"`
			NextDayAt string `json:"next_day_at"`
		}
		_ = json.Unmarshal(rec.Body.Bytes(), &e)
		if e.Error == "" {
			e.Error = strings.TrimSpace(rec.Body.String())
		}
		return &replayError{method: method, path: path, status: rec.Code, msg: e.Error, code: e.Code, nextDayAt: e.NextDayAt}
	}
	return json.Unmarshal(rec.Body.Bytes(), out)
}

// replayError is a refusal from a route a tool was replayed on.
type replayError struct {
	method, path string
	status       int
	msg          string
	// code and nextDayAt are a large-job refusal's (large_budget.go).
	code, nextDayAt string
}

func (e *replayError) Error() string {
	return fmt.Sprintf("%s %s: %d %s", e.method, e.path, e.status, e.msg)
}

// jobView trims a thread's UI record to what a dispatching agent needs.
func jobView(th map[string]any) map[string]any {
	id, _ := th["id"].(string)
	state, _ := th["state"].(string)
	var branch any
	if th["kind"] == "direct" && id != "" {
		branch = scheduler.BranchName(id)
	}
	// Done means no agent works on it now or will without a new message.
	// "publishing" is a running job whose work is being checked or pushed
	// (threadToUI), so it is not done (vap-j29d).
	done := state != "" && state != "publishing" && !apiJobOpen(state)
	return map[string]any{
		"job_id": id, "kind": th["kind"], "contact": th["contact"], "repo": th["repo"],
		"title": th["title"], "state": state, "done": done, "reason": th["reason"], "kept": th["kept"],
		"branch": branch, "pr_number": th["pr_number"], "pr_url": th["pr_url"],
		"created_at": th["created_at"], "updated_at": th["updated_at"],
		"queue": th["queue"], "pr_state": th["pr_state"],
	}
}

// mcpSubmitJob is the submit_job tool: a direct job, counted against the
// large-job budget when large is set.
func (s *Server) mcpSubmitJob(outer *http.Request, args map[string]any) (any, error) {
	str := func(k string) string { v, _ := args[k].(string); return strings.TrimSpace(v) }
	task := str("task")
	if task == "" {
		return nil, errors.New("task is required")
	}
	repo := str("repo")
	newRepo, _ := args["new_repo"].(bool)
	switch {
	case newRepo && strings.Contains(repo, "/"):
		return nil, errors.New("with new_repo, repo is the new repository's name, without an owner")
	case !newRepo && !strings.Contains(repo, "/"):
		return nil, errors.New("repo must be owner/name; set new_repo true to create a repository")
	}
	contact := str("contact")
	if contact == "" {
		contact = "local"
	}
	if err := s.checkContact(outer, contact); err != nil {
		return nil, err
	}
	// The route admits and counts a large job (large: true, or a size:l bead
	// for a frontier agent), so every way in is held to one budget.
	large, _ := args["large"].(bool)
	var th map[string]any
	if err := s.replay(outer, http.MethodPost, "/api/contacts/"+url.PathEscape(contact)+"/threads",
		map[string]any{"repo": repo, "instruction": task, "past_usage_gate": "inherit", "large": large, "start_from": str("start_from"), "drill": args["drill"] == true, "owner_asked": str("owner_asked")}, &th); err != nil {
		var re *replayError
		if errors.As(err, &re) && re.code == "large_budget_exhausted" {
			return nil, fmt.Errorf("large_budget_exhausted: %s; next_day_at %s", re.msg, re.nextDayAt)
		}
		return nil, err
	}
	view := jobView(th)
	if b, ok := th["large_budget"]; ok {
		view["large_budget"] = b
	}
	return view, nil
}
