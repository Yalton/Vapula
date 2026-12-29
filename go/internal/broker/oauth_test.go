package broker

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// fakeVendor stands in for the vendors' token endpoints; no test reaches a
// real one, since a refresh against a real login rotates its token.
type fakeVendor struct {
	calls  atomic.Int32
	status int
	mu     sync.Mutex
	bodies []map[string]string
	urls   []string
}

func (f *fakeVendor) do(method, url string, headers map[string]string, body []byte) (int, []byte, error) {
	n := f.calls.Add(1)
	var req map[string]string
	_ = json.Unmarshal(body, &req)
	f.mu.Lock()
	f.bodies, f.urls = append(f.bodies, req), append(f.urls, url)
	f.mu.Unlock()
	time.Sleep(20 * time.Millisecond) // let racing callers pile up
	if f.status != 0 {
		return f.status, []byte(`{"error":"invalid_grant","detail":"Bearer sk-ant-leaked"}`), nil
	}
	reply, _ := json.Marshal(map[string]any{
		"access_token": "access-" + string(rune('0'+n)), "refresh_token": "rotated-" + string(rune('0'+n)),
		"expires_in": 3600, "id_token": "id-new",
	})
	return 200, reply, nil
}

func writeLogin(t *testing.T, dir, provider string, data map[string]any) string {
	t.Helper()
	p := filepath.Join(dir, provider, loginFiles[provider])
	if err := os.MkdirAll(filepath.Dir(p), 0o700); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(data)
	if err := os.WriteFile(p, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	return p
}

func readBack(t *testing.T, path string) map[string]any {
	t.Helper()
	st, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if st.Mode().Perm() != 0o600 {
		t.Errorf("%s mode %o, want 600", path, st.Mode().Perm())
	}
	raw, _ := os.ReadFile(path)
	var out map[string]any
	_ = json.Unmarshal(raw, &out)
	return out
}

func newTestStore(dir string, v *fakeVendor, now time.Time) *CredentialStore {
	s := NewCredentialStore(dir, time.Minute)
	s.SetHTTP(v.do)
	s.SetClock(func() time.Time { return now })
	return s
}

// An expiring claude login is refreshed once, however many requests need
// it at the same moment, and the rotated refresh token is saved with the
// file's other fields (vap-4tf6.1).
func TestClaudeLoginIsRefreshedOnceBeforeItExpires(t *testing.T) {
	dir, now := t.TempDir(), time.Unix(1_800_000_000, 0)
	path := writeLogin(t, dir, "claude", map[string]any{
		"claudeAiOauth": map[string]any{"accessToken": "old", "refreshToken": "rt-old", "expiresAt": now.Add(30 * time.Second).UnixMilli(), "scopes": []string{"user:inference"}},
		"other":         "kept",
	})
	v := &fakeVendor{}
	s := newTestStore(dir, v, now)
	var wg sync.WaitGroup
	got := make([]string, 8)
	for i := range got {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			h, err := s.Headers("claude")
			if err != nil {
				t.Errorf("Headers: %v", err)
			}
			got[i] = h["Authorization"]
		}(i)
	}
	wg.Wait()
	if v.calls.Load() != 1 {
		t.Fatalf("token endpoint called %d times, want 1", v.calls.Load())
	}
	if v.urls[0] != claudeTokenURL || v.bodies[0]["refresh_token"] != "rt-old" || v.bodies[0]["client_id"] != claudeClientID || v.bodies[0]["grant_type"] != "refresh_token" {
		t.Fatalf("refresh request = %s %v", v.urls[0], v.bodies[0])
	}
	for _, h := range got {
		if h != "Bearer access-1" {
			t.Fatalf("Authorization = %q, want the refreshed token", h)
		}
	}
	saved := readBack(t, path)
	oauth := saved["claudeAiOauth"].(map[string]any)
	if oauth["refreshToken"] != "rotated-1" || oauth["expiresAt"] != float64(now.Add(time.Hour).UnixMilli()) || oauth["scopes"] == nil || saved["other"] != "kept" {
		t.Fatalf("saved login = %v", saved)
	}
	if s.State("claude") != "ok" {
		t.Fatalf("state = %s, want ready", s.State("claude"))
	}
	// Now fresh: no further refresh.
	if _, err := s.Headers("claude"); err != nil || v.calls.Load() != 1 {
		t.Fatalf("a fresh login was refreshed again (%d calls, %v)", v.calls.Load(), err)
	}
}

// Requests that all saw the same token rejected refresh it once; a caller
// whose token was already replaced does not refresh.
func TestRefreshOfARejectedTokenIsSingleFlight(t *testing.T) {
	dir, now := t.TempDir(), time.Unix(1_800_000_000, 0)
	writeLogin(t, dir, "claude", map[string]any{"claudeAiOauth": map[string]any{"accessToken": "stale", "refreshToken": "rt-1", "expiresAt": now.Add(time.Hour).UnixMilli()}})
	v := &fakeVendor{}
	s := newTestStore(dir, v, now)
	var wg sync.WaitGroup
	for i := 0; i < 6; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := s.Refresh("claude", "stale"); err != nil {
				t.Errorf("Refresh: %v", err)
			}
		}()
	}
	wg.Wait()
	if v.calls.Load() != 1 {
		t.Fatalf("token endpoint called %d times, want 1", v.calls.Load())
	}
	if err := s.Refresh("claude", "stale"); err != nil || v.calls.Load() != 1 {
		t.Fatalf("refresh of an already replaced token called the vendor (%d calls, %v)", v.calls.Load(), err)
	}
}

// A rejected refresh token means only a new login helps; a vendor outage
// may pass. Neither message carries a token, and a fresh login clears the
// needs-login verdict.
func TestRefreshFailuresAreJudgedAndRedacted(t *testing.T) {
	dir, now := t.TempDir(), time.Unix(1_800_000_000, 0)
	login := map[string]any{"claudeAiOauth": map[string]any{"accessToken": "old", "refreshToken": "rt-x", "expiresAt": now.UnixMilli()}}
	path := writeLogin(t, dir, "claude", login)

	s := newTestStore(dir, &fakeVendor{status: 503}, now)
	if _, err := s.Headers("claude"); !errors.Is(err, ErrRefreshFailed) || s.State("claude") != "error" {
		t.Fatalf("503: err %v state %s, want a refresh failure and error", err, s.State("claude"))
	}

	s = newTestStore(dir, &fakeVendor{status: 400}, now)
	_, err := s.Headers("claude")
	if !errors.Is(err, ErrNeedsLogin) || s.State("claude") != "needs-login" {
		t.Fatalf("400: err %v state %s, want needs-login", err, s.State("claude"))
	}
	if strings.Contains(err.Error(), "sk-ant") || strings.Contains(err.Error(), "rt-x") {
		t.Fatalf("error carries a token: %v", err)
	}
	if s.State("claude") != "needs-login" {
		t.Fatal("verdict did not hold while the file was unchanged")
	}
	later := time.Now().Add(time.Minute)
	writeLogin(t, dir, "claude", map[string]any{"claudeAiOauth": map[string]any{"accessToken": "new", "refreshToken": "rt-y", "expiresAt": now.Add(time.Hour).UnixMilli()}})
	_ = os.Chtimes(path, later, later)
	if s.State("claude") != "ok" {
		t.Fatalf("after a new login state = %s, want ready", s.State("claude"))
	}
}

// A codex login is refreshed when it was last refreshed over a day ago, and
// its requests carry the ChatGPT account id.
func TestCodexLoginRefreshAndAccountHeader(t *testing.T) {
	dir, now := t.TempDir(), time.Unix(1_800_000_000, 0)
	path := writeLogin(t, dir, "codex", map[string]any{
		"tokens":       map[string]any{"access_token": "old", "refresh_token": "rt-c", "account_id": "acct-1"},
		"last_refresh": now.Add(-25 * time.Hour).UTC().Format(time.RFC3339Nano),
	})
	v := &fakeVendor{}
	s := newTestStore(dir, v, now)
	h, err := s.Headers("codex")
	if err != nil || h["Authorization"] != "Bearer access-1" || h["ChatGPT-Account-Id"] != "acct-1" {
		t.Fatalf("Headers = %v, %v", h, err)
	}
	if v.urls[0] != codexTokenURL || v.bodies[0]["client_id"] != codexClientID {
		t.Fatalf("refresh request = %s %v", v.urls[0], v.bodies[0])
	}
	saved := readBack(t, path)
	tokens := saved["tokens"].(map[string]any)
	if tokens["refresh_token"] != "rotated-1" || tokens["id_token"] != "id-new" || tokens["account_id"] != "acct-1" ||
		!parseRFC3339(saved["last_refresh"].(string)).Equal(now) {
		t.Fatalf("saved login = %v", saved)
	}
	if _, err := s.Headers("codex"); err != nil || v.calls.Load() != 1 {
		t.Fatalf("a fresh codex login was refreshed again (%d calls, %v)", v.calls.Load(), err)
	}
}

// A refused refresh keeps the vendor's OAuth error code, never the rest of
// the body (vap-i6ch: Claude's refusal on 2026-12-28 said only "returned
// 400").
func TestARefusedRefreshSaysTheVendorsReason(t *testing.T) {
	for body, want := range map[string]string{
		`{"error":"invalid_grant","error_description":"Refresh token rt-secret not found"}`: " (invalid_grant)",
		`{"error":{"type":"invalid_grant","message":"x"}}`:                                  " (invalid_grant)",
		`{"error":"a long sentence with spaces"}`:                                           "",
		`not json`: "",
	} {
		got := oauthErrorCode([]byte(body))
		if got != want || strings.Contains(got, "rt-secret") {
			t.Errorf("%s: %q, want %q", body, got, want)
		}
	}
}
