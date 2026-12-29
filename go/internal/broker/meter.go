package broker

import (
	"bytes"
	"encoding/json"
)

// Meter counts vendor-reported tokens from a proxied response, ported from
// the retired Python controller's controller/broker/meter.py (vap-4tf6.3).
// Anthropic streams usage in message_start and message_delta events;
// OpenAI's Responses API reports it once, in its terminal event. A stream
// that ends before its usage arrives is charged at least one input token
// per four request-body bytes plus the request's output limit, so cutting
// a stream short can never dodge the budget.

// codexOutputEstimate is the output charged for a codex request whose
// stream ended early and that named no output limit.
const codexOutputEstimate = 32_000

var codexTerminal = map[string]bool{"response.completed": true, "response.incomplete": true, "response.failed": true}

// Meter accumulates one response's usage.
type Meter struct {
	provider        string
	streaming       bool
	requestMax      int64
	inputFloor      int64
	input, output   int64
	cached          int64 // input the vendor read from its prompt cache
	complete        bool
	buf             []byte
	captureExceeded bool
}

// maxMeterBuffer bounds what a non-streaming response keeps for its final
// usage parse; a reply larger than this is charged the worst case.
const maxMeterBuffer = 8 << 20

// NewMeter starts a meter for one request.
func NewMeter(provider string, streaming bool, requestMaxTokens int64, requestBodyBytes int) *Meter {
	return &Meter{provider: provider, streaming: streaming, requestMax: requestMaxTokens,
		inputFloor: int64((max(requestBodyBytes, 0) + 3) / 4)}
}

// maxTokensFrom is the request's output limit, or 0 when it names none.
func maxTokensFrom(provider string, body map[string]any) int64 {
	key := "max_output_tokens"
	if provider == "claude" {
		key = "max_tokens"
	}
	return nonNegInt(body[key])
}

// nonNegInt is a JSON integer >= 0, else 0.
func nonNegInt(v any) int64 {
	f, ok := v.(float64)
	if !ok || f < 0 || f != float64(int64(f)) {
		return 0
	}
	return int64(f)
}

// Feed takes the next chunk of the response body.
func (m *Meter) Feed(chunk []byte) {
	if !m.streaming {
		if len(m.buf)+len(chunk) > maxMeterBuffer {
			m.captureExceeded = true
			return
		}
		m.buf = append(m.buf, chunk...)
		return
	}
	m.buf = append(m.buf, chunk...)
	for {
		i := bytes.IndexByte(m.buf, '\n')
		if i < 0 {
			break
		}
		line := m.buf[:i]
		m.buf = m.buf[i+1:]
		if bytes.HasPrefix(line, []byte("data:")) {
			m.event(bytes.TrimSpace(line[5:]))
		}
	}
	if len(m.buf) > maxMeterBuffer {
		m.buf = m.buf[:0] // one line this long carries no usage worth keeping
	}
}

func (m *Meter) event(raw []byte) {
	var ev map[string]any
	if json.Unmarshal(raw, &ev) != nil || ev == nil {
		return
	}
	kind, _ := ev["type"].(string)
	if m.provider == "claude" {
		switch kind {
		case "message_start":
			msg, _ := ev["message"].(map[string]any)
			u, _ := msg["usage"].(map[string]any)
			m.claudeUsage(u)
		case "message_delta":
			u, _ := ev["usage"].(map[string]any)
			m.claudeUsage(u)
		case "message_stop":
			m.complete = true
		}
		return
	}
	if codexTerminal[kind] {
		resp, _ := ev["response"].(map[string]any)
		u, _ := resp["usage"].(map[string]any)
		// An incomplete or failed response still spent what it reports.
		if kind == "response.completed" || len(u) > 0 {
			m.openAIUsage(u)
		}
	}
}

func (m *Meter) claudeUsage(u map[string]any) {
	if _, ok := u["input_tokens"]; ok {
		m.input = nonNegInt(u["input_tokens"]) + nonNegInt(u["cache_creation_input_tokens"]) + nonNegInt(u["cache_read_input_tokens"])
		m.cached = nonNegInt(u["cache_read_input_tokens"])
	}
	if _, ok := u["output_tokens"]; ok {
		m.output = nonNegInt(u["output_tokens"])
	}
}

func (m *Meter) openAIUsage(u map[string]any) {
	m.input = nonNegInt(u["input_tokens"])
	m.output = nonNegInt(u["output_tokens"])
	if d, ok := u["input_tokens_details"].(map[string]any); ok {
		m.cached = nonNegInt(d["cached_tokens"])
	}
	m.complete = true
}

// Cached is the part of the input the vendor reported reading from its prompt
// cache, 0 when it reported none. It is logged, never charged differently:
// it shows whether caching works (vap-lgmp).
func (m *Meter) Cached() int64 { return m.cached }

// Finish returns the tokens to charge: what the vendor reported, or the
// worst case when the response ended before reporting it.
func (m *Meter) Finish() (input, output int64) {
	if !m.streaming && !m.captureExceeded {
		var doc map[string]any
		if json.Unmarshal(m.buf, &doc) == nil {
			if u, ok := doc["usage"].(map[string]any); ok && len(u) > 0 {
				if m.provider == "claude" {
					m.claudeUsage(u)
				} else {
					m.openAIUsage(u)
				}
				m.complete = true
			}
		}
	}
	if m.complete {
		return m.input, m.output
	}
	estimate := m.requestMax
	if estimate == 0 && m.provider == "codex" {
		estimate = codexOutputEstimate
	}
	return max(m.input, m.inputFloor), max(m.output, estimate)
}
