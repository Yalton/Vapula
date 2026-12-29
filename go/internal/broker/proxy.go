package broker

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// The worker-facing proxy, the only path from a worker to a subscription,
// ported from the retired Python controller's controller/broker/proxy.py
// (vap-4tf6.3). The worker's bearer token is looked up, never forwarded.
// Every allowed request gets the provider's real login here, on the host,
// and is streamed back while its vendor-reported usage is charged to the
// worker's grant. Paths, models and headers are allow-lists.

var proxyRoutes = map[string]map[string]bool{
	"claude": {"POST /v1/messages": true, "POST /v1/messages/count_tokens": true},
	"codex":  {"POST /v1/responses": true},
}

// countTokensPath is free at the vendor: it is never metered or charged.
const countTokensPath = "/v1/messages/count_tokens"

var modelPrefixes = map[string][]string{
	"claude": {"claude-fable-", "claude-opus-", "claude-sonnet-", "claude-haiku-"},
	"codex":  {"gpt-"},
}

const (
	maxRequestBody = 4 << 20
	oauthBeta      = "oauth-2025-04-20"
	// upstreamTimeout bounds one upstream request, a long stream included.
	upstreamTimeout = 30 * time.Minute
	// After a worker hangs up, the vendor keeps generating (and billing), so
	// the proxy keeps reading to charge the reported usage, up to drainLimit
	// bytes and drainTimeout from the hang-up. A drain cut short is charged
	// the meter's worst case.
	drainLimit   = 64 << 20
	drainTimeout = 5 * time.Minute
)

// clientTimeout gives up on a worker that stalls this long while its request
// is read or a piece of its response written. It never bounds the wait for
// the vendor: a reply may be quiet for minutes. A variable for tests.
var clientTimeout = 60 * time.Second

// Request headers are an allow-list: only what a legitimate API client
// needs crosses the broker. Authorization, x-api-key, cookies, forwarding
// and hop-by-hop headers and anything a worker invents are dropped.
var (
	allowedRequestHeaders = map[string]bool{
		"content-type": true, "accept": true, "user-agent": true, "anthropic-version": true, "anthropic-beta": true,
		"anthropic-dangerous-direct-browser-access": true, "openai-beta": true, "originator": true,
		"session-id": true, "thread-id": true, "x-client-request-id": true,
	}
	allowedRequestPrefixes = []string{"x-stainless-", "x-claude-code-", "x-codex-"}
	// Response headers too: only what the vendor CLIs read reaches a worker.
	allowedResponseHeaders = map[string]bool{
		"content-type": true, "cache-control": true, "retry-after": true, "retry-after-ms": true, "x-should-retry": true,
		"request-id": true, "x-request-id": true, "openai-model": true, "openai-processing-ms": true, "openai-version": true,
		"x-models-etag": true, "x-reasoning-included": true,
	}
	allowedResponsePrefixes = []string{"anthropic-ratelimit-", "x-ratelimit-", "x-codex-"}
)

func allowed(name string, exact map[string]bool, prefixes []string) bool {
	name = strings.ToLower(name)
	if exact[name] {
		return true
	}
	for _, p := range prefixes {
		if strings.HasPrefix(name, p) {
			return true
		}
	}
	return false
}

type proxy struct {
	grants   *GrantTable
	creds    *CredentialStore
	upstream *url.URL
	client   *http.Client
	log      func(map[string]any)
}

// NewProxyHandler returns the worker-facing proxy to upstreamURL (Headroom).
func NewProxyHandler(grants *GrantTable, creds *CredentialStore, upstreamURL string) (http.Handler, error) {
	target, err := url.Parse(upstreamURL)
	if err != nil || (target.Scheme != "http" && target.Scheme != "https") || target.Host == "" {
		return nil, fmt.Errorf("broker upstream must be an http:// or https:// URL with a host, got %q", upstreamURL)
	}
	tr := http.DefaultTransport.(*http.Transport).Clone()
	tr.Proxy = nil
	// As the Python broker: the vendor's encoding passes through untouched,
	// never a gzip the transport asked for on its own.
	tr.DisableCompression = true
	// A redirect is never followed: the request carries the real login, which
	// must reach only the configured upstream.
	client := &http.Client{Transport: tr, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	p := &proxy{grants: grants, creds: creds, upstream: target, client: client,
		log: func(line map[string]any) {
			raw, _ := json.Marshal(line)
			fmt.Fprintln(os.Stdout, string(raw))
		}}
	return p, nil
}

func bearer(r *http.Request) string {
	if v := r.Header.Get("Authorization"); len(v) > 7 && strings.EqualFold(v[:7], "Bearer ") {
		return strings.TrimSpace(v[7:])
	}
	return strings.TrimSpace(r.Header.Get("x-api-key"))
}

// refuse answers a refused request; deny counts it against the grant.
func (p *proxy) refuse(w http.ResponseWriter, r *http.Request, status int, reason string, g *Grant, deny bool) {
	if g != nil && deny {
		p.grants.Deny(g)
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Connection", "close")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]any{"type": "fleet_broker", "message": reason}})
	var worker any
	if g != nil {
		worker = g.Worker
	}
	p.log(map[string]any{"worker": worker, "path": r.URL.Path, "status": status, "reason": reason})
}

func (p *proxy) refuseErr(w http.ResponseWriter, r *http.Request, err error, g *Grant) {
	var re *RefusedError
	if errors.As(err, &re) {
		p.refuse(w, r, re.Status, re.Reason, g, true)
		return
	}
	p.refuse(w, r, http.StatusForbidden, err.Error(), g, true)
}

// admitted is a request that passed every check, with its reservation.
type admitted struct {
	grant       *Grant
	body        []byte
	path        string
	free        bool
	outputLimit int64
	reservation int64
	cached      int64 // input read from the vendor's prompt cache, logged
}

func (p *proxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/healthz" {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true}`))
		return
	}
	g, err := p.grants.Check(bearer(r))
	if err != nil {
		p.refuseErr(w, r, err, nil)
		return
	}
	if !p.precheck(w, r, g) {
		return
	}
	// The slot comes before the body is read: reading up to maxRequestBody
	// from a slow worker counts against its limit.
	if err := p.grants.Acquire(g); err != nil {
		p.refuseErr(w, r, err, g)
		return
	}
	req := &admitted{grant: g}
	started := time.Now()
	var status int
	var charged [2]int64
	defer func() {
		p.grants.Finish(g, req.reservation)
		if req.body != nil {
			p.log(map[string]any{"worker": g.Worker, "provider": g.Provider, "path": r.URL.Path, "status": status,
				"input_tokens": charged[0], "cached_input_tokens": req.cached, "output_tokens": charged[1], "seconds": time.Since(started).Round(time.Millisecond).Seconds()})
		}
	}()
	if !p.admit(w, r, req) {
		req.body = nil
		return
	}
	status, charged = p.forward(w, r, req)
}

// precheck refuses what no grant may send: an upgrade, a request target
// that is not origin-form, a route the provider does not allow, a chunked
// or oversized body.
func (p *proxy) precheck(w http.ResponseWriter, r *http.Request, g *Grant) bool {
	if r.Header.Get("Upgrade") != "" {
		p.refuse(w, r, 403, "protocol upgrade not allowed", g, true)
		return false
	}
	if !strings.HasPrefix(r.RequestURI, "/") || strings.HasPrefix(r.RequestURI, "//") {
		p.refuse(w, r, 403, "invalid request target", g, true)
		return false
	}
	if !proxyRoutes[g.Provider][r.Method+" "+r.URL.Path] {
		p.refuse(w, r, 403, "path not allowed", g, true)
		return false
	}
	if len(r.TransferEncoding) > 0 {
		p.refuse(w, r, 403, "chunked request body not allowed", g, true)
		return false
	}
	if r.ContentLength < 0 || r.ContentLength > maxRequestBody {
		p.refuse(w, r, 403, "request body too large", g, true)
		return false
	}
	return true
}

// admit reads and checks the body and reserves the request's worst case.
func (p *proxy) admit(w http.ResponseWriter, r *http.Request, req *admitted) bool {
	g := req.grant
	_ = http.NewResponseController(w).SetReadDeadline(time.Now().Add(clientTimeout))
	body, err := io.ReadAll(io.LimitReader(r.Body, r.ContentLength))
	if err != nil || int64(len(body)) != r.ContentLength {
		return false // the worker stalled or hung up mid-body: no one to answer
	}
	// The body is in; the vendor may now take as long as it needs.
	_ = http.NewResponseController(w).SetReadDeadline(time.Time{})
	var parsed map[string]any
	if len(body) == 0 {
		parsed = map[string]any{}
	} else if json.Unmarshal(body, &parsed) != nil || parsed == nil {
		p.refuse(w, r, 403, "request body is not JSON", g, true)
		return false
	}
	model, _ := parsed["model"].(string)
	okModel := false
	for _, pre := range modelPrefixes[g.Provider] {
		okModel = okModel || strings.HasPrefix(model, pre)
	}
	if !okModel {
		p.refuse(w, r, 403, "model not allowed", g, true)
		return false
	}
	req.free = r.URL.Path == countTokensPath
	req.outputLimit = maxTokensFrom(g.Provider, parsed)
	if g.Provider == "claude" && !req.free && req.outputLimit == 0 {
		p.refuse(w, r, 403, "max_tokens required", g, true)
		return false
	}
	// Reserve the worst case the meter would charge a truncated stream, so
	// concurrent requests cannot together overshoot the budget.
	var need int64
	if !req.free {
		need = int64((len(body) + 3) / 4)
		if req.outputLimit > 0 {
			need += req.outputLimit
		} else {
			need += codexOutputEstimate
		}
	}
	if err := p.grants.Reserve(g, need); err != nil {
		p.refuseErr(w, r, err, g)
		return false
	}
	req.reservation = need
	if !req.free {
		if spent, budget, ok := p.grants.ConsumeSoftWarning(g); ok {
			body = injectBudgetWarning(g.Provider, parsed, spent, budget)
			p.log(map[string]any{"worker": g.Worker, "event": "soft_budget_warning", "spent": spent, "budget": budget})
		}
	}
	req.body = body
	req.path = r.URL.Path
	if r.URL.RawQuery != "" {
		req.path += "?" + r.URL.RawQuery
	}
	return true
}

// codexSession gives a Codex request the session headers the Codex CLI
// sends (session-id, thread-id, x-client-request-id) when the worker's
// client sent none. The ChatGPT backend keeps a conversation on the machine
// that holds its prompt cache by these; OpenCode sends its session id only
// as prompt_cache_key and in x-session-id, which the allow-list drops, so
// without this nearly every turn paid for its whole prompt again
// (vap-lgmp). A header the worker did send is left as it is.
var sessionToken = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,128}$`)

func codexSession(h, worker http.Header, body []byte) {
	if h.Get("session-id") != "" {
		return
	}
	id := worker.Get("x-session-id")
	if id == "" {
		var b struct {
			PromptCacheKey string `json:"prompt_cache_key"`
		}
		_ = json.Unmarshal(body, &b)
		id = b.PromptCacheKey
	}
	// The value goes upstream as a header: only a plain token.
	if !sessionToken.MatchString(id) {
		return
	}
	h.Set("session-id", id)
	if h.Get("thread-id") == "" {
		h.Set("thread-id", id)
	}
	if h.Get("x-client-request-id") == "" {
		h.Set("x-client-request-id", id)
	}
}

// upstreamHeaders are the worker's allowed headers plus the provider's
// login, which always wins over a worker header of the same name, and the
// token sent, so a 401 refreshes only if no one else already has.
func (p *proxy) upstreamHeaders(r *http.Request, provider string, body []byte) (http.Header, string, error) {
	injected, err := p.creds.Headers(provider)
	if err != nil {
		return nil, "", err
	}
	h := http.Header{}
	for name, vals := range r.Header {
		if allowed(name, allowedRequestHeaders, allowedRequestPrefixes) {
			h[name] = append([]string(nil), vals...)
		}
	}
	for name, val := range injected {
		h.Set(name, val)
	}
	if provider == "codex" {
		codexSession(h, r.Header, body)
	}
	if provider == "claude" {
		if beta := h.Get("anthropic-beta"); beta == "" {
			h.Set("anthropic-beta", oauthBeta)
		} else if !strings.Contains(beta, oauthBeta) {
			h.Set("anthropic-beta", beta+","+oauthBeta)
		}
	}
	return h, strings.TrimPrefix(injected["Authorization"], "Bearer "), nil
}

func (p *proxy) send(ctx context.Context, r *http.Request, req *admitted) (*http.Response, string, error) {
	headers, sent, err := p.upstreamHeaders(r, req.grant.Provider, req.body)
	if err != nil {
		return nil, "", err
	}
	u := *p.upstream
	u.Path, u.RawQuery = "", ""
	up, err := http.NewRequestWithContext(ctx, r.Method, u.String()+req.path, bytes.NewReader(req.body))
	if err != nil {
		return nil, "", err
	}
	up.Header = headers
	up.ContentLength = int64(len(req.body))
	resp, err := p.client.Do(up)
	return resp, sent, err
}

// forward sends the request upstream, refreshing a rejected login once,
// and streams the reply back while metering it. It returns the upstream
// status and the tokens charged.
func (p *proxy) forward(w http.ResponseWriter, r *http.Request, req *admitted) (int, [2]int64) {
	g := req.grant
	// The upstream request outlives a worker that hangs up: the vendor
	// keeps billing, so the reply is drained and charged.
	ctx, cancel := context.WithTimeout(context.WithoutCancel(r.Context()), upstreamTimeout)
	defer cancel()
	resp, sent, err := p.send(ctx, r, req)
	if err == nil && resp.StatusCode == http.StatusUnauthorized {
		_, _ = io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
		if err = p.creds.Refresh(g.Provider, sent); err == nil {
			resp, _, err = p.send(ctx, r, req)
		}
	}
	if err != nil {
		if errors.Is(err, ErrNeedsLogin) {
			p.refuse(w, r, http.StatusServiceUnavailable, g.Provider+" needs login", g, true)
		} else {
			// Not the worker's fault, so it does not count against them.
			p.refuse(w, r, http.StatusBadGateway, "upstream unavailable", g, false)
		}
		return 0, [2]int64{}
	}
	defer resp.Body.Close()
	return resp.StatusCode, p.stream(w, resp, req, cancel)
}

// stream copies the reply to the worker, metering a 2xx one. A worker that
// hangs up does not stop the read: the reply is drained within drainLimit
// and drainTimeout, then charged. The charge lands before the handler
// returns, so before the worker sees the response end.
func (p *proxy) stream(w http.ResponseWriter, resp *http.Response, req *admitted, cancel context.CancelFunc) [2]int64 {
	ok := resp.StatusCode >= 200 && resp.StatusCode < 300
	var meter *Meter
	if ok && !req.free {
		meter = NewMeter(req.grant.Provider, strings.Contains(resp.Header.Get("Content-Type"), "text/event-stream"), req.outputLimit, len(req.body))
	}
	for name, vals := range resp.Header {
		if allowed(name, allowedResponseHeaders, allowedResponsePrefixes) {
			w.Header()[name] = vals
		}
	}
	rc := http.NewResponseController(w)
	_ = rc.SetWriteDeadline(time.Now().Add(clientTimeout))
	// The deadline is for this reply only, not the connection's next request.
	defer func() { _ = rc.SetWriteDeadline(time.Time{}) }()
	w.WriteHeader(resp.StatusCode)
	gone := rc.Flush() != nil
	var drained int
	var drainTimer *time.Timer
	buf := make([]byte, 64<<10)
	for !(gone && !ok) {
		n, rerr := resp.Body.Read(buf)
		if n > 0 {
			if meter != nil {
				meter.Feed(buf[:n])
			}
			if !gone {
				_ = rc.SetWriteDeadline(time.Now().Add(clientTimeout))
				if _, werr := w.Write(buf[:n]); werr != nil || rc.Flush() != nil {
					gone = true
				}
			} else if drained += n; drained >= drainLimit {
				break
			}
			if gone && drainTimer == nil {
				drainTimer = time.AfterFunc(drainTimeout, cancel)
				defer drainTimer.Stop()
			}
		}
		if rerr != nil {
			break
		}
	}
	if meter == nil {
		return [2]int64{}
	}
	in, out := meter.Finish()
	req.cached = meter.Cached()
	p.grants.Charge(req.grant, in, out)
	return [2]int64{in, out}
}

// injectBudgetWarning adds a one-time wrap-up notice to the request
// (vap-w0w9).
func injectBudgetWarning(provider string, parsed map[string]any, spent, budget int64) []byte {
	pct := int64(100)
	if budget > 0 {
		pct = min(99, spent*100/budget)
	}
	notice := fmt.Sprintf("[Vapula broker budget notice: you have used %s of %s tokens (~%d%%). "+
		"Stop starting new work, commit/save your progress, write a concise partial summary and "+
		"evidence of what is done and what remains, and finish now before the hard 429 budget "+
		"limit stops this run.]", commas(spent), commas(budget), pct)
	updated := make(map[string]any, len(parsed)+1)
	for k, v := range parsed {
		updated[k] = v
	}
	key := "instructions"
	if provider == "claude" {
		key = "system"
	}
	switch cur := updated[key].(type) {
	case []any:
		if provider == "claude" {
			updated[key] = append(append([]any(nil), cur...), map[string]any{"type": "text", "text": notice})
		} else {
			updated[key] = notice
		}
	case string:
		if cur != "" {
			updated[key] = cur + "\n\n" + notice
		} else {
			updated[key] = notice
		}
	default:
		updated[key] = notice
	}
	raw, _ := json.Marshal(updated)
	return raw
}

func commas(n int64) string {
	s := strconv.FormatInt(n, 10)
	for i := len(s) - 3; i > 0; i -= 3 {
		s = s[:i] + "," + s[i:]
	}
	return s
}
