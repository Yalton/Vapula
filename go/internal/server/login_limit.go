package server

import (
	"net"
	"net/http"
	"sync"
	"time"
)

// Wrong passwords at POST /login are limited (vap-83y9): each costs a scrypt
// run, and nothing else stops a guesser. Each client address gets
// loginGuessLimit wrong passwords per loginGuessWindow, so a neighbour on
// the LAN locks out only its own address. A short cap across all addresses
// (loginGlobalLimit per loginGlobalWindow) stops a guesser spread over many
// addresses, and lifts within a minute so it cannot hold the owner out for
// long. A guess is counted before the check runs, so parallel guesses cannot
// all pass; a right password gives its slot back.
const (
	loginGuessLimit   = 5
	loginGuessWindow  = 15 * time.Minute
	loginGlobalLimit  = 30
	loginGlobalWindow = time.Minute
)

type loginLimiter struct {
	mu     sync.Mutex
	byAddr map[string][]time.Time
	all    []time.Time
}

func newLoginLimiter() *loginLimiter { return &loginLimiter{byAddr: map[string][]time.Time{}} }

func recent(ts []time.Time, now time.Time, window time.Duration) []time.Time {
	kept := ts[:0]
	for _, t := range ts {
		if now.Sub(t) < window {
			kept = append(kept, t)
		}
	}
	return kept
}

// reserve counts a guess from addr at now; false means refuse it.
func (l *loginLimiter) reserve(addr string, now time.Time) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	mine := recent(l.byAddr[addr], now, loginGuessWindow)
	l.all = recent(l.all, now, loginGlobalWindow)
	if len(mine) >= loginGuessLimit || len(l.all) >= loginGlobalLimit {
		l.store(addr, mine)
		return false
	}
	l.store(addr, append(mine, now))
	l.all = append(l.all, now)
	return true
}

func (l *loginLimiter) store(addr string, ts []time.Time) {
	if len(ts) == 0 {
		delete(l.byAddr, addr)
		return
	}
	l.byAddr[addr] = ts
}

// right gives back the slot a right password reserved at at.
func (l *loginLimiter) right(addr string, at time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.store(addr, without(l.byAddr[addr], at))
	l.all = without(l.all, at)
}

func without(ts []time.Time, at time.Time) []time.Time {
	for i, t := range ts {
		if t.Equal(at) {
			return append(ts[:i], ts[i+1:]...)
		}
	}
	return ts
}

// loginAddr is the client address a login guess is counted against: the
// connection's IP. vapulad is reached directly on the LAN, so forwarded
// headers, which a client can set, are not trusted.
func loginAddr(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		return r.RemoteAddr
	}
	return host
}
