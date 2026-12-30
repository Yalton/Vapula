package server

import (
	"net/http"
	"strings"

	"vapula.dev/vapula/internal/hostconfig"
)

// principalOf is the principal a live session registered with.
func (c *coordV1State) principalOf(sess *coordV1Session) (hostconfig.CoordPrincipalSpec, bool) {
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
	if p, ok := c.principalOf(sess); !ok || !p.Allows(scope) {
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
func mayMail(sender hostconfig.CoordPrincipalSpec, fromRepo, toRepo string, recipient hostconfig.CoordPrincipalSpec, known bool) bool {
	if known && !recipient.Allows(hostconfig.ScopeMessage) {
		return false
	}
	if fromRepo == toRepo && fromRepo != "" {
		return true
	}
	return sender.Allows(hostconfig.ScopeMessageAny) && (!known || recipient.Allows(hostconfig.ScopeMessageAny))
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
		return mayMail(sender, sess.Repository, sess.Repository, hostconfig.CoordPrincipalSpec{}, false)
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
	return mayMail(sender, sess.Repository, cs.Repo, hostconfig.CoordPrincipalSpec{}, false)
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
func (c *coordV1State) rosterRow(caller hostconfig.CoordPrincipalSpec, callerRepo, sessionID, targetRepo string) (visible, mailable bool) {
	mayMessage := caller.Allows(hostconfig.ScopeMessage)
	c.mu.RLock()
	live := c.sessionsByID[sessionID]
	var target hostconfig.CoordPrincipalSpec
	known := false
	if live != nil {
		target, known = c.principalIDs[live.PrincipalID]
	}
	c.mu.RUnlock()
	if live == nil {
		if targetRepo == "" || !caller.MayUseRepo(targetRepo) {
			return false, false
		}
		return true, mayMessage && mayMail(caller, callerRepo, targetRepo, hostconfig.CoordPrincipalSpec{}, false)
	}
	if !known {
		return false, false
	}
	owners := caller.Allows(hostconfig.ScopeMessageAny) && target.Allows(hostconfig.ScopeMessageAny)
	shared := targetRepo != "" && caller.MayUseRepo(targetRepo) && target.MayUseRepo(targetRepo)
	if !owners && !shared {
		return false, false
	}
	return true, mayMessage && mayMail(caller, callerRepo, targetRepo, target, true)
}
