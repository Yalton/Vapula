package server

import (
	"errors"
	"fmt"
	"net/http"
	"time"
)

// wait_for_job and list_agents, which the Python jobs MCP had and the Go
// one dropped (vap-ygek.11). An agent that submits a job follows it with
// wait_for_job rather than calling job_status in a loop.

const (
	waitDefaultSeconds = 60
	waitLimitSeconds   = 300
	// waitsAtOnce bounds the wait_for_job calls held open across all
	// callers; each holds a request and reads the job every waitPoll.
	waitsAtOnce = 32
)

// waitPoll is how often a wait reads the job; tests shorten it.
var waitPoll = 2 * time.Second

var waitSlots = make(chan struct{}, waitsAtOnce)

func jobsWaitTools() []map[string]any {
	return []map[string]any{
		{
			"name":  "wait_for_job",
			"title": "Wait for a job",
			"description": fmt.Sprintf("Block until the job is done (merged, failed, stopped, blocked) or needs input (needs-you), or until "+
				"timeout_seconds (default %d, at most %d) pass; then return job_status with timed_out. Call it again to keep waiting.",
				waitDefaultSeconds, waitLimitSeconds),
			"inputSchema": map[string]any{"type": "object", "additionalProperties": false, "required": []string{"job_id"},
				"properties": map[string]any{
					"job_id":          jobIDSchema,
					"timeout_seconds": map[string]any{"type": "integer", "minimum": 0, "maximum": waitLimitSeconds, "default": waitDefaultSeconds},
				}},
		},
		{
			"name":        "list_agents",
			"title":       "List fleet agents",
			"description": "The agents a job can name as contact: id, name, handle, tier, provider (null for none), engine, engine_model, modes. Archived agents are left out unless include_archived is true.",
			"inputSchema": map[string]any{"type": "object", "additionalProperties": false,
				"properties": map[string]any{"include_archived": map[string]any{"type": "boolean", "default": false}}},
		},
	}
}

// waitForJob reads the job every waitPoll until it is done, the timeout
// passes, or the caller goes away.
func (s *Server) waitForJob(outer *http.Request, id string, args map[string]any) (any, error) {
	timeout := waitDefaultSeconds
	if f, ok := args["timeout_seconds"].(float64); ok {
		if f < 0 || f > waitLimitSeconds {
			return nil, fmt.Errorf("timeout_seconds must be between 0 and %d", waitLimitSeconds)
		}
		timeout = int(f)
	}
	select {
	case waitSlots <- struct{}{}:
		defer func() { <-waitSlots }()
	default:
		return nil, fmt.Errorf("%d waits are already running; use job_status, or wait for one to return", waitsAtOnce)
	}
	deadline := time.Now().Add(time.Duration(timeout) * time.Second)
	for {
		var th map[string]any
		if err := s.replay(outer, http.MethodGet, "/api/threads/"+id, nil, &th); err != nil {
			return nil, err
		}
		job := jobView(th)
		if done, _ := job["done"].(bool); done || !time.Now().Before(deadline) {
			job["timed_out"] = !done
			return job, nil
		}
		select {
		case <-outer.Context().Done():
			return nil, errors.New("the request ended before the job did")
		case <-time.After(min(waitPoll, time.Until(deadline))):
		}
	}
}

func (s *Server) listAgents(outer *http.Request, args map[string]any) (any, error) {
	archived, _ := args["include_archived"].(bool)
	var contacts []map[string]any
	if err := s.replay(outer, http.MethodGet, "/api/contacts", nil, &contacts); err != nil {
		return nil, err
	}
	agents := []map[string]any{}
	for _, c := range contacts {
		if a, _ := c["archived"].(bool); a && !archived {
			continue
		}
		delete(c, "avatar")
		agents = append(agents, c)
	}
	return map[string]any{"agents": agents}, nil
}
