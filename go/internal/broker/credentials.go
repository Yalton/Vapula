package broker

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// ProviderStatus summarizes credential readiness and cached usage state.
type ProviderStatus struct {
	State     string         `json:"state"` // "ready" | "needs-login" | "unavailable"
	Error     string         `json:"error,omitempty"`
	Usage     map[string]any `json:"usage,omitempty"`
	CheckedAt int64          `json:"checked_at,omitempty"`
}

// UsagePoller fetches current provider usage windows within ctx.
type UsagePoller func(ctx context.Context, provider string) (map[string]any, error)

// CredentialStore loads provider auth material from disk and caches usage polls.
type CredentialStore struct {
	dir     string
	poller  UsagePoller
	pollTTL time.Duration
	clock   func() time.Time

	mu     sync.Mutex
	cached map[string]ProviderStatus
}

// NewCredentialStore creates a CredentialStore rooted at dir (0700).
func NewCredentialStore(dir string, poller UsagePoller, pollTTL time.Duration) *CredentialStore {
	if pollTTL <= 0 {
		pollTTL = 2 * time.Minute
	}
	return &CredentialStore{
		dir:     dir,
		poller:  poller,
		pollTTL: pollTTL,
		clock:   time.Now,
		cached:  make(map[string]ProviderStatus),
	}
}

type storedCred struct {
	AccessToken string `json:"access_token"`
	APIKey      string `json:"api_key"`
	HeaderName  string `json:"header_name"`
}

// AuthHeader returns the upstream header name and value for provider.
func (s *CredentialStore) AuthHeader(provider string) (string, string, error) {
	if !validProvs[provider] {
		return "", "", errors.New("unknown provider")
	}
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

// State reports "ready" or "needs-login" for provider without exposing secrets.
func (s *CredentialStore) State(provider string) string {
	_, _, err := s.AuthHeader(provider)
	if err != nil {
		return "needs-login"
	}
	return "ready"
}

// Status returns readiness and bounded-TTL usage windows for all known providers.
func (s *CredentialStore) Status(ctx context.Context) map[string]ProviderStatus {
	out := make(map[string]ProviderStatus, len(validProvs))
	now := s.clock()
	for prov := range validProvs {
		st := ProviderStatus{State: s.State(prov)}
		if s.poller != nil && st.State == "ready" {
			s.mu.Lock()
			prev, ok := s.cached[prov]
			s.mu.Unlock()
			if ok && now.Unix()-prev.CheckedAt < int64(s.pollTTL.Seconds()) {
				st = prev
			} else {
				pollCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
				usage, err := s.poller(pollCtx, prov)
				cancel()
				st.CheckedAt = now.Unix()
				if err != nil {
					st.Error = err.Error()
				} else {
					st.Usage = usage
				}
				s.mu.Lock()
				s.cached[prov] = st
				s.mu.Unlock()
			}
		}
		out[prov] = st
	}
	return out
}

// ForgetUsage clears cached usage data for provider (or all providers if empty).
func (s *CredentialStore) ForgetUsage(provider string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if provider == "" {
		s.cached = make(map[string]ProviderStatus)
		return
	}
	delete(s.cached, provider)
}
