package server

import (
	"net/http"
	"path"
	"strings"
)

// Coordination principal scopes (vap-ygek.38), as config.json grants them
// and as the Python coordinator enforced them: a token proves who the
// caller is, its scopes and repos say what it may do.
const (
	scopeRegister   = "register"         // open a session
	scopeDiscover   = "discover"         // list the connected agents
	scopeMessage    = "message"          // mail, and questions for the owner
	scopeMessageAny = "message:any-repo" // mail across repositories; any repository
	scopeBeadsClaim = "beads:claim"      // read, claim and heartbeat shared Beads
	scopeDelegOffer = "delegate:offer"   // offer a held bead to another session
	scopeDelegTake  = "delegate:accept"  // receive, decline (and later accept) offers
)

func (p CoordPrincipalSpec) allows(scope string) bool {
	for _, s := range p.Scopes {
		if s == scope {
			return true
		}
	}
	return false
}

// mayUseRepo is whether p may register in or move to repo. "" (no
// repository) is always allowed. The owner's own presence principals hold
// message:any-repo and may name any repository, as before scopes were
// checked; any other principal is held to its repos globs.
func (p CoordPrincipalSpec) mayUseRepo(repo string) bool {
	if repo == "" || p.allows(scopeMessageAny) {
		return true
	}
	for _, glob := range p.Repos {
		if ok, _ := path.Match(glob, repo); ok {
			return true
		}
	}
	return false
}

// principalOf is the principal a live session registered with.
func (c *coordV1State) principalOf(sess *coordV1Session) (CoordPrincipalSpec, bool) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	p, ok := c.principalIDs[sess.PrincipalID]
	return p, ok
}

// sessionWith authenticates the request's session and checks its principal
// holds scope, answering 401 or 403 itself when not.
func (c *coordV1State) sessionWith(w http.ResponseWriter, r *http.Request, scope string) (*coordV1Session, bool) {
	sess, ok := c.authSession(r)
	if !ok {
		writeError(w, r, http.StatusUnauthorized, "a valid bearer token is required", "", nil)
		return nil, false
	}
	if p, ok := c.principalOf(sess); !ok || !p.allows(scope) {
		writeScopeError(w, r, scope)
		return nil, false
	}
	return sess, true
}

func writeScopeError(w http.ResponseWriter, r *http.Request, scope string) {
	writeError(w, r, http.StatusForbidden, "this agent's credential does not allow "+scope, "", nil)
}

func writeRepoError(w http.ResponseWriter, r *http.Request, repo string) {
	writeError(w, r, http.StatusForbidden, "this agent's credential does not allow repository "+strings.TrimSpace(repo), "repository", nil)
}

// mayMail is whether sender may mail a session in toRepo, held to its
// principal's scopes the way the Python coordinator held it: within one
// repository with message, across repositories only with message:any-repo.
// recipient is the live recipient's principal when known (ok false when the
// recipient is offline or its principal is gone); it must hold message too.
func mayMail(sender CoordPrincipalSpec, fromRepo, toRepo string, recipient CoordPrincipalSpec, known bool) bool {
	if known && !recipient.allows(scopeMessage) {
		return false
	}
	if fromRepo == toRepo && fromRepo != "" {
		return true
	}
	return sender.allows(scopeMessageAny) && (!known || recipient.allows(scopeMessageAny))
}

// mayMailSession checks a send from sess to the session toSession ("" for
// mail to an agent's mailbox in the sender's own repository) against both
// principals' scopes.
func (s *Server) mayMailSession(r *http.Request, cv *coordV1State, sess *coordV1Session, toSession string) bool {
	sender, ok := cv.principalOf(sess)
	if !ok {
		return false
	}
	if toSession == "" {
		return mayMail(sender, sess.Repository, sess.Repository, CoordPrincipalSpec{}, false)
	}
	cv.mu.RLock()
	live := cv.sessionsByID[toSession]
	cv.mu.RUnlock()
	if live != nil {
		recipient, known := cv.principalOf(live)
		if !known {
			return false
		}
		return mayMail(sender, sess.Repository, live.Repository, recipient, true)
	}
	cs, _, found, err := s.store.GetCoordSession(r.Context(), toSession)
	if err != nil || !found {
		return false
	}
	return mayMail(sender, sess.Repository, cs.Repo, CoordPrincipalSpec{}, false)
}

// rosterRow says whether caller (registered in callerRepo, "" for none)
// sees session sessionID in targetRepo on the roster, and whether it may
// mail it (vap-ygek.39). A live session shows when both principals may use
// its repository; the owner's sessions (message:any-repo) also see one
// another in any repository or none. A session vapulad holds no principal
// for (it went offline, or registered before a restart and has not come
// back) is judged as a send to it is: on the caller's side only, and only
// with a repository to hold its mail. A live session whose principal is
// gone from config is hidden.
func (c *coordV1State) rosterRow(caller CoordPrincipalSpec, callerRepo, sessionID, targetRepo string) (visible, mailable bool) {
	mayMessage := caller.allows(scopeMessage)
	c.mu.RLock()
	live := c.sessionsByID[sessionID]
	var target CoordPrincipalSpec
	known := false
	if live != nil {
		target, known = c.principalIDs[live.PrincipalID]
	}
	c.mu.RUnlock()
	if live == nil {
		if targetRepo == "" || !caller.mayUseRepo(targetRepo) {
			return false, false
		}
		return true, mayMessage && mayMail(caller, callerRepo, targetRepo, CoordPrincipalSpec{}, false)
	}
	if !known {
		return false, false
	}
	owners := caller.allows(scopeMessageAny) && target.allows(scopeMessageAny)
	shared := targetRepo != "" && caller.mayUseRepo(targetRepo) && target.mayUseRepo(targetRepo)
	if !owners && !shared {
		return false, false
	}
	return true, mayMessage && mayMail(caller, callerRepo, targetRepo, target, true)
}
