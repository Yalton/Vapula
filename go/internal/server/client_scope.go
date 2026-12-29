package server

import (
	"context"
	"fmt"
	"net/http"
	"path"
	"strconv"
	"strings"

	"vapula.dev/vapula/internal/adapters"
)

// API client scoping (vap-g83q). A bearer token in config.json's
// api_clients is either the owner's (owner: true), which acts as the owner
// does, or a scoped client: it submits only to its contacts and repos, sees
// and acts only on the jobs it submitted itself, and hands off projects only
// with may_hand_off_projects. A browser session, or no auth at all, is the
// owner.

type clientCtxKey struct{}

// requestClient is the API client a request authenticated as; nil is the
// owner.
func requestClient(r *http.Request) *VapulaAPIClient {
	c, _ := r.Context().Value(clientCtxKey{}).(*VapulaAPIClient)
	return c
}

func withClient(r *http.Request, c *VapulaAPIClient) *http.Request {
	if c == nil {
		return r
	}
	return r.WithContext(context.WithValue(r.Context(), clientCtxKey{}, c))
}

// scoped reports whether c is held to its own jobs and limits.
func (c *VapulaAPIClient) scoped() bool { return c != nil && !c.Owner }

// clientName is the name recorded on the jobs a request submits ("" for the
// owner and owner tokens, whose jobs everyone with the owner's view sees).
func clientName(r *http.Request) string {
	if c := requestClient(r); c.scoped() {
		return c.Name
	}
	return ""
}

func (c *VapulaAPIClient) allowsRepo(repo string) bool {
	for _, glob := range c.Repos {
		if ok, _ := path.Match(glob, repo); ok {
			return true
		}
	}
	return false
}

func (c *VapulaAPIClient) allowsContact(id string) bool {
	for _, x := range c.Contacts {
		if x == id {
			return true
		}
	}
	return false
}

// defaultMaxOpenJobs is a scoped client's cap when its entry sets none.
const defaultMaxOpenJobs = 10

// openJobs is how many of c's jobs are queued or running, and its cap.
func (s *Server) openJobs(r *http.Request, c *VapulaAPIClient) (open, limit int, err error) {
	limit = c.MaxOpenJobs
	if limit <= 0 {
		limit = defaultMaxOpenJobs
	}
	open, err = s.store.OpenThreadsOfClient(r.Context(), c.Name)
	return open, limit, err
}

// maySubmitJobs reports whether c may submit a job: the owner (a nil client)
// and owner tokens always may; a scoped client only when its entry does not
// set may_submit_jobs false and grants at least one contact to submit to
// (without contacts, submitRefusal refuses every submission; vap-fhkk).
func (c *VapulaAPIClient) maySubmitJobs() bool {
	if !c.scoped() {
		return true
	}
	if c.MaySubmitJobs != nil && !*c.MaySubmitJobs {
		return false
	}
	for _, contact := range c.Contacts {
		if strings.TrimSpace(contact) != "" {
			return true
		}
	}
	return false
}

// submitRefusal is why c may not submit a job to contact in repo ("" when
// it may). newRepo is a job that creates its repository.
func (c *VapulaAPIClient) submitRefusal(contact, repo string, newRepo bool) string {
	switch {
	case !c.scoped():
		return ""
	case c.MaySubmitJobs != nil && !*c.MaySubmitJobs:
		return "this token may not submit jobs"
	case !c.allowsContact(contact):
		return "this token may not use agent " + contact
	case newRepo && !c.MayCreateRepo:
		return "this token may not create repositories"
	case !newRepo && !c.allowsRepo(repo):
		return "this token may not work in " + repo
	}
	return ""
}

// guardScope checks a scoped client's request against its scope before the
// handler runs. It returns the refusal's status and message, or 0. A scoped
// client may use only its own jobs (REST or /mcp), the agent and model lists,
// the beads of its repositories (writing them only with may_write_beads),
// projects with may_hand_off_projects, the compute pool with
// may_run_compute and its host controls with may_manage_compute, and
// vapula-mail (/mail-mcp) only for the standing mailboxes its entry names,
// each call held to them (standing_mailbox.go); every other authenticated
// route (settings, agents, maintenance, alerts, mail, benchmarks) is the
// owner's (vap-pb5u).
func (s *Server) guardScope(r *http.Request, c *VapulaAPIClient) (int, string) {
	_, route, _ := strings.Cut(r.Pattern, " ")
	switch {
	case strings.HasPrefix(route, "/api/threads/{id}"):
		th, err := s.store.GetThread(r.Context(), r.PathValue("id"))
		if err != nil {
			return http.StatusInternalServerError, err.Error()
		}
		if th == nil || th.Client != c.Name {
			return http.StatusNotFound, "thread not found"
		}
	case route == "/api/threads" && r.Method == http.MethodGet,
		route == "/api/contacts/{contact}/threads" && r.Method == http.MethodPost:
		// The handler filters the list, or checks the submission.
	case route == "/api/threads", strings.HasPrefix(route, "/api/contacts/{contact}/threads"):
		return http.StatusForbidden, "this token may use only its own jobs"
	case route == "/api/inbox", strings.HasPrefix(route, "/api/approvals"):
		// The owner's inbox shows every job's questions and approvals.
		return http.StatusForbidden, "this token may use only its own jobs"
	case route == "/api/projects" && c.MayHandOffProjects:
		// handoff_project: GET to find an active project, POST checked in the handler.
	case strings.HasPrefix(route, "/api/projects"):
		return http.StatusForbidden, "this token may not hand off projects"
	case strings.HasPrefix(route, "/api/v1/bench/"):
		// A benchmark run takes fleet slots and its results cover every
		// configuration: owner tokens only.
		return http.StatusForbidden, "this token may not run or read benchmarks"
	case isComputeManageRoute(route) && !c.MayManageCompute:
		return http.StatusForbidden, "this token may not manage the compute pool"
	case isComputeManageRoute(route):
		// may_manage_compute: disable, enable and prune pool hosts.
	case strings.HasPrefix(route, "/api/v1/compute/") && c.MayRunCompute:
		// A compute client: the pool checks its runs and limits.
	case route == "/api/v1/jobs", route == "/api/v1/agents" && r.Method == http.MethodGet,
		route == "/api/v1/orchestrator/budget" && r.Method == http.MethodGet,
		route == "/api/v1/large-jobs/budget" && r.Method == http.MethodGet:
		// The job API (vap-ygek.10): its handlers list only the client's own
		// jobs and agents, and check each submission.
	case strings.HasPrefix(route, "/api/v1/beads") && r.Method != http.MethodGet && !c.MayWriteBeads:
		return http.StatusForbidden, "this token may not write beads"
	case strings.HasPrefix(route, "/api/v1/beads"):
		// The handler holds the client to its repositories.
	case route == "/mail-mcp" && len(c.Mailboxes) > 0:
		// scopedMailMCP holds every call to the client's own mailboxes.
	case route == "/mcp", route == "/api/contacts" && r.Method == http.MethodGet,
		route == "/api/models" && r.Method == http.MethodGet:
		// The jobs MCP checks each call; the lists are what a submitter reads.
	default:
		return http.StatusForbidden, "this token may not use " + route
	}
	return 0, ""
}

// openJobsRetrySeconds is how long a client is told to wait after hitting
// its max_open_jobs.
const openJobsRetrySeconds = 60

// writeOpenJobsRefusal answers a submission past the client's max_open_jobs:
// 429 with Retry-After, a message that says nothing was submitted and what
// to do, and the counts as fields a client can act on.
func writeOpenJobsRefusal(w http.ResponseWriter, r *http.Request, client string, open, limit int) {
	w.Header().Set("Retry-After", strconv.Itoa(openJobsRetrySeconds))
	writeJSON(w, http.StatusTooManyRequests, map[string]any{
		"error": fmt.Sprintf("Not submitted: %s already has %d jobs queued or running, its limit (max_open_jobs %d). "+
			"Submit it again once one of them finishes, in about %d seconds.", client, open, limit, openJobsRetrySeconds),
		"code":                "too_many_open_jobs",
		"open_jobs":           open,
		"max_open_jobs":       limit,
		"retry_after_seconds": openJobsRetrySeconds,
		"request_id":          adapters.RequestIDFromContext(r.Context()),
	})
}
