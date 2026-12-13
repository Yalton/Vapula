package server

import (
	"context"
	"encoding/json"

	"vapula.dev/vapula/internal/scheduler"
	"vapula.dev/vapula/internal/store"
)

// lastActivity is when a running job's agent last did something and what
// kind of thing, from the job's latest worker event (vap-2pfy). A job's
// updated_at moves only between stages, so an hour of work looked like an
// hour of silence. The label names only the kind of action, never a command
// or its output, which can hold secrets. Both are nil when there is no event
// yet. Thoughts are not stored, so a long think shows as the last action.
// Vapula's own check-in lines are not the agent's activity and are left out.
func (s *Server) lastActivity(ctx context.Context, threadID string) (any, any) {
	if s.store == nil {
		return nil, nil
	}
	ev, err := s.store.LatestThreadEventExcept(ctx, threadID, scheduler.CheckinEventPrefix)
	if err != nil || ev == nil {
		return nil, nil
	}
	return ev.CreatedAt, scheduler.ActivityLabel(ev.BodyJSON)
}

// latestCheckin is the job's newest check-in line (vap-bzdl), or nil.
func (s *Server) latestCheckin(ctx context.Context, threadID string) any {
	if s.store == nil {
		return nil
	}
	evs, err := s.store.OwnerMessageEvents(ctx, threadID, scheduler.CheckinEventPrefix)
	if err != nil || len(evs) == 0 {
		return nil
	}
	return checkinView(evs[len(evs)-1])
}

func checkinView(ev store.ThreadEvent) any {
	var body struct {
		Text string `json:"text"`
	}
	_ = json.Unmarshal([]byte(ev.BodyJSON), &body)
	return map[string]any{"at": ev.CreatedAt, "text": body.Text}
}

// withActivity adds a running job's last_activity_at, last_activity and
// checkin to its MCP view (jobView), as GET /api/v1/jobs gives them, so a
// client that reaches Vapula only through MCP sees a long job is alive
// (vap-yrcc).
func (s *Server) withActivity(ctx context.Context, v map[string]any) map[string]any {
	id, _ := v["job_id"].(string)
	if state, _ := v["state"].(string); id == "" || (state != "running" && state != "publishing") {
		return v
	}
	v["last_activity_at"], v["last_activity"] = s.lastActivity(ctx, id)
	v["checkin"] = s.latestCheckin(ctx, id)
	return v
}
