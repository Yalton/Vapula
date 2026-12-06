// Package adapters owns all outbound HTTP, forge, database, and container
// transport clients used across Vapula Go services.
package adapters

import (
	"context"
	"net"
	"net/http"
	"time"
)

// RequestIDHeader carries the per-request correlation ID across HTTP hops.
const RequestIDHeader = "X-Request-Id"

type requestIDKey struct{}

// WithRequestID attaches a correlation ID to ctx for outbound propagation.
func WithRequestID(ctx context.Context, id string) context.Context {
	if id == "" {
		return ctx
	}
	return context.WithValue(ctx, requestIDKey{}, id)
}

// RequestIDFromContext returns the correlation ID stored on ctx, or "".
func RequestIDFromContext(ctx context.Context) string {
	if ctx == nil {
		return ""
	}
	id, _ := ctx.Value(requestIDKey{}).(string)
	return id
}

// NewHTTPClient builds an outbound http.Client with bounded dial/TLS timeouts
// and automatic X-Request-Id header propagation from request context.
func NewHTTPClient(timeout time.Duration) *http.Client {
	if timeout <= 0 {
		timeout = 30 * time.Second
	}
	base := &http.Transport{
		Proxy: http.ProxyFromEnvironment,
		DialContext: (&net.Dialer{
			Timeout:   10 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          64,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   10 * time.Second,
		ExpectContinueTimeout: 1 * time.Second,
	}
	return &http.Client{
		Timeout:   timeout,
		Transport: requestIDTransport{base: base},
	}
}

type requestIDTransport struct {
	base http.RoundTripper
}

func (t requestIDTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if id := RequestIDFromContext(req.Context()); id != "" && req.Header.Get(RequestIDHeader) == "" {
		cloned := req.Clone(req.Context())
		cloned.Header.Set(RequestIDHeader, id)
		return t.base.RoundTrip(cloned)
	}
	return t.base.RoundTrip(req)
}
