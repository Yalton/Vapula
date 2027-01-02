package server

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/runner"
)

type computeHostState struct {
	Name     string   `json:"name"`
	DataURL  string   `json:"data_url"`
	Labels   []string `json:"labels"`
	Cores    int      `json:"cores"`
	MemoryMB int      `json:"memory_mb"`
	// ActiveRuns and Running are the runs the host holds, and FreeCores its cores less those
	// promised to them, as the router counts them (compute_capacity.go); set when the pool is
	// listed. Running is the key bin/vapula reads, active_runs the one pool list read first.
	ActiveRuns int     `json:"active_runs"`
	Running    int     `json:"running"`
	FreeCores  float64 `json:"free_cores"`
	// MaxRuns is the most runs its runner takes at once (0: an older runner that says none).
	MaxRuns int `json:"max_runs,omitempty"`
	// Busy is the runner's word that the host is doing other work and takes no run now.
	Busy       bool   `json:"busy"`
	BusyReason string `json:"busy_reason,omitempty"`
	// HostCores is all the host's cores (Cores is what it gives the pool), and
	// CoresInUseElsewhere how many work the pool did not start is using; nil when not said.
	HostCores           int      `json:"host_cores,omitempty"`
	CoresInUseElsewhere *float64 `json:"cores_in_use_elsewhere,omitempty"`
	Load1m              float64  `json:"load_1m"`
	RunnerVersion       string   `json:"runner_version"`
	// CodeHash and ImagesHash are what the host's runner reports it runs and
	// last built (vap-mqap); Runner and Images say whether they match the
	// deployed bundle: current, stale or unknown. Set when the pool is listed.
	CodeHash   string `json:"code_hash,omitempty"`
	ImagesHash string `json:"images_hash,omitempty"`
	Runner     string `json:"runner,omitempty"`
	Images     string `json:"images,omitempty"`
	// UpdateError is why the runner's last self-update failed, from its heartbeat.
	UpdateError string `json:"update_error,omitempty"`
	Enabled     bool   `json:"enabled"`
	// DisabledReason is what the operator gave with `vapula pool disable`.
	DisabledReason string `json:"disabled_reason,omitempty"`
	LastSeenAt     int64  `json:"last_seen_at"`
	// The most cpus and memory one run may ask for on this host, as its runner reports at
	// registration; 0 when the runner is older and says nothing.
	MaxRunCPUs        float64 `json:"max_run_cpus"`
	MaxRunMemoryBytes int64   `json:"max_run_memory_bytes"`
	// Live is whether the host heartbeated within hostLiveWindow, so a run may be
	// placed on it; set when the pool is listed. bin/vapula's --dry-run reads it.
	Live bool `json:"live"`
	// WarmSlots is whether its runner keeps build directories. Slot and SlotRoom answer a listing
	// asked for one tree: whether the host holds that tree's slot free, and whether it lets the
	// repository keep as much as it asks for (compute_warm.go).
	WarmSlots bool `json:"warm_slots"`
	Slot      bool `json:"slot"`
	SlotRoom  bool `json:"slot_room"`
	// listed is the runs the host's runner listed in its last heartbeat.
	listed map[string]bool
	// freeSlots is the keys of the kept build directories no run holds, from the last heartbeat;
	// repoMaxBytes the repositories its configuration lets keep a larger one, in lower case.
	freeSlots    map[string]bool
	repoMaxBytes map[string]int64
}

// hostLiveWindow is how long after its last heartbeat a host still takes runs.
const hostLiveWindow = 5 * time.Minute

func (h *computeHostState) live(now time.Time) bool {
	return now.Sub(time.Unix(h.LastSeenAt, 0)) <= hostLiveWindow
}

type computeRunRecord struct {
	ID      string   `json:"id"`
	Host    string   `json:"host"`
	DataURL string   `json:"data_url"`
	State   string   `json:"state"`
	Command []string `json:"command"`
	Exit    *int     `json:"exit_code,omitempty"`
	Created int64    `json:"created_at"`
	// CPUs is the cores the run is counted for on its host (runSize.promise).
	CPUs float64 `json:"cpus,omitempty"`
	// FailureReason is why Vapula itself ended the run; bin/vapula says it.
	FailureReason string `json:"failure_reason,omitempty"`
	// seen is whether its runner has listed it in a heartbeat.
	seen bool
}

type computePoolState struct {
	mu      sync.RWMutex
	runners map[string]hostconfig.VapulaComputeRunner // token_sha256 -> runner
	secrets map[string]string                         // host name -> ticket_secret
	hosts   map[string]*computeHostState
	runs    map[string]*computeRunRecord
	// disabled holds hosts the operator took out of scheduling, with the
	// reason; prunes the on-demand prune each host's runner has yet to take
	// (compute_manage.go).
	disabled map[string]string
	prunes   map[string]*computePrune
	power    *powerGate
}

func newComputePoolState(cfg hostconfig.VapulaComputeConfig) *computePoolState {
	cp := &computePoolState{
		runners:  make(map[string]hostconfig.VapulaComputeRunner),
		secrets:  make(map[string]string),
		hosts:    make(map[string]*computeHostState),
		runs:     make(map[string]*computeRunRecord),
		disabled: make(map[string]string),
		prunes:   make(map[string]*computePrune),
		power:    newPowerGate(cfg.Power),
	}
	for _, r := range cfg.Runners {
		if r.TokenSHA256 != "" {
			cp.runners[strings.ToLower(strings.TrimSpace(r.TokenSHA256))] = r
		}
		if r.Name != "" && r.TicketSecret != "" {
			cp.secrets[r.Name] = r.TicketSecret
		}
	}
	return cp
}

func (cp *computePoolState) authRunner(r *http.Request) (hostconfig.VapulaComputeRunner, bool) {
	hdr := strings.TrimSpace(r.Header.Get("Authorization"))
	if len(hdr) <= 7 || !strings.EqualFold(hdr[:7], "Bearer ") {
		return hostconfig.VapulaComputeRunner{}, false
	}
	sum := sha256.Sum256([]byte(strings.TrimSpace(hdr[7:])))
	hashHex := hex.EncodeToString(sum[:])
	cp.mu.RLock()
	rn, ok := cp.runners[hashHex]
	cp.mu.RUnlock()
	return rn, ok
}

func (s *Server) registerComputePoolRoutes() {
	cp := newComputePoolState(s.vapulaCfg.Compute)
	s.computePool = cp
	if disabled, err := s.store.DisabledComputeHosts(context.Background()); err != nil {
		log.Printf("compute pool: reading the disabled hosts: %v; every host starts enabled", err)
	} else {
		cp.disabled = disabled
	}

	s.mux.HandleFunc("POST /api/v1/compute/hosts/register", func(w http.ResponseWriter, r *http.Request) {
		rn, ok := cp.authRunner(r)
		if !ok {
			writeError(w, r, http.StatusUnauthorized, "invalid runner token", "", nil)
			return
		}
		var body struct {
			DataURL       string           `json:"data_url"`
			Labels        []string         `json:"labels"`
			Cores         int              `json:"cores"`
			MemoryMB      int              `json:"memory_mb"`
			RunnerVersion string           `json:"runner_version"`
			Version       string           `json:"version"`
			CodeHash      string           `json:"code_hash"`
			ImagesHash    string           `json:"images_hash"`
			MaxRunCPUs    float64          `json:"max_run_cpus"`
			MaxRunMemory  int64            `json:"max_run_memory_bytes"`
			MaxRuns       int              `json:"max_runs"`
			WarmSlots     bool             `json:"warm_slots"`
			RepoMaxBytes  map[string]int64 `json:"warm_repository_max_bytes"`
			hostWork
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		if body.RunnerVersion == "" {
			body.RunnerVersion = body.Version // a runner from before runner_version
		}
		cp.mu.Lock()
		reason, disabled := cp.disabled[rn.Name]
		h := &computeHostState{
			Name: rn.Name, DataURL: body.DataURL, Labels: body.Labels,
			Cores: body.Cores, MemoryMB: body.MemoryMB, FreeCores: float64(body.Cores),
			RunnerVersion: body.RunnerVersion, Enabled: !disabled, DisabledReason: reason, LastSeenAt: time.Now().Unix(),
			MaxRunCPUs: body.MaxRunCPUs, MaxRunMemoryBytes: body.MaxRunMemory, MaxRuns: max(body.MaxRuns, 0),
			CodeHash: body.CodeHash, ImagesHash: body.ImagesHash,
			WarmSlots: body.WarmSlots, repoMaxBytes: lowerNames(body.RepoMaxBytes),
		}
		// A runner registers again when its labels change: the runs and slots it listed still count.
		if old := cp.hosts[rn.Name]; old != nil {
			h.listed, h.freeSlots = old.listed, old.freeSlots
		}
		body.hostWork.apply(h)
		cp.hosts[rn.Name] = h
		cp.mu.Unlock()
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "host": rn.Name})
	})

	s.mux.HandleFunc("POST /api/v1/compute/hosts/heartbeat", func(w http.ResponseWriter, r *http.Request) {
		rn, ok := cp.authRunner(r)
		if !ok {
			writeError(w, r, http.StatusUnauthorized, "invalid runner token", "", nil)
			return
		}
		var body struct {
			Load1m      float64         `json:"load_1m"`
			RunningRuns []string        `json:"running_runs"`
			PruneResult json.RawMessage `json:"prune_result"`
			UpdateError string          `json:"update_error"`
			Slots       []heldSlot      `json:"slots"`
			hostWork
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		cp.mu.Lock()
		h, exists := cp.hosts[rn.Name]
		if !exists {
			cp.mu.Unlock()
			writeError(w, r, http.StatusConflict, "host not registered", "", nil)
			return
		}
		h.Load1m = body.Load1m
		h.LastSeenAt = time.Now().Unix()
		h.UpdateError = body.UpdateError
		h.freeSlots = freeSlots(body.Slots)
		body.hostWork.apply(h)
		// A run its client gave up (POST .../stop) is stopped by its runner here (vap-abki).
		stop := []string{}
		h.listed = make(map[string]bool, len(body.RunningRuns))
		for _, id := range body.RunningRuns {
			rec := cp.adopt(rn.Name, id, "running")
			if rec == nil || rec.Host != rn.Name {
				continue
			}
			h.listed[id], rec.seen = true, true
			if rec.State == "stopped" {
				stop = append(stop, id)
			}
		}
		prune := cp.pruneForHeartbeat(rn.Name, body.PruneResult)
		cp.mu.Unlock()
		answer := map[string]any{"ok": true, "stop": stop}
		if prune != nil {
			answer["prune"] = prune
		}
		// The runner the host should run; one with self_update on updates when idle.
		if code, images := wantedRunner(runnerBundleDir(s.vapulaCfg.Compute)); code != "" {
			answer["runner"] = map[string]string{"code_hash": code, "images_hash": images}
		}
		writeJSON(w, http.StatusOK, answer)
	})

	s.mux.Handle("GET /api/v1/compute/pool", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		slot := slotAsked(r.URL.Query())
		wantCode, wantImages := wantedRunner(runnerBundleDir(s.vapulaCfg.Compute))
		cp.mu.RLock()
		hosts := make([]computeHostState, 0, len(cp.hosts))
		now := time.Now()
		loads := cp.loads(now)
		for _, h := range cp.hosts {
			c := *h
			c.showLoad(loads[h.Name])
			c.Live = h.live(now)
			if why := cp.power.bars(h.Name, now); why != "" && !c.Busy {
				c.Busy, c.BusyReason = true, why
			}
			c.Slot, c.SlotRoom = slot.heldBy(h), slot.roomOn(h)
			c.Runner, c.Images = staleness(h.CodeHash, wantCode), staleness(h.ImagesHash, wantImages)
			hosts = append(hosts, c)
		}
		configured, power := len(cp.secrets), cp.power.show(now)
		cp.mu.RUnlock()
		writeJSON(w, http.StatusOK, map[string]any{
			"enabled":            s.vapulaCfg.Compute.Enabled,
			"configured_runners": configured,
			"hosts":              hosts,
			"power":              power,
		})
	})))

	s.mux.HandleFunc("GET /api/v1/compute/runner/bundle", func(w http.ResponseWriter, r *http.Request) {
		if _, ok := cp.authRunner(r); !ok {
			writeError(w, r, http.StatusUnauthorized, "invalid runner token", "", nil)
			return
		}
		serveRunnerBundle(w, r, runnerBundleDir(s.vapulaCfg.Compute))
	})

	s.registerComputeRunRoutes(cp)
	s.registerComputeManageRoutes(cp)
}

func (s *Server) registerComputeRunRoutes(cp *computePoolState) {
	s.mux.Handle("POST /api/v1/compute/runs", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Request  json.RawMessage `json:"request"`
			Requires []string        `json:"requires"`
			Host     string          `json:"host"`
			Repo     string          `json:"repo"`
			Command  []string        `json:"command"`
			Tree     string          `json:"tree"`
			DryRun   bool            `json:"dry_run"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
			return
		}
		size, err := parseRunSize(body.Request)
		if err != nil {
			writeError(w, r, http.StatusBadRequest, err.Error(), "request", nil)
			return
		}
		b := make([]byte, 5)
		_, _ = rand.Read(b)
		runID := "r-" + hex.EncodeToString(b)
		best, secret, refusal, reason := cp.lease(runID, body.Host, body.Requires, size, slotWanted(body.Request), body.Command, body.DryRun)
		if best == nil {
			if reason == "no host free" {
				w.Header().Set("Retry-After", "5")
			}
			writeNoHost(w, r, refusal, reason)
			return
		}
		reqBytes := []byte(strings.TrimSpace(string(body.Request)))
		if len(reqBytes) == 0 {
			reqBytes, _ = json.Marshal(body)
		}
		expires := time.Now().Add(5 * time.Minute).Unix()
		tok, err := runner.SignTicket(secret, runID, computeTicketClient, expires, reqBytes, body.Repo)
		if err != nil {
			cp.mu.Lock()
			delete(cp.runs, runID) // no ticket, so no run: its place is free again
			cp.mu.Unlock()
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusCreated, map[string]any{
			"run":            map[string]any{"id": runID},
			"run_id":         runID,
			"host":           best.Name,
			"data_url":       best.DataURL,
			"ticket":         tok,
			"ticket_expires": expires,
		})
	})))

	s.mux.Handle("POST /api/v1/compute/runs/{id}/stop", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cp.mu.Lock()
		if rec := cp.runs[r.PathValue("id")]; rec != nil {
			rec.State = "stopped"
		}
		cp.mu.Unlock()
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})))

	s.mux.Handle("POST /api/v1/compute/runs/{id}/ticket", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cp.mu.RLock()
		rec := cp.runs[r.PathValue("id")]
		secret := ""
		if rec != nil {
			secret = cp.secrets[rec.Host]
		}
		cp.mu.RUnlock()
		if rec == nil {
			writeError(w, r, http.StatusNotFound, "run not found", "id", nil)
			return
		}
		expires := time.Now().Add(5 * time.Minute).Unix()
		tok, err := runner.SignTicket(secret, rec.ID, computeTicketClient, expires, nil, "")
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"host": rec.Host, "data_url": rec.DataURL, "ticket": tok, "ticket_expires": expires,
		})
	})))

	s.mux.Handle("GET /api/v1/compute/runs/{id}", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cp.mu.RLock()
		rec := cp.runs[r.PathValue("id")]
		var shown computeRunRecord
		if rec != nil {
			shown = *rec
		}
		cp.mu.RUnlock()
		if rec == nil {
			writeError(w, r, http.StatusNotFound, "run not found", "id", nil)
			return
		}
		if shown.FailureReason != "" {
			shown.State = "failed"
		}
		writeJSON(w, http.StatusOK, shown)
	})))

	s.mux.HandleFunc("POST /api/v1/compute/runs/{id}/result", func(w http.ResponseWriter, r *http.Request) {
		rn, ok := cp.authRunner(r)
		if !ok {
			writeError(w, r, http.StatusUnauthorized, "invalid runner token", "", nil)
			return
		}
		var body struct {
			ExitCode int    `json:"exit_code"`
			State    string `json:"state"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		cp.mu.Lock()
		if rec := cp.adopt(rn.Name, r.PathValue("id"), body.State); rec != nil && rec.Host == rn.Name {
			rec.Exit = &body.ExitCode
			rec.State = body.State
		}
		cp.mu.Unlock()
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})
}

var computeRunID = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,62}$`)

// adopt returns the run *id*, recording it as host's run in *state* when
// vapulad does not know it. Runs are kept only in memory, so after a restart
// a run that is still going, or finished but not yet reported, is known again
// from its runner's heartbeat or result; its client can then renew its ticket
// to fetch the outputs (vap-696t). A run another host holds is returned as is.
// The caller holds cp.mu.
func (cp *computePoolState) adopt(host, id, state string) *computeRunRecord {
	if rec := cp.runs[id]; rec != nil || !computeRunID.MatchString(id) {
		return rec
	}
	rec := &computeRunRecord{ID: id, Host: host, State: state, Created: time.Now().Unix()}
	if h := cp.hosts[host]; h != nil {
		// Its size was lost with vapulad's memory: it is counted for the most one run may use.
		rec.DataURL, rec.CPUs = h.DataURL, runSize{}.promise(h)
	}
	cp.runs[id] = rec
	return rec
}

func hostHasLabels(have, need []string) bool {
	if len(need) == 0 {
		return true
	}
	set := make(map[string]bool, len(have))
	for _, l := range have {
		set[strings.ToLower(strings.TrimSpace(l))] = true
	}
	for _, req := range need {
		if !set[strings.ToLower(strings.TrimSpace(req))] {
			return false
		}
	}
	return true
}

// runSize is what one run asks for: cpus and memory in bytes, 0 when it leaves them to the runner.
type runSize struct {
	cpus   float64
	memory int64
	asked  string
}

func (z runSize) String() string { return z.asked }

// fits says whether the host's runner takes a run this large. A runner that reported no limit
// (one from before the limits were sent) is given the benefit of the doubt.
func (z runSize) fits(h *computeHostState) bool {
	if z.cpus > 0 && h.MaxRunCPUs > 0 && z.cpus > h.MaxRunCPUs {
		return false
	}
	return z.memory == 0 || h.MaxRunMemoryBytes == 0 || z.memory <= h.MaxRunMemoryBytes
}

var runMemorySize = regexp.MustCompile(`^([1-9][0-9]*)([bkmg]?)$`)

// parseRunSize reads cpus and memory from a run request, written as the runner reads them
// (runner/vapula_runner/server.py): cpus a number, memory a size such as 4g or 512m.
func parseRunSize(raw json.RawMessage) (runSize, error) {
	var req struct {
		CPUs   json.RawMessage `json:"cpus"`
		Memory json.RawMessage `json:"memory"`
	}
	if len(raw) == 0 || string(raw) == "null" {
		return runSize{}, nil
	}
	if err := json.Unmarshal(raw, &req); err != nil {
		return runSize{}, fmt.Errorf("the request is not a JSON object")
	}
	var z runSize
	var parts []string
	if len(req.CPUs) > 0 && string(req.CPUs) != "null" {
		if err := json.Unmarshal(req.CPUs, &z.cpus); err != nil || z.cpus <= 0 {
			return runSize{}, fmt.Errorf("cpus must be a number above 0")
		}
		parts = append(parts, strconv.FormatFloat(z.cpus, 'g', -1, 64)+" cpus")
	}
	if len(req.Memory) > 0 && string(req.Memory) != "null" {
		var text string
		if err := json.Unmarshal(req.Memory, &text); err != nil {
			return runSize{}, fmt.Errorf("memory must be a size such as 4g or 512m")
		}
		if text != "" {
			m := runMemorySize.FindStringSubmatch(strings.ToLower(text))
			if m == nil {
				return runSize{}, fmt.Errorf("memory must be a size such as 4g or 512m")
			}
			n, err := strconv.ParseInt(m[1], 10, 64)
			shift := map[string]uint{"": 0, "b": 0, "k": 10, "m": 20, "g": 30}[m[2]]
			if err != nil || n > (1<<62)>>shift {
				return runSize{}, fmt.Errorf("memory must be a size such as 4g or 512m")
			}
			z.memory = n << shift
			parts = append(parts, text+" of memory")
		}
	}
	z.asked = strings.Join(parts, " and ")
	return z, nil
}

// writeNoHost answers a run request no host was chosen for. bin/vapula reads
// reason: "no host free" means ask again, "no host can take the run" means
// waiting will not help.
func writeNoHost(w http.ResponseWriter, r *http.Request, msg, reason string) {
	writeJSON(w, http.StatusServiceUnavailable, map[string]any{
		"error": msg, "reason": reason, "request_id": adapters.RequestIDFromContext(r.Context()),
	})
}
