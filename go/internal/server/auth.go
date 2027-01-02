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
	"time"

	"golang.org/x/crypto/scrypt"

	"vapula.dev/vapula/internal/hostconfig"
)

const sessionCookieName = "vapula_session"

// webSessionLifetime is how long an owner login lasts. Logins are kept in the database, so a
// vapulad restart (each deploy) no longer signs the owner out and drops the click that met the
// expired login, such as an Inbox answer (vap-9qjw).
const webSessionLifetime = 30 * 24 * time.Hour

// AuthManager handles optional operator password sessions and API bearer tokens.
type AuthManager struct {
	password       string
	passwordScrypt string

	mu          sync.RWMutex
	sessions    map[string]time.Time // cookie -> when the login expires
	tokens      map[string]string    // raw token -> client name
	tokenHashes map[string]string    // sha256 hex -> client name
	// passwordSetAt is when Settings last changed the password (unix); logins
	// saved before it are over.
	passwordSetAt      int64
	credentialFailures []time.Time // wrong current passwords typed in Settings
}

// NewAuthManager creates an AuthManager. An empty password allows LAN-only access.
func NewAuthManager(password string) *AuthManager {
	return &AuthManager{
		password:    password,
		sessions:    make(map[string]time.Time),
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
	if s.refuseUnreadableConfig(w, r) {
		return
	}
	if s.authRequired && s.auth.password == "" && s.auth.currentPassword() == "" {
		writeError(w, r, http.StatusUnauthorized, "no password is set; run: vapula password", "password", nil)
		return
	}
	addr, guessAt := loginAddr(r), time.Now()
	if !s.loginGuesses.reserve(addr, guessAt) {
		writeError(w, r, http.StatusTooManyRequests, "too many wrong passwords; try again later", "password", nil)
		return
	}
	if stored := s.auth.currentPassword(); stored != "" {
		if !CheckScryptPassword(stored, body.Password) {
			writeError(w, r, http.StatusUnauthorized, "invalid password", "password", nil)
			return
		}
	} else if s.auth.password != "" && subtle.ConstantTimeCompare([]byte(body.Password), []byte(s.auth.password)) != 1 {
		writeError(w, r, http.StatusUnauthorized, "invalid password", "password", nil)
		return
	}
	s.loginGuesses.right(addr, guessAt)
	raw := make([]byte, 24)
	_, _ = rand.Read(raw)
	sid := hex.EncodeToString(raw)

	now := time.Now()
	if s.store != nil {
		if err := s.store.SaveWebSession(r.Context(), tokenSHA256(sid), now, now.Add(webSessionLifetime)); err != nil {
			writeError(w, r, http.StatusInternalServerError, "could not save the login", "", nil)
			return
		}
	}
	s.auth.mu.Lock()
	s.auth.sessions[sid] = now.Add(webSessionLifetime)
	s.auth.mu.Unlock()

	http.SetCookie(w, &http.Cookie{
		Name:     sessionCookieName,
		Value:    sid,
		Path:     "/",
		MaxAge:   int(webSessionLifetime / time.Second),
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
	})
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) requireAuth(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s.refuseUnreadableConfig(w, r) {
			return
		}
		if !s.authRequired && s.auth.password == "" && s.auth.currentPassword() == "" {
			next.ServeHTTP(w, r)
			return
		}
		if c, err := r.Cookie(sessionCookieName); err == nil {
			if s.validWebSession(r, c.Value) {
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
				var c *hostconfig.VapulaAPIClient
				if okHash {
					c = s.apiClient(name)
				}
				if c.Scoped() {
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
func (s *Server) apiClient(name string) *hostconfig.VapulaAPIClient {
	for i := range s.vapulaCfg.APIClients {
		if s.vapulaCfg.APIClients[i].Name == name {
			return &s.vapulaCfg.APIClients[i]
		}
	}
	return nil
}

// validWebSession says whether cookie is a live owner login: one this process issued, or one
// saved before a restart and made after the password was last set, which is then cached in
// memory again.
func (s *Server) validWebSession(r *http.Request, cookie string) bool {
	now := time.Now()
	s.auth.mu.RLock()
	expires, cached := s.auth.sessions[cookie]
	s.auth.mu.RUnlock()
	if cached || s.store == nil || cookie == "" {
		return cached && now.Before(expires)
	}
	createdAt, expiresAt, err := s.store.WebSession(r.Context(), tokenSHA256(cookie))
	if err != nil || !now.Before(expiresAt) {
		return false
	}
	// A login made before `vapula password` last changed the password is over (vap-dqju.7).
	s.auth.mu.RLock()
	set := max(s.vapulaCfg.PasswordSetAt, s.auth.passwordSetAt)
	s.auth.mu.RUnlock()
	if set > 0 && createdAt.Unix() < set {
		return false
	}
	s.auth.mu.Lock()
	s.auth.sessions[cookie] = expiresAt
	s.auth.mu.Unlock()
	return true
}

func tokenSHA256(token string) string {
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:])
}
