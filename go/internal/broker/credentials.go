package broker

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// ProviderStatus is one provider's entry in the broker's status, in the
// shape the Python broker reported: state "ok", "needs-login", "error" or
// "off"; the usage window when it could be read; and what went wrong.
type ProviderStatus struct {
	State  string `json:"state"`
	Window Window `json:"window"`
	Detail string `json:"detail"`
	// ReadAt is when Window was read from the vendor; zero without one.
	ReadAt time.Time `json:"read_at,omitzero"`
}

// CredentialStore holds the broker's single copy of each provider's login
// and refreshes it. Only this process reads or refreshes these files.
// Refreshes are single-flight per provider, because a vendor may invalidate
// the old refresh token when it issues a new one: two refreshers racing
// would log the fleet out.
type CredentialStore struct {
	dir     string
	pollTTL time.Duration
	clock   func() time.Time
	http    HTTPDoer

	mu     sync.Mutex
	cached map[string]cachedStatus

	refreshMu map[string]*sync.Mutex
	stateMu   sync.Mutex
	verdict   map[string]loginVerdict
}

// loginVerdict is a provider's last judged state and the identity of the
// file it judged: a needs-login verdict holds only while the file is
// unchanged, so a fresh login clears it.
type loginVerdict struct {
	state string
	seen  fileSignature
}

type fileSignature struct {
	ok    bool
	mtime int64
	size  int64
}

// NewCredentialStore creates a CredentialStore rooted at dir (0700).
func NewCredentialStore(dir string, pollTTL time.Duration) *CredentialStore {
	if pollTTL <= 0 {
		pollTTL = 2 * time.Minute
	}
	s := &CredentialStore{
		dir:       dir,
		pollTTL:   pollTTL,
		clock:     time.Now,
		http:      DefaultHTTP,
		cached:    make(map[string]cachedStatus),
		refreshMu: map[string]*sync.Mutex{},
		verdict:   map[string]loginVerdict{},
	}
	for p := range loginFiles {
		s.refreshMu[p] = &sync.Mutex{}
	}
	return s
}

// SetHTTP replaces the client for the vendors' token endpoints (tests).
func (s *CredentialStore) SetHTTP(do HTTPDoer) { s.http = do }

// SetClock replaces the store's clock (tests).
func (s *CredentialStore) SetClock(clock func() time.Time) { s.clock = clock }

type storedCred struct {
	AccessToken string `json:"access_token"`
	APIKey      string `json:"api_key"`
	HeaderName  string `json:"header_name"`
}

func (s *CredentialStore) loginPath(provider string) string {
	return filepath.Join(s.dir, provider, loginFiles[provider])
}

func (s *CredentialStore) signature(provider string) fileSignature {
	st, err := os.Stat(s.loginPath(provider))
	if err != nil {
		return fileSignature{}
	}
	return fileSignature{ok: true, mtime: st.ModTime().UnixNano(), size: st.Size()}
}

func (s *CredentialStore) mark(provider, state string) {
	s.stateMu.Lock()
	s.verdict[provider] = loginVerdict{state: state, seen: s.signature(provider)}
	s.stateMu.Unlock()
}

// markErr records what a failed refresh or read means for the provider.
func (s *CredentialStore) markErr(provider string, err error) {
	if errors.Is(err, ErrNeedsLogin) {
		// Logged: the vendor's reason is otherwise lost (vap-i6ch).
		fmt.Fprintf(os.Stderr, "vapula-broker: %s sign-in refused: %v\n", provider, err)
		s.mark(provider, "needs-login")
	} else {
		s.mark(provider, "error")
	}
}

// hasLogin reports whether provider has an OAuth login file.
func (s *CredentialStore) hasLogin(provider string) bool {
	_, ok := loginFiles[provider]
	return ok && s.signature(provider).ok
}

// accessToken is the provider's current access token, or "".
func (s *CredentialStore) accessToken(provider string) string {
	data, err := readLogin(s.loginPath(provider))
	if err != nil {
		return ""
	}
	if provider == "claude" {
		return text(object(data, "claudeAiOauth"), "accessToken")
	}
	return text(object(data, "tokens"), "access_token")
}

// needsRefresh reports whether the login should be refreshed before use:
// a claude token about to expire, a codex login not refreshed for a day.
func (s *CredentialStore) needsRefresh(provider string) (bool, error) {
	data, err := readLogin(s.loginPath(provider))
	if err != nil {
		return false, err
	}
	now := s.clock()
	if provider == "claude" {
		exp, _ := object(data, "claudeAiOauth")["expiresAt"].(float64)
		return time.UnixMilli(int64(exp)).Sub(now) < claudeExpiryBuffer, nil
	}
	last := parseRFC3339(text(data, "last_refresh"))
	return last.IsZero() || now.Sub(last) > codexStaleAfter, nil
}

func (s *CredentialStore) refreshLocked(provider string) error {
	refresh := refreshClaude
	if provider == "codex" {
		refresh = refreshCodex
	}
	if err := refresh(s.http, s.loginPath(provider), s.clock()); err != nil {
		s.markErr(provider, err)
		return err
	}
	s.mark(provider, "ok")
	return nil
}

// refreshIfDue refreshes the login when needsRefresh says so, unless
// another caller already did while this one waited.
func (s *CredentialStore) refreshIfDue(provider string) error {
	mu := s.refreshMu[provider]
	mu.Lock()
	defer mu.Unlock()
	due, err := s.needsRefresh(provider)
	if err != nil {
		s.markErr(provider, err)
		return err
	}
	if !due {
		return nil
	}
	return s.refreshLocked(provider)
}

// Refresh refreshes provider's login after the vendor rejected staleToken.
// Concurrent callers that all saw the same token rejected refresh once: the
// rest find the file already holds a new token and use it.
func (s *CredentialStore) Refresh(provider, staleToken string) error {
	mu, ok := s.refreshMu[provider]
	if !ok {
		return fmt.Errorf("%s has no refreshable login", provider)
	}
	mu.Lock()
	defer mu.Unlock()
	if staleToken != "" && s.accessToken(provider) != staleToken {
		return nil
	}
	return s.refreshLocked(provider)
}

// Headers returns the upstream auth headers for provider, refreshing an
// OAuth login first when it is due. A codex login also sends its
// ChatGPT-Account-Id: Headroom routes a request to chatgpt.com only when
// that header is present, even empty.
func (s *CredentialStore) Headers(provider string) (map[string]string, error) {
	if !validProvs[provider] {
		return nil, errors.New("unknown provider")
	}
	if !s.hasLogin(provider) {
		name, val, err := s.apiKeyHeader(provider)
		if err != nil {
			return nil, err
		}
		return map[string]string{name: val}, nil
	}
	if err := s.refreshIfDue(provider); err != nil {
		return nil, err
	}
	data, err := readLogin(s.loginPath(provider))
	if err != nil {
		s.markErr(provider, err)
		return nil, err
	}
	if provider == "claude" {
		tok := text(object(data, "claudeAiOauth"), "accessToken")
		if tok == "" {
			s.mark(provider, "needs-login")
			return nil, needsLogin("claude login has no accessToken")
		}
		return map[string]string{"Authorization": "Bearer " + tok}, nil
	}
	tokens := object(data, "tokens")
	tok := text(tokens, "access_token")
	if tok == "" {
		s.mark(provider, "needs-login")
		return nil, needsLogin("codex login has no access_token")
	}
	return map[string]string{"Authorization": "Bearer " + tok, "ChatGPT-Account-Id": text(tokens, "account_id")}, nil
}

// apiKeyHeader reads a provider's static key from <provider>/token.json
// (the waygate key, or an API key in place of an OAuth login).
func (s *CredentialStore) apiKeyHeader(provider string) (string, string, error) {
	path := filepath.Join(s.dir, provider, "token.json")
	raw, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return "", "", errors.New(provider + " needs login")
		}
		return "", "", err
	}
	var cred storedCred
	if err := json.Unmarshal(raw, &cred); err != nil {
		return "", "", errors.New("corrupt credential file")
	}
	if tok := strings.TrimSpace(cred.APIKey); tok != "" {
		hdr := strings.TrimSpace(cred.HeaderName)
		if hdr == "" {
			if provider == "claude" {
				hdr = "x-api-key"
			} else {
				hdr = "Authorization"
			}
		}
		if strings.EqualFold(hdr, "Authorization") && !strings.HasPrefix(strings.ToLower(tok), "bearer ") {
			tok = "Bearer " + tok
		}
		return hdr, tok, nil
	}
	if tok := strings.TrimSpace(cred.AccessToken); tok != "" {
		return "Authorization", "Bearer " + tok, nil
	}
	return "", "", errors.New(provider + " needs login")
}

// State reports "ok", "needs-login" or "error" for provider without
// exposing secrets or calling a vendor. A reading of the file proves
// nothing about the login, so only a refresh (or a rewritten file) clears
// a needs-login verdict.
func (s *CredentialStore) State(provider string) string {
	if !s.hasLogin(provider) {
		if _, _, err := s.apiKeyHeader(provider); err != nil {
			return "needs-login"
		}
		return "ok"
	}
	s.stateMu.Lock()
	v, ok := s.verdict[provider]
	s.stateMu.Unlock()
	if !ok || (v.state == "needs-login" && v.seen != s.signature(provider)) {
		return "ok"
	}
	return v.state
}

type cachedStatus struct {
	st ProviderStatus
	at time.Time
}

// Status reports each provider's login state and usage window. A window is
// polled at most once per pollTTL; ForgetUsage drops it sooner. A provider
// without an OAuth login (waygate, a static key) reports its state only.
func (s *CredentialStore) Status() map[string]ProviderStatus {
	out := make(map[string]ProviderStatus, len(validProvs))
	for prov := range validProvs {
		if _, oauth := loginFiles[prov]; !oauth {
			st := ProviderStatus{State: s.State(prov)}
			if st.State != "ok" {
				st.Detail = "no usable login"
			}
			out[prov] = st
			continue
		}
		out[prov] = s.pollStatus(prov)
	}
	return out
}

func (s *CredentialStore) pollStatus(prov string) ProviderStatus {
	if !s.hasLogin(prov) {
		s.mark(prov, "needs-login")
		return ProviderStatus{State: "needs-login", Detail: "no usable login"}
	}
	now := s.clock()
	s.mu.Lock()
	prev, ok := s.cached[prov]
	s.mu.Unlock()
	if ok && now.Sub(prev.at) < s.pollTTL {
		return prev.st
	}
	w, err := s.usage(prov)
	st := ProviderStatus{State: "ok", Window: w, ReadAt: now}
	if err != nil {
		if errors.Is(err, ErrNeedsLogin) {
			st.State = "needs-login"
		} else {
			st.State = "error"
		}
		s.mark(prov, st.State)
		st.Window, st.Detail, st.ReadAt = nil, Redact(err.Error()), time.Time{}
	} else {
		s.mark(prov, "ok")
	}
	s.mu.Lock()
	s.cached[prov] = cachedStatus{st: st, at: now}
	s.mu.Unlock()
	return st
}

// ForgetUsage clears cached usage data for provider (or all providers if empty).
func (s *CredentialStore) ForgetUsage(provider string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if provider == "" {
		s.cached = make(map[string]cachedStatus)
		return
	}
	delete(s.cached, provider)
}
