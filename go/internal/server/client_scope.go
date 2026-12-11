package server

import (
	"context"
	"net/http"
	"path"
	"strings"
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
// handler runs. It returns the refusal's status and message, or 0. Routes
// outside the jobs and projects surface are not scoped here.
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
	}
	return 0, ""
}
