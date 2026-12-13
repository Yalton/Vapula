package server

import (
	"context"
	"encoding/json"
)

// lastActivity is when a running job's agent last did something and what
// kind of thing, from the job's latest worker event (vap-2pfy). A job's
// updated_at moves only between stages, so an hour of work looked like an
// hour of silence. The label names only the kind of action, never a command
// or its output, which can hold secrets. Both are nil when there is no event
// yet. Thoughts are not stored, so a long think shows as the last action.
func (s *Server) lastActivity(ctx context.Context, threadID string) (any, any) {
	if s.store == nil {
		return nil, nil
	}
	ev, err := s.store.LatestThreadEvent(ctx, threadID)
	if err != nil || ev == nil {
		return nil, nil
	}
	return ev.CreatedAt, activityLabel(ev.BodyJSON)
}

// activityLabel names a stored worker event in a few plain words.
func activityLabel(body string) string {
	var ev struct {
		Type string `json:"type"`
		Kind string `json:"kind"`
		Tool string `json:"tool"`
	}
	_ = json.Unmarshal([]byte(body), &ev)
	if ev.Type != "tool_call" {
		if ev.Kind == "MessageEvent" {
			return "wrote a message"
		}
		return "worked"
	}
	switch ev.Kind {
	case "execute":
		return "ran a command"
	case "edit":
		return "edited a file"
	case "read":
		return "read a file"
	case "search":
		return "searched the code"
	case "fetch":
		return "fetched a web page"
	}
	switch ev.Tool {
	case "verify":
		return "ran the checks"
	case "shell", "bash":
		return "ran a command"
	case "edit", "write", "patch":
		return "edited a file"
	case "read":
		return "read a file"
	case "grep", "glob", "list":
		return "searched the code"
	case "webfetch":
		return "fetched a web page"
	}
	return "used a tool"
}
