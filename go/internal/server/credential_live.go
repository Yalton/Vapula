package server

import (
	"strings"
	"time"
)

// Settings changes that must not wait for a restart (vap-dqju.7 security
// review): a changed password ends other logins and is the one checked from
// then on, and a replaced or revoked token stops working at once. A new token
// still waits for the restart, because the scopes it carries are read at start.

// credentialGuessLimit is how many wrong current passwords Settings accepts
// in credentialGuessWindow before it refuses every change for the rest of it.
const (
	credentialGuessLimit  = 5
	credentialGuessWindow = 15 * time.Minute
)

// currentPassword is the stored owner password hash vapulad checks now.
func (a *AuthManager) currentPassword() string {
	a.mu.RLock()
	defer a.mu.RUnlock()
	return a.passwordScrypt
}

// changedPassword makes stored the owner password and ends every login but
// keep, the session that changed it.
func (a *AuthManager) changedPassword(stored string, setAt int64, keep string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.passwordScrypt = strings.TrimSpace(stored)
	a.passwordSetAt = setAt
	for cookie := range a.sessions {
		if cookie != keep {
			delete(a.sessions, cookie)
		}
	}
}

// revokeClient stops every bearer token of the named API client working and
// reports whether it had one.
func (a *AuthManager) revokeClient(name string) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	ended := false
	for h, client := range a.tokenHashes {
		if client == name {
			delete(a.tokenHashes, h)
			ended = true
		}
	}
	for tok, client := range a.tokens {
		if client == name {
			delete(a.tokens, tok)
			ended = true
		}
	}
	return ended
}

// allowCredentialGuess reports whether another current-password check may
// run; wrong records a failed one.
func (a *AuthManager) allowCredentialGuess(now time.Time) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	kept := a.credentialFailures[:0]
	for _, t := range a.credentialFailures {
		if now.Sub(t) < credentialGuessWindow {
			kept = append(kept, t)
		}
	}
	a.credentialFailures = kept
	return len(kept) < credentialGuessLimit
}

func (a *AuthManager) wrongCredentialGuess(now time.Time) {
	a.mu.Lock()
	a.credentialFailures = append(a.credentialFailures, now)
	a.mu.Unlock()
}

// revokePrincipal stops the principal's token and its open sessions working
// and reports whether it had a token.
func (c *coordV1State) revokePrincipal(id string) bool {
	if c == nil {
		return false
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	ended := false
	for h, p := range c.principals {
		if p.ID == id {
			delete(c.principals, h)
			ended = true
		}
	}
	delete(c.principalIDs, id)
	for sid, sess := range c.sessionsByID {
		if sess.PrincipalID == id {
			delete(c.sessionsByID, sid)
			delete(c.byToken, sess.Token)
		}
	}
	return ended
}
