package server

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"sort"
	"strings"
)

// The operator's pool controls behind `vapula pool disable|enable|prune`
// (vap-no9n). They are for the owner and for clients with
// may_manage_compute (client_scope.go). A disabled host stays disabled
// across vapulad restarts (the store's vap_compute_disabled); a prune lives
// in memory like the rest of the pool, so a restart forgets one no runner
// has picked up yet.

// computePrune is an on-demand prune waiting for its host's runner. The
// runner takes it from a heartbeat answer and reports the counts in a later
// heartbeat (runner/vapula_runner/control.py).
type computePrune struct {
	ID  string `json:"id"`
	All bool   `json:"all"`
}

// isComputeManageRoute says whether route is one of the pool controls.
func isComputeManageRoute(route string) bool {
	return route == "/api/v1/compute/pool/prune" ||
		route == "/api/v1/compute/hosts/{name}/disable" ||
		route == "/api/v1/compute/hosts/{name}/enable"
}

// configured says whether a runner is configured under name.
func (cp *computePoolState) configured(name string) bool {
	cp.mu.RLock()
	defer cp.mu.RUnlock()
	_, ok := cp.secrets[name]
	return ok
}

// setEnabled takes a configured host out of scheduling or puts it back. The
// state outlives the host's re-registration. It returns false for a name no
// runner is configured under.
func (cp *computePoolState) setEnabled(name string, enabled bool, reason string) (computeHostState, bool) {
	cp.mu.Lock()
	defer cp.mu.Unlock()
	if _, ok := cp.secrets[name]; !ok {
		return computeHostState{}, false
	}
	if enabled {
		delete(cp.disabled, name)
		reason = ""
	} else {
		cp.disabled[name] = reason
	}
	h := cp.hosts[name]
	if h == nil {
		return computeHostState{Name: name, Enabled: enabled, DisabledReason: reason}, true
	}
	h.Enabled, h.DisabledReason = enabled, reason
	return *h, true
}

// queuePrune queues a prune for host, or for every registered host when host
// is "". It returns what it queued, sorted by host, and false when the named
// host is not registered.
func (cp *computePoolState) queuePrune(host string, all bool) ([]map[string]any, bool) {
	cp.mu.Lock()
	defer cp.mu.Unlock()
	names := []string{}
	if host != "" {
		if cp.hosts[host] == nil {
			return nil, false
		}
		names = append(names, host)
	} else {
		for name := range cp.hosts {
			names = append(names, name)
		}
		sort.Strings(names)
	}
	queued := make([]map[string]any, 0, len(names))
	for _, name := range names {
		b := make([]byte, 5)
		_, _ = rand.Read(b)
		p := &computePrune{ID: "p-" + hex.EncodeToString(b), All: all}
		cp.prunes[name] = p
		queued = append(queued, map[string]any{"host": name, "id": p.ID, "all": p.All})
	}
	return queued, true
}

// pruneForHeartbeat records a prune the runner reports as done and returns
// the prune still waiting for it, or nil. The caller holds cp.mu.
func (cp *computePoolState) pruneForHeartbeat(host string, result json.RawMessage) *computePrune {
	p := cp.prunes[host]
	if p == nil {
		return nil
	}
	var done struct {
		ID string `json:"id"`
	}
	if len(result) > 0 && json.Unmarshal(result, &done) == nil && done.ID == p.ID {
		delete(cp.prunes, host)
		return nil
	}
	return p
}

func (s *Server) registerComputeManageRoutes(cp *computePoolState) {
	setEnabled := func(enabled bool) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			var body struct {
				Reason string `json:"reason"`
			}
			if r.ContentLength != 0 {
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
					return
				}
			}
			name, reason := r.PathValue("name"), strings.TrimSpace(body.Reason)
			if !cp.configured(name) {
				writeError(w, r, http.StatusNotFound, "no pool host "+name+" is configured", "name", nil)
				return
			}
			if err := s.store.SetComputeHostDisabled(r.Context(), name, !enabled, reason); err != nil {
				writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
				return
			}
			h, _ := cp.setEnabled(name, enabled, reason)
			writeJSON(w, http.StatusOK, map[string]any{
				"host": h.Name, "enabled": h.Enabled, "disabled_reason": h.DisabledReason,
			})
		}
	}
	s.mux.Handle("POST /api/v1/compute/hosts/{name}/disable", s.requireAuth(setEnabled(false)))
	s.mux.Handle("POST /api/v1/compute/hosts/{name}/enable", s.requireAuth(setEnabled(true)))

	s.mux.Handle("POST /api/v1/compute/pool/prune", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			All  bool   `json:"all"`
			Host string `json:"host"`
		}
		if r.ContentLength != 0 {
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
				return
			}
		}
		queued, ok := cp.queuePrune(strings.TrimSpace(body.Host), body.All)
		if !ok {
			writeError(w, r, http.StatusNotFound, "pool host "+body.Host+" is not registered", "host", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"queued": queued})
	})))
}
