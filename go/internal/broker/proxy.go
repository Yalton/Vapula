package broker

import (
	"bufio"
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httputil"
	"net/url"
	"strings"
)

// NewProxyHandler returns an HTTP handler that authenticates worker grants,
// injects upstream provider credentials, streams responses without SSE
// buffering, and meters input/output tokens.
func NewProxyHandler(grants *GrantTable, creds *CredentialStore, upstreamURL string) (http.Handler, error) {
	target, err := url.Parse(upstreamURL)
	if err != nil {
		return nil, err
	}
	rp := httputil.NewSingleHostReverseProxy(target)
	rp.FlushInterval = -1

	origDirector := rp.Director
	rp.Director = func(req *http.Request) {
		origDirector(req)
		req.Host = target.Host
	}

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"ok":true}`))
			return
		}
		token := extractGrantToken(r)
		grant, err := grants.Admit(token, 0)
		if err != nil {
			status := http.StatusUnauthorized
			msg := err.Error()
			if re, ok := err.(*RefusedError); ok {
				status, msg = re.Status, re.Reason
			}
			writeJSONError(w, status, msg)
			return
		}

		headers, err := creds.Headers(grant.Provider)
		if err != nil {
			grants.Finish(grant, 0, 0, 0)
			writeJSONError(w, http.StatusServiceUnavailable, err.Error())
			return
		}

		reqClone := r.Clone(r.Context())
		reqClone.Header.Del("Authorization")
		reqClone.Header.Del("x-api-key")
		for name, val := range headers {
			reqClone.Header.Set(name, val)
		}

		meter := &meteringWriter{ResponseWriter: w}
		rp.ServeHTTP(meter, reqClone)

		inTok, outTok := parseUsageTokens(meter.buf.Bytes(), meter.Header().Get("Content-Type"))
		grants.Finish(grant, 0, inTok, outTok)
	}), nil
}

func extractGrantToken(r *http.Request) string {
	if auth := strings.TrimSpace(r.Header.Get("Authorization")); auth != "" {
		if len(auth) > 7 && strings.EqualFold(auth[:7], "Bearer ") {
			return strings.TrimSpace(auth[7:])
		}
		return auth
	}
	return strings.TrimSpace(r.Header.Get("x-api-key"))
}

func writeJSONError(w http.ResponseWriter, status int, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": msg})
}

const maxMeterCapture = 256 * 1024

type meteringWriter struct {
	http.ResponseWriter
	buf bytes.Buffer
}

func (m *meteringWriter) Write(p []byte) (int, error) {
	if m.buf.Len() < maxMeterCapture {
		rem := maxMeterCapture - m.buf.Len()
		if len(p) < rem {
			rem = len(p)
		}
		m.buf.Write(p[:rem])
	}
	return m.ResponseWriter.Write(p)
}

func (m *meteringWriter) Flush() {
	if fl, ok := m.ResponseWriter.(http.Flusher); ok {
		fl.Flush()
	}
}

func parseUsageTokens(body []byte, contentType string) (int64, int64) {
	if len(body) == 0 {
		return 0, 0
	}
	if strings.Contains(strings.ToLower(contentType), "text/event-stream") {
		return parseSSEUsage(body)
	}
	return extractUsageFromJSON(body)
}

func parseSSEUsage(body []byte) (int64, int64) {
	var inTotal, outTotal int64
	sc := bufio.NewScanner(bytes.NewReader(body))
	sc.Buffer(make([]byte, 0, 64*1024), 512*1024)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		payload := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if payload == "" || payload == "[DONE]" {
			continue
		}
		inT, outT := extractUsageFromJSON([]byte(payload))
		if inT > inTotal {
			inTotal = inT
		}
		if outT > outTotal {
			outTotal = outT
		}
	}
	return inTotal, outTotal
}

func extractUsageFromJSON(raw []byte) (int64, int64) {
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		return 0, 0
	}
	if u, ok := doc["usage"].(map[string]any); ok {
		return usageFields(u)
	}
	if msg, ok := doc["message"].(map[string]any); ok {
		if u, ok := msg["usage"].(map[string]any); ok {
			return usageFields(u)
		}
	}
	return 0, 0
}

func usageFields(u map[string]any) (int64, int64) {
	inTok := int64Field(u, "input_tokens")
	if inTok == 0 {
		inTok = int64Field(u, "prompt_tokens")
	}
	outTok := int64Field(u, "output_tokens")
	if outTok == 0 {
		outTok = int64Field(u, "completion_tokens")
	}
	return inTok, outTok
}

func int64Field(m map[string]any, key string) int64 {
	v, ok := m[key]
	if !ok {
		return 0
	}
	switch n := v.(type) {
	case float64:
		return int64(n)
	case json.Number:
		i, _ := n.Int64()
		return i
	default:
		return 0
	}
}

var _ io.Writer = (*meteringWriter)(nil)
