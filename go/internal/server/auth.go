package server

import (
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"strings"
	"sync"

	"golang.org/x/crypto/scrypt"
)

const sessionCookieName = "vapula_session"

// AuthManager handles optional operator password sessions and API bearer tokens.
type AuthManager struct {
	password       string
	passwordScrypt string

	mu          sync.RWMutex
	sessions    map[string]bool
	tokens      map[string]string // raw token -> client name
	tokenHashes map[string]string // sha256 hex -> client name
}

// NewAuthManager creates an AuthManager. An empty password allows LAN-only access.
func NewAuthManager(password string) *AuthManager {
	return &AuthManager{
		password:    password,
		sessions:    make(map[string]bool),
		tokens:      make(map[string]string),
		tokenHashes: make(map[string]string),
	}
}

// SetPasswordScrypt enables scrypt password verification ("<salt_hex>:<digest_hex>").
func (a *AuthManager) SetPasswordScrypt(stored string) {
	a.mu.Lock()
	a.passwordScrypt = strings.TrimSpace(stored)
	a.mu.Unlock()
}

// AddBearerHash registers a SHA-256 hex hashed API client bearer token.
func (a *AuthManager) AddBearerHash(sha256Hex, client string) {
	if sha256Hex == "" {
		return
	}
	a.mu.Lock()
	a.tokenHashes[strings.ToLower(strings.TrimSpace(sha256Hex))] = client
	a.mu.Unlock()
}

// CheckScryptPassword verifies password against Python hashlib.scrypt (n=16384, r=8, p=1, dklen=32).
func CheckScryptPassword(stored, password string) bool {
	saltHex, digestHex, ok := strings.Cut(stored, ":")
	if !ok || saltHex == "" || digestHex == "" {
		return false
	}
	salt, err1 := hex.DecodeString(saltHex)
	expected, err2 := hex.DecodeString(digestHex)
	if err1 != nil || err2 != nil || len(expected) == 0 {
		return false
	}
	got, err := scrypt.Key([]byte(password), salt, 16384, 8, 1, len(expected))
	if err != nil {
		return false
	}
	return subtle.ConstantTimeCompare(got, expected) == 1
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
	if s.auth.passwordScrypt != "" {
		if !CheckScryptPassword(s.auth.passwordScrypt, body.Password) {
			writeError(w, r, http.StatusUnauthorized, "invalid password", "password", nil)
			return
		}
	} else if s.auth.password != "" && subtle.ConstantTimeCompare([]byte(body.Password), []byte(s.auth.password)) != 1 {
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
		if s.auth.password == "" && s.auth.passwordScrypt == "" {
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
			sum := sha256.Sum256([]byte(tok))
			hashHex := hex.EncodeToString(sum[:])
			s.auth.mu.RLock()
			_, okRaw := s.auth.tokens[tok]
			name, okHash := s.auth.tokenHashes[hashHex]
			s.auth.mu.RUnlock()
			if okRaw || okHash {
				var c *VapulaAPIClient
				if okHash {
					c = s.apiClient(name)
				}
				if c.scoped() {
					if status, msg := s.guardScope(r, c); status != 0 {
						writeError(w, r, status, msg, "", nil)
						return
					}
				}
				next.ServeHTTP(w, withClient(r, c))
				return
			}
		}
		writeError(w, r, http.StatusUnauthorized, "login required", "", nil)
	})
}

// apiClient is the api_clients entry named name, or nil.
func (s *Server) apiClient(name string) *VapulaAPIClient {
	for i := range s.vapulaCfg.APIClients {
		if s.vapulaCfg.APIClients[i].Name == name {
			return &s.vapulaCfg.APIClients[i]
		}
	}
	return nil
}
