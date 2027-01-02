package hostconfig

import (
	"path"
	"regexp"
	"strings"
)

// Coordination principal scopes (vap-ygek.38), as config.json grants them
// and as the Python coordinator enforced them: a token proves who the
// caller is, its scopes and repos say what it may do.
const (
	ScopeRegister   = "register"         // open a session
	ScopeDiscover   = "discover"         // list the connected agents
	ScopeMessage    = "message"          // mail, and questions for the owner
	ScopeMessageAny = "message:any-repo" // mail across repositories; any repository
	ScopeBeadsClaim = "beads:claim"      // read, claim and heartbeat shared Beads
	ScopeDelegOffer = "delegate:offer"   // offer a held bead to another session
	ScopeDelegTake  = "delegate:accept"  // receive, decline (and later accept) offers
)

// Allows is whether p holds scope.
func (p CoordPrincipalSpec) Allows(scope string) bool {
	for _, s := range p.Scopes {
		if s == scope {
			return true
		}
	}
	return false
}

// MayUseRepo is whether p may register in or move to repo. "" (no
// repository) is always allowed. The owner's own presence principals hold
// message:any-repo and may name any repository, as before scopes were
// checked; any other principal is held to its repos globs.
func (p CoordPrincipalSpec) MayUseRepo(repo string) bool {
	if repo == "" || p.Allows(ScopeMessageAny) {
		return true
	}
	for _, glob := range p.Repos {
		if ok, _ := path.Match(glob, repo); ok {
			return true
		}
	}
	return false
}

// Scoped reports whether c is held to its own jobs and limits.
func (c *VapulaAPIClient) Scoped() bool { return c != nil && !c.Owner }

// AllowsRepo is whether one of c's globs covers repo.
func (c *VapulaAPIClient) AllowsRepo(repo string) bool {
	for _, glob := range c.Repos {
		if ok, _ := path.Match(glob, repo); ok {
			return true
		}
	}
	return false
}

// AllowsContact is whether c may submit to agent id.
func (c *VapulaAPIClient) AllowsContact(id string) bool {
	for _, x := range c.Contacts {
		if x == id {
			return true
		}
	}
	return false
}

// CanSubmitJobs reports whether c may submit a job: the owner (a nil client)
// and owner tokens always may; a scoped client only when its entry does not
// set may_submit_jobs false and grants at least one contact to submit to
// (without contacts, SubmitRefusal refuses every submission; vap-fhkk).
func (c *VapulaAPIClient) CanSubmitJobs() bool {
	if !c.Scoped() {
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

// SubmitRefusal is why c may not submit a job to contact in repo ("" when
// it may). newRepo is a job that creates its repository.
func (c *VapulaAPIClient) SubmitRefusal(contact, repo string, newRepo bool) string {
	switch {
	case !c.Scoped():
		return ""
	case c.MaySubmitJobs != nil && !*c.MaySubmitJobs:
		return "this token may not submit jobs"
	case !c.AllowsContact(contact):
		return "this token may not use agent " + contact
	case newRepo && !c.MayCreateRepo:
		return "this token may not create repositories"
	case !newRepo && !c.AllowsRepo(repo):
		return "this token may not work in " + repo
	}
	return ""
}

// StandingMailboxName is the form of a standing mailbox name.
var StandingMailboxName = regexp.MustCompile(`^[a-z][a-z0-9-]{2,47}$`)
