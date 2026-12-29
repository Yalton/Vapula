package broker

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// proxyRig is a broker proxy in front of a fake vendor, with a claude
// login that does not need refreshing.
type proxyRig struct {
	t        *testing.T
	grants   *GrantTable
	creds    *CredentialStore
	proxy    *httptest.Server
	usageDir string
}

func newProxyRig(t *testing.T, vendor http.HandlerFunc, accessToken string) *proxyRig {
	t.Helper()
	dir := t.TempDir()
	now := time.Now()
	writeLogin(t, filepath.Join(dir, "credentials"), "claude", map[string]any{"claudeAiOauth": map[string]any{
		"accessToken": accessToken, "refreshToken": "rt-1", "expiresAt": now.Add(time.Hour).UnixMilli()}})
	up := httptest.NewServer(vendor)
	t.Cleanup(up.Close)
	r := &proxyRig{t: t, usageDir: filepath.Join(dir, "usage")}
	r.grants = NewGrantTable(r.usageDir, nil)
	r.creds = NewCredentialStore(filepath.Join(dir, "credentials"), time.Minute)
	h, err := NewProxyHandler(r.grants, r.creds, up.URL)
	if err != nil {
		t.Fatal(err)
	}
	r.proxy = httptest.NewServer(h)
	t.Cleanup(r.proxy.Close)
	return r
}

func (r *proxyRig) register(budget int64) string {
	r.t.Helper()
	var b *int64
	if budget > 0 {
		b = &budget
	}
	tok, err := r.grants.Register("fleet-worker-0123456789abcdef", "claude", b, 600)
	if err != nil {
		r.t.Fatal(err)
	}
	return tok
}

func (r *proxyRig) post(token, path, body string, headers map[string]string) (int, string) {
	r.t.Helper()
	req, _ := http.NewRequest(http.MethodPost, r.proxy.URL+path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+token)
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		r.t.Fatalf("POST %s: %v", path, err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(raw)
}

func (r *proxyRig) usage() UsageRecord {
	r.t.Helper()
	return r.grants.Live()["fleet-worker-0123456789abcdef"].UsageRecord
}

const sseReply = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":30,\"cache_read_input_tokens\":5}}}\n\n" +
	"data: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":25}}\n\ndata: {\"type\":\"message_stop\"}\n\n"

// A worker's token never reaches the vendor: the proxy swaps in the real
// login, passes only allow-listed headers, refuses paths and models the
// grant does not cover, and charges what the vendor reports (vap-4tf6.3).
func TestProxyForwardsOnlyAllowedRequestsAndChargesThem(t *testing.T) {
	var mu sync.Mutex
	var seen http.Header
	r := newProxyRig(t, func(w http.ResponseWriter, req *http.Request) {
		mu.Lock()
		seen = req.Header.Clone()
		mu.Unlock()
		w.Header().Set("Set-Cookie", "vendor=secret")
		w.Header().Set("Anthropic-Ratelimit-Requests-Remaining", "9")
		body, _ := io.ReadAll(req.Body)
		if strings.Contains(string(body), `"stream":true`) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, sseReply)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"msg_1","usage":{"input_tokens":40,"output_tokens":15}}`)
	}, "real-access")
	tok := r.register(0)

	st, _ := r.post(tok, "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":10}`,
		map[string]string{"X-Evil": "1", "X-Stainless-Lang": "js", "Cookie": "c=1"})
	if st != 200 {
		t.Fatalf("json status %d", st)
	}
	mu.Lock()
	if got := seen.Get("Authorization"); got != "Bearer real-access" {
		t.Errorf("vendor saw Authorization %q", got)
	}
	if seen.Get("X-Evil") != "" || seen.Get("Cookie") != "" || seen.Get("X-Stainless-Lang") != "js" {
		t.Errorf("header allow-list not applied: %v", seen)
	}
	if !strings.Contains(seen.Get("Anthropic-Beta"), oauthBeta) {
		t.Errorf("anthropic-beta %q lacks %s", seen.Get("Anthropic-Beta"), oauthBeta)
	}
	mu.Unlock()

	req, _ := http.NewRequest(http.MethodPost, r.proxy.URL+"/v1/messages", strings.NewReader(`{"model":"claude-opus-5-5","max_tokens":10,"stream":true}`))
	req.Header.Set("x-api-key", tok)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if string(raw) != sseReply || resp.Header.Get("Set-Cookie") != "" || resp.Header.Get("Anthropic-Ratelimit-Requests-Remaining") != "9" {
		t.Fatalf("stream not passed through as allowed: %q %v", raw, resp.Header)
	}

	for _, c := range []struct{ path, body, want string }{
		{"/v1/complete", `{"model":"claude-opus-5-5","max_tokens":1}`, "path not allowed"},
		{"/v1/messages", `{"model":"gpt-5","max_tokens":1}`, "model not allowed"},
		{"/v1/messages", `{"model":"claude-opus-5-5"}`, "max_tokens required"},
		{"/v1/messages", `not json`, "not JSON"},
	} {
		if st, body := r.post(tok, c.path, c.body, nil); st != 403 || !strings.Contains(body, c.want) {
			t.Errorf("%s %s: %d %s, want 403 %q", c.path, c.body, st, body, c.want)
		}
	}
	if st, _ := r.post(tok, "/v1/messages/count_tokens", `{"model":"claude-opus-5-5"}`, nil); st != 200 {
		t.Errorf("count_tokens status %d", st)
	}
	if st, _ := r.post("not-a-grant", "/v1/messages", `{}`, nil); st != 401 {
		t.Errorf("unknown token status %d", st)
	}

	u := r.usage()
	// 40+15 from JSON, 35+25 from SSE; count_tokens is free.
	if u.InputTokens != 75 || u.OutputTokens != 40 || u.Requests != 3 || u.Denied != 4 {
		t.Fatalf("usage %+v", u)
	}
}

// A budget is held against each request's worst case before it is sent,
// so a worker near its limit cannot overshoot it; at SoftLimitFraction the
// next request carries a one-time wrap-up notice.
func TestBudgetIsReservedAndWarnsOnceBeforeItRunsOut(t *testing.T) {
	var mu sync.Mutex
	var bodies []string
	r := newProxyRig(t, func(w http.ResponseWriter, req *http.Request) {
		b, _ := io.ReadAll(req.Body)
		mu.Lock()
		bodies = append(bodies, string(b))
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"usage":{"input_tokens":400,"output_tokens":500}}`)
	}, "real-access")
	tok := r.register(1000)
	body := `{"model":"claude-haiku-5-5","max_tokens":50,"system":"be brief"}`
	if st, _ := r.post(tok, "/v1/messages", body, nil); st != 200 {
		t.Fatalf("first request %d", st)
	}
	// 900 spent: past 85%, and 900 + this request's worst case fits 1000.
	if st, _ := r.post(tok, "/v1/messages", body, nil); st != 200 {
		t.Fatalf("second request %d", st)
	}
	mu.Lock()
	if strings.Contains(bodies[0], "budget notice") || !strings.Contains(bodies[1], "used 900 of 1,000 tokens") ||
		!strings.Contains(bodies[1], "be brief\\n\\n[Vapula broker budget notice") {
		t.Errorf("notice placement wrong:\n%s\n%s", bodies[0], bodies[1])
	}
	mu.Unlock()
	if st, b := r.post(tok, "/v1/messages", body, nil); st != 429 || !strings.Contains(b, "budget exhausted") {
		t.Fatalf("over budget: %d %s", st, b)
	}

	// Reservation: a request whose own worst case would overshoot is
	// refused before it is sent.
	r2 := newProxyRig(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = io.WriteString(w, `{"usage":{"input_tokens":1,"output_tokens":1}}`)
	}, "real-access")
	tok2 := r2.register(100)
	if st, _ := r2.post(tok2, "/v1/messages", `{"model":"claude-haiku-5-5","max_tokens":500}`, nil); st != 429 {
		t.Fatalf("worst case over budget sent anyway: %d", st)
	}
}

// A vendor that rejects the login gets one refresh and one retry; the
// worker never sees the 401.
func TestRejectedLoginIsRefreshedAndTheRequestRetried(t *testing.T) {
	r := newProxyRig(t, func(w http.ResponseWriter, req *http.Request) {
		if req.Header.Get("Authorization") != "Bearer access-1" {
			w.WriteHeader(401)
			return
		}
		_, _ = io.WriteString(w, `{"usage":{"input_tokens":1,"output_tokens":1}}`)
	}, "revoked-access")
	v := &fakeVendor{}
	r.creds.SetHTTP(v.do)
	tok := r.register(0)
	if st, b := r.post(tok, "/v1/messages", `{"model":"claude-opus-5-5","max_tokens":5}`, nil); st != 200 {
		t.Fatalf("status %d %s", st, b)
	}
	if v.calls.Load() != 1 {
		t.Fatalf("refresh calls %d, want 1", v.calls.Load())
	}
}

// One grant holds at most MaxConcurrentPerGrant requests open.
func TestConcurrentRequestsPerGrantAreCapped(t *testing.T) {
	release := make(chan struct{})
	entered := make(chan struct{}, 10)
	r := newProxyRig(t, func(w http.ResponseWriter, _ *http.Request) {
		entered <- struct{}{}
		<-release
		_, _ = io.WriteString(w, `{"usage":{"input_tokens":1,"output_tokens":1}}`)
	}, "real-access")
	tok := r.register(0)
	var wg sync.WaitGroup
	for i := 0; i < MaxConcurrentPerGrant; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			r.post(tok, "/v1/messages", `{"model":"claude-opus-5-5","max_tokens":5}`, nil)
		}()
	}
	for i := 0; i < MaxConcurrentPerGrant; i++ {
		<-entered
	}
	st, b := r.post(tok, "/v1/messages", `{"model":"claude-opus-5-5","max_tokens":5}`, nil)
	close(release)
	wg.Wait()
	if st != 403 || !strings.Contains(b, "too many concurrent") {
		t.Fatalf("fifth request: %d %s", st, b)
	}
}

// A worker that hangs up mid-stream is still charged what the vendor goes
// on to report, and revoke waits for that charge.
func TestHungUpWorkerIsStillCharged(t *testing.T) {
	sent := make(chan struct{})
	finish := make(chan struct{})
	r := newProxyRig(t, func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":7}}}\n\n")
		w.(http.Flusher).Flush()
		close(sent)
		<-finish
		// Enough output that writing it to the departed worker fails.
		pad := ": " + strings.Repeat("x", 64<<10) + "\n\n"
		for i := 0; i < 64; i++ {
			_, _ = io.WriteString(w, pad)
			w.(http.Flusher).Flush()
		}
		_, _ = io.WriteString(w, "data: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":90}}\n\ndata: {\"type\":\"message_stop\"}\n\n")
	}, "real-access")
	tok := r.register(0)
	req, _ := http.NewRequest(http.MethodPost, r.proxy.URL+"/v1/messages", strings.NewReader(`{"model":"claude-opus-5-5","max_tokens":100}`))
	req.Header.Set("Authorization", "Bearer "+tok)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	<-sent
	resp.Body.Close() // the worker hangs up
	time.AfterFunc(100*time.Millisecond, func() { close(finish) })
	rec := r.grants.Revoke("fleet-worker-0123456789abcdef")
	if rec == nil || rec.InputTokens != 7 || rec.OutputTokens != 90 || rec.PendingRequests != 0 {
		t.Fatalf("revoke record %+v", rec)
	}
	raw, _ := os.ReadFile(filepath.Join(r.usageDir, "fleet-worker-0123456789abcdef.json"))
	var saved UsageRecord
	if json.Unmarshal(raw, &saved) != nil || saved.OutputTokens != 90 {
		t.Fatalf("saved usage %s", raw)
	}
	if st, _ := r.post(tok, "/v1/messages", `{"model":"claude-opus-5-5","max_tokens":5}`, nil); st != 401 {
		t.Fatalf("revoked token status %d", st)
	}
}

// Grants survive a broker restart, spend included; a grant past its
// deadline does not, and no token is ever written to disk.
func TestGrantsSurviveABrokerRestart(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "grants.json")
	now := time.Unix(1_800_000_000, 0)
	clock := func() time.Time { return now }
	first := NewGrantTable(filepath.Join(dir, "usage"), clock)
	if err := first.Persist(path); err != nil {
		t.Fatal(err)
	}
	tok, _ := first.Register("fleet-worker-00000000000000aa", "claude", nil, 600)
	short, _ := first.Register("fleet-direct-00000000000000bb", "codex", nil, 10)
	g, _ := first.Check(tok)
	first.Charge(g, 11, 22)

	raw, _ := os.ReadFile(path)
	if strings.Contains(string(raw), tok) || strings.Contains(string(raw), short) {
		t.Fatal("a grant token was written to disk")
	}
	if st, _ := os.Stat(path); st.Mode().Perm() != 0o600 {
		t.Errorf("grants.json mode %o", st.Mode().Perm())
	}

	now = now.Add(time.Minute)
	second := NewGrantTable(filepath.Join(dir, "usage"), clock)
	if err := second.Persist(path); err != nil {
		t.Fatal(err)
	}
	g2, err := second.Check(tok)
	if err != nil || g2.InputTokens != 11 || g2.OutputTokens != 22 {
		t.Fatalf("restored grant %+v, %v", g2, err)
	}
	if _, err := second.Check(short); err == nil {
		t.Fatal("a grant past its deadline was restored")
	}
	if rec := second.Revoke("fleet-worker-00000000000000aa"); rec == nil || rec.InputTokens != 11 {
		t.Fatalf("revoke after restart %+v", rec)
	}
	third := NewGrantTable("", clock)
	_ = third.Persist(path)
	if _, err := third.Check(tok); err == nil {
		t.Fatal("a revoked grant came back after another restart")
	}
}

// The wrap-up notice is given once per grant.
func TestSoftWarningIsGivenOnce(t *testing.T) {
	gt := NewGrantTable("", nil)
	budget := int64(100)
	tok, _ := gt.Register("fleet-worker-00000000000000cc", "codex", &budget, 60)
	g, _ := gt.Check(tok)
	if _, _, ok := gt.ConsumeSoftWarning(g); ok {
		t.Fatal("warned before the soft limit")
	}
	gt.Charge(g, 50, 40)
	if spent, b, ok := gt.ConsumeSoftWarning(g); !ok || spent != 90 || b != 100 {
		t.Fatalf("no warning at 90%%: %d %d %v", spent, b, ok)
	}
	if _, _, ok := gt.ConsumeSoftWarning(g); ok {
		t.Fatal("warned twice")
	}
}

// A vendor reply that is quiet for longer than the worker timeout still
// reaches the worker whole and is charged; the timeout bounds only a stalled
// worker, never the vendor.
func TestQuietVendorReplyOutlastsTheClientTimeout(t *testing.T) {
	old := clientTimeout
	clientTimeout = 150 * time.Millisecond
	t.Cleanup(func() { clientTimeout = old })
	r := newProxyRig(t, func(w http.ResponseWriter, _ *http.Request) {
		time.Sleep(400 * time.Millisecond) // thinking before the headers
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":3}}}\n\n")
		w.(http.Flusher).Flush()
		time.Sleep(400 * time.Millisecond) // quiet mid-stream
		_, _ = io.WriteString(w, "data: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":4}}\n\ndata: {\"type\":\"message_stop\"}\n\n")
	}, "real-access")
	tok := r.register(0)
	st, body := r.post(tok, "/v1/messages", `{"model":"claude-opus-5-5","max_tokens":10,"stream":true}`, nil)
	if st != 200 || !strings.Contains(body, "message_stop") {
		t.Fatalf("quiet reply cut: %d %q", st, body)
	}
	if u := r.usage(); u.InputTokens != 3 || u.OutputTokens != 4 {
		t.Fatalf("usage %+v", u)
	}
}

// A vendor redirect is passed back, never followed: the real login goes
// only to the configured upstream.
func TestUpstreamRedirectIsNotFollowed(t *testing.T) {
	var leaked string
	elsewhere := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, req *http.Request) {
		leaked = req.Header.Get("Authorization")
	}))
	defer elsewhere.Close()
	r := newProxyRig(t, func(w http.ResponseWriter, req *http.Request) {
		http.Redirect(w, req, elsewhere.URL+"/v1/messages", http.StatusTemporaryRedirect)
	}, "real-access")
	tok := r.register(0)
	if st, _ := r.post(tok, "/v1/messages", `{"model":"claude-opus-5-5","max_tokens":10}`, nil); st != http.StatusTemporaryRedirect {
		t.Fatalf("status %d", st)
	}
	if leaked != "" {
		t.Fatalf("the login followed a redirect to another host")
	}
}

// A keep-alive connection idle past the worker timeout still carries the
// next request and its answer, and the vendor sees no gzip the worker did
// not ask for.
func TestKeepAliveConnectionOutlivesTheClientTimeout(t *testing.T) {
	old := clientTimeout
	clientTimeout = 150 * time.Millisecond
	t.Cleanup(func() { clientTimeout = old })
	var mu sync.Mutex
	var encodings []string
	r := newProxyRig(t, func(w http.ResponseWriter, req *http.Request) {
		mu.Lock()
		encodings = append(encodings, req.Header.Get("Accept-Encoding"))
		mu.Unlock()
		_, _ = io.WriteString(w, `{"usage":{"input_tokens":1,"output_tokens":1}}`)
	}, "real-access")
	tok := r.register(0)
	client := &http.Client{Transport: &http.Transport{MaxIdleConnsPerHost: 1, DisableCompression: true}}
	post := func(body string) int {
		req, _ := http.NewRequest(http.MethodPost, r.proxy.URL+"/v1/messages", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+tok)
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("POST: %v", err)
		}
		_, _ = io.ReadAll(resp.Body)
		resp.Body.Close()
		return resp.StatusCode
	}
	if st := post(`{"model":"claude-opus-5-5","max_tokens":5}`); st != 200 {
		t.Fatalf("first %d", st)
	}
	time.Sleep(400 * time.Millisecond)
	if st := post(`{"model":"gpt-5","max_tokens":5}`); st != 403 {
		t.Fatalf("refusal on the reused connection: %d", st)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(encodings) != 1 || encodings[0] != "" {
		t.Fatalf("vendor saw Accept-Encoding %q", encodings)
	}
}

// A Codex request from OpenCode carries its session only as
// prompt_cache_key and x-session-id; the broker sends it on as the session
// headers the Codex CLI uses, so the backend keeps the conversation where its
// prompt cache is. A worker's own session-id, or a value that is not a plain
// token, is left alone (vap-lgmp).
func TestCodexRequestsCarryTheirSessionUpstream(t *testing.T) {
	worker := func(kv ...string) http.Header {
		h := http.Header{}
		for i := 0; i+1 < len(kv); i += 2 {
			h.Set(kv[i], kv[i+1])
		}
		return h
	}
	for _, c := range []struct {
		name          string
		upstream      http.Header
		worker        http.Header
		body, session string
	}{
		{"from the cache key", http.Header{}, worker(), `{"prompt_cache_key":"ses_abc123"}`, "ses_abc123"},
		{"from x-session-id", http.Header{}, worker("x-session-id", "ses_header"), `{"prompt_cache_key":"ses_body"}`, "ses_header"},
		{"the worker's own", worker("session-id", "mine"), worker(), `{"prompt_cache_key":"ses_body"}`, "mine"},
		{"not a token", http.Header{}, worker(), `{"prompt_cache_key":"a b\r\nX-Evil: 1"}`, ""},
		{"none", http.Header{}, worker(), `{}`, ""},
	} {
		codexSession(c.upstream, c.worker, []byte(c.body))
		if got := c.upstream.Get("session-id"); got != c.session {
			t.Errorf("%s: session-id %q, want %q", c.name, got, c.session)
		}
		if c.session != "" && c.name != "the worker's own" &&
			(c.upstream.Get("thread-id") != c.session || c.upstream.Get("x-client-request-id") != c.session) {
			t.Errorf("%s: thread headers %v", c.name, c.upstream)
		}
	}
}

// The meter reads how much of a reply's input came from the vendor's prompt
// cache, so the broker log shows whether caching works (vap-lgmp).
func TestTheMeterReadsTheCachedInput(t *testing.T) {
	codex := NewMeter("codex", true, 0, 10)
	codex.Feed([]byte("event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"usage\":" +
		"{\"input_tokens\":1000,\"output_tokens\":5,\"input_tokens_details\":{\"cached_tokens\":900}}}}\n\n"))
	if in, _ := codex.Finish(); in != 1000 || codex.Cached() != 900 {
		t.Fatalf("codex: input %d, cached %d", in, codex.Cached())
	}
	claude := NewMeter("claude", true, 10, 10)
	claude.Feed([]byte(sseReply))
	if in, _ := claude.Finish(); in != 35 || claude.Cached() != 5 {
		t.Fatalf("claude: input %d, cached %d", in, claude.Cached())
	}
}
