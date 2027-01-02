package adapters

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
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
	// Busy marks a 4xx that may mean "not yet": the same request may pass
	// later, unless the pull request conflicts, which the reply does not say.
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

// readNoReply is ReadAnswer for a request that got no reply: a timeout, or a
// connection that could not be made or broke, is the forge being away. A
// certificate or an address the client cannot use is not: waiting does not
// repair it.
func readNoReply(err error) CIState {
	if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
		return CIAway
	}
	var op *net.OpError
	if errors.As(err, &op) && (op.Op == "dial" || op.Op == "read" || op.Op == "write") {
		return CIAway
	}
	var ne net.Error
	switch {
	case !errors.As(err, &ne):
		return CIFailure
	case ne.Timeout():
		return CIAway
	}
	return CIPending
}
