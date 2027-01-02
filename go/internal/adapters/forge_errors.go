package adapters

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"strings"
)

// StatusError is a forge API reply with an error status.
type StatusError struct {
	Forge, Method, Path string
	Code                int
	Body                string
	// Refused marks a 5xx that is the forge's answer to the request, not an
	// outage: asking again gets the same answer.
	Refused bool
	// Busy marks a 4xx that means "not yet": the same request may pass later.
	Busy bool
}

func (e *StatusError) Error() string {
	return fmt.Sprintf("%s %s %s: status %d: %s", e.Forge, e.Method, e.Path, e.Code, e.Body)
}

func newStatusError(forge, method, path string, code int, body []byte) *StatusError {
	msg := strings.Join(strings.Fields(string(body)), " ") // a proxy's HTML page on one line
	if len(msg) > 300 {
		msg = msg[:300] + "..."
	}
	return &StatusError{Forge: forge, Method: method, Path: path, Code: code, Body: msg}
}

// IsTransient reports whether err is the forge or the network failing for a
// while (a 5xx or 429 reply, a timeout, a refused or reset connection), as
// opposed to a request the forge rejected.
func IsTransient(err error) bool {
	if err == nil || errors.Is(err, context.Canceled) {
		return false
	}
	var se *StatusError
	if errors.As(err, &se) {
		if se.Busy {
			return true
		}
		if se.Refused {
			return false
		}
		return se.Code >= 500 || se.Code == http.StatusTooManyRequests
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return true
	}
	var ne net.Error
	return errors.As(err, &ne)
}
