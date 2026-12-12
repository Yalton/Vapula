package broker

import (
	"encoding/json"
	"strings"
	"sync"
	"testing"
	"time"
)

// usageVendor answers the token and usage endpoints; usage401 rejects the
// first n usage requests.
type usageVendor struct {
	mu       sync.Mutex
	calls    map[string]int
	headers  []map[string]string
	usage401 int
	reply    map[string]string
}

func (v *usageVendor) do(method, url string, headers map[string]string, body []byte) (int, []byte, error) {
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.calls == nil {
		v.calls = map[string]int{}
	}
	v.calls[url]++
	if url == claudeTokenURL || url == codexTokenURL {
		raw, _ := json.Marshal(map[string]any{"access_token": "fresh", "refresh_token": "rt-2", "expires_in": 3600})
		return 200, raw, nil
	}
	v.headers = append(v.headers, headers)
	if v.usage401 > 0 {
		v.usage401--
		return 401, nil, nil
	}
	return 200, []byte(v.reply[url]), nil
}

func (v *usageVendor) count(url string) int {
	v.mu.Lock()
	defer v.mu.Unlock()
	return v.calls[url]
}

func usageStore(t *testing.T, v *usageVendor, now time.Time) *CredentialStore {
	dir := t.TempDir()
	writeLogin(t, dir, "claude", map[string]any{"claudeAiOauth": map[string]any{"accessToken": "a", "refreshToken": "rt", "expiresAt": now.Add(time.Hour).UnixMilli()}})
	writeLogin(t, dir, "codex", map[string]any{"tokens": map[string]any{"access_token": "c", "refresh_token": "rt", "account_id": "acct"}, "last_refresh": now.UTC().Format(time.RFC3339Nano)})
	s := NewCredentialStore(dir, time.Minute)
	s.SetHTTP(v.do)
	s.SetClock(func() time.Time { return now })
	return s
}

// The broker's status reports each subscription's usage the way the
// Python broker did, polled at most once a minute (vap-4tf6.2).
func TestStatusReportsUsageWindowsInThePythonShape(t *testing.T) {
	now := time.Unix(1_800_000_000, 0)
	v := &usageVendor{reply: map[string]string{
		claudeUsageURL: `{"five_hour":null,"seven_day":{"utilization":40,"resets_at":"2027-01-15T10:00:00.123456789Z"}}`,
		codexUsageURL:  `{"rate_limit":{"primary_window":{"used_percent":16,"limit_window_seconds":604800,"reset_after_seconds":3600}}}`,
	}}
	s := usageStore(t, v, now)
	st := s.Status()
	raw, _ := json.Marshal(st)
	var got map[string]map[string]any
	_ = json.Unmarshal(raw, &got)
	c := got["claude"]
	if c["state"] != "ok" || c["detail"] != "" {
		t.Fatalf("claude = %v", c)
	}
	cw := c["window"].(map[string]any)
	if cw["five_hour"] != 0.0 || cw["seven_day"] != 40.0 || cw["resets_at"].(map[string]any)["seven_day"] == nil {
		t.Fatalf("claude window = %v", cw)
	}
	xw := got["codex"]["window"].(map[string]any)
	if got["codex"]["state"] != "ok" || xw["seven_day"] != 16.0 || xw["five_hour"] != nil ||
		xw["resets_at"].(map[string]any)["seven_day"] != float64(now.Unix()+3600) {
		t.Fatalf("codex = %v", got["codex"])
	}
	for _, h := range v.headers {
		if h["Authorization"] == "Bearer a" && h["anthropic-beta"] != claudeBeta {
			t.Fatalf("claude usage request without the beta header: %v", h)
		}
		if h["Authorization"] == "Bearer c" && h["ChatGPT-Account-Id"] != "acct" {
			t.Fatalf("codex usage request without the account id: %v", h)
		}
	}
	s.Status()
	if v.count(claudeUsageURL) != 1 || v.count(codexUsageURL) != 1 {
		t.Fatalf("usage polled again within the TTL: %v", v.calls)
	}
	s.ForgetUsage("claude")
	s.Status()
	if v.count(claudeUsageURL) != 2 || v.count(codexUsageURL) != 1 {
		t.Fatalf("ForgetUsage(claude) polls = %v, want claude again only", v.calls)
	}
}

// A usage endpoint that rejects the token gets one refresh and one retry;
// a token rejected again right after its refresh needs a new login.
func TestRejectedUsageTokenIsRefreshedOnce(t *testing.T) {
	now := time.Unix(1_800_000_000, 0)
	v := &usageVendor{usage401: 1, reply: map[string]string{claudeUsageURL: `{"five_hour":{"utilization":3},"seven_day":{"utilization":9}}`}}
	s := usageStore(t, v, now)
	st := s.pollStatus("claude")
	if st.State != "ok" || st.Window["five_hour"] != 3.0 || v.count(claudeTokenURL) != 1 || v.count(claudeUsageURL) != 2 {
		t.Fatalf("status %+v after one 401, calls %v; want ok after one refresh and a retry", st, v.calls)
	}

	v = &usageVendor{usage401: 5}
	s = usageStore(t, v, now)
	st = s.pollStatus("claude")
	if st.State != "needs-login" || !strings.Contains(st.Detail, "freshly refreshed") || v.count(claudeTokenURL) != 1 {
		t.Fatalf("status %+v, calls %v; want needs-login after one refresh", st, v.calls)
	}
	if s.State("claude") != "needs-login" {
		t.Fatalf("State = %s, want needs-login", s.State("claude"))
	}
}

// A provider without a login, or whose usage reply is malformed, is
// reported, not hidden, and the others still are.
func TestStatusReportsMissingLoginsAndBadReplies(t *testing.T) {
	now := time.Unix(1_800_000_000, 0)
	v := &usageVendor{reply: map[string]string{codexUsageURL: `{"rate_limit":{"primary_window":{"used_percent":5,"limit_window_seconds":18000}}}`}}
	dir := t.TempDir()
	writeLogin(t, dir, "codex", map[string]any{"tokens": map[string]any{"access_token": "c", "refresh_token": "rt"}, "last_refresh": now.UTC().Format(time.RFC3339Nano)})
	s := NewCredentialStore(dir, time.Minute)
	s.SetHTTP(v.do)
	s.SetClock(func() time.Time { return now })
	st := s.Status()
	if st["claude"].State != "needs-login" || st["claude"].Detail == "" {
		t.Fatalf("claude without a login = %+v", st["claude"])
	}
	if st["codex"].State != "error" || !strings.Contains(st["codex"].Detail, "missing weekly window") {
		t.Fatalf("codex without a weekly window = %+v", st["codex"])
	}
	if st["waygate"].State != "needs-login" {
		t.Fatalf("waygate without a key = %+v", st["waygate"])
	}
}
