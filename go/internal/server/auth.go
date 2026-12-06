package server

import (
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"strings"
	"sync"
)

const sessionCookieName = "vapula_session"

// AuthManager handles optional operator password sessions and API bearer tokens.
type AuthManager struct {
	password string

	mu       sync.RWMutex
	sessions map[string]bool
	tokens   map[string]string // token -> client name
}

// NewAuthManager creates an AuthManager. An empty password allows LAN-only access.
func NewAuthManager(password string) *AuthManager {
	return &AuthManager{
		password: password,
		sessions: make(map[string]bool),
		tokens:   make(map[string]string),
	}
}

// AddBearerToken registers an API client bearer token.
func (a *AuthManager) AddBearerToken(token, client string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.tokens[token] = client
}

func (s *Server) handleLogin(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Password string `json:"password"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
		return
	}
	if s.auth.password != "" && subtle.ConstantTimeCompare([]byte(body.Password), []byte(s.auth.password)) != 1 {
		writeError(w, r, http.StatusUnauthorized, "invalid password", "password", nil)
		return
	}
	raw := make([]byte, 24)
	_, _ = rand.Read(raw)
	sid := hex.EncodeToString(raw)

	s.auth.mu.Lock()
	s.auth.sessions[sid] = true
	s.auth.mu.Unlock()

	http.SetCookie(w, &http.Cookie{
		Name:     sessionCookieName,
		Value:    sid,
		Path:     "/",
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
	})
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) requireAuth(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s.auth.password == "" {
			next.ServeHTTP(w, r)
			return
		}
		if c, err := r.Cookie(sessionCookieName); err == nil {
			s.auth.mu.RLock()
			ok := s.auth.sessions[c.Value]
			s.auth.mu.RUnlock()
			if ok {
				next.ServeHTTP(w, r)
				return
			}
		}
		if hdr := strings.TrimSpace(r.Header.Get("Authorization")); len(hdr) > 7 && strings.EqualFold(hdr[:7], "Bearer ") {
			tok := strings.TrimSpace(hdr[7:])
			s.auth.mu.RLock()
			_, ok := s.auth.tokens[tok]
			s.auth.mu.RUnlock()
			if ok {
				next.ServeHTTP(w, r)
				return
			}
		}
		writeError(w, r, http.StatusUnauthorized, "login required", "", nil)
	})
}
