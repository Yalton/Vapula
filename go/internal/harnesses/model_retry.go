package harnesses

import (
	"errors"
	"fmt"
	"strings"
	"time"
)

// DefaultModelRetryWindow is how long a worker keeps retrying turns that the
// model server fails before the job is handed back to the queue. It is shorter
// than the default idle stop; each retry is reported as activity.
const DefaultModelRetryWindow = 20 * time.Minute

var defaultModelRetryBackoff = []time.Duration{5 * time.Second, 15 * time.Second, 30 * time.Second, 60 * time.Second, 2 * time.Minute}

// modelRetryPrompt is sent into the same session after the model server failed
// a turn. It is a user message, so it also repairs a history that ended with
// two assistant messages.
const modelRetryPrompt = "The model server returned an error and your last turn was interrupted. Nothing in the workspace was lost. Continue the task from where you left off."

// ErrModelUnavailable marks a run handed back because the model server kept
// failing; it is an infrastructure fault, never charged to the job.
var ErrModelUnavailable = errors.New("model server unavailable")

// acpRPCError is a JSON-RPC error returned for an ACP request.
type acpRPCError struct {
	Code    int
	Message string
	raw     any
}

func newACPRPCError(obj any) *acpRPCError {
	e := &acpRPCError{raw: obj}
	if m, ok := obj.(map[string]any); ok {
		if c, ok := m["code"].(float64); ok {
			e.Code = int(c)
		}
		e.Message, _ = m["message"].(string)
	}
	return e
}

func (e *acpRPCError) Error() string { return fmt.Sprintf("acp error: %v", e.raw) }

// permanent reports errors that a retry cannot fix: the configured model or
// its credentials are wrong.
func (e *acpRPCError) permanent() bool {
	msg := strings.ToLower(e.Message)
	for _, s := range []string{"unknown model", "model not found", "no such model", "invalid api key", "unauthorized", "forbidden", "method not found"} {
		if strings.Contains(msg, s) {
			return true
		}
	}
	return e.Code == -32601 || e.Code == -32602
}
