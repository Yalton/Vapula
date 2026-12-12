package jobs

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"sync"
	"time"

	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/store"
)

// DirectService creates direct/goal threads and enqueues them onto the unified WorkItem store.
type DirectService struct {
	Store *store.Store
	Now   func() time.Time
}

func (d DirectService) now() time.Time {
	if d.Now != nil {
		return d.Now()
	}
	return time.Now()
}

// stamp sets a new thread's created and updated times, so the thread a
// Submit call returns matches the stored row.
func (d DirectService) stamp(th *store.Thread) {
	now := d.now().UTC().Format(time.RFC3339)
	th.CreatedAt, th.UpdatedAt = now, now
}

// SubmitDirect creates a direct thread row and queues a matching WorkItem on
// the shared scheduler. client is the API client submitting it ("" for the
// owner), recorded so a scoped client sees only its own jobs.
func (d DirectService) SubmitDirect(ctx context.Context, contact, repo, instruction, pastGate, client string) (store.Thread, error) {
	if contact == "" || repo == "" || instruction == "" {
		return store.Thread{}, errors.New("contact, repo, and instruction are required")
	}
	id := "d-" + randID(6)
	th := store.Thread{
		ID:          id,
		Kind:        "direct",
		Contact:     contact,
		Repo:        repo,
		Instruction: instruction,
		State:       "queued",
		PastGate:    pastGate,
		Client:      client,
	}
	d.stamp(&th)
	if err := d.Store.CreateThread(ctx, th); err != nil {
		return store.Thread{}, err
	}
	payload, _ := json.Marshal(map[string]any{"thread_id": id, "instruction": instruction})
	if err := d.Store.EnqueueWorkItem(ctx, store.WorkItem{
		ID:          "direct:" + id,
		SourceKind:  "direct",
		Repo:        repo,
		ExternalID:  id,
		AgentID:     contact,
		Priority:    1,
		PayloadJSON: string(payload),
	}, d.now()); err != nil {
		return store.Thread{}, err
	}
	return th, nil
}

// CreateTeamThread creates a team job thread (kind="team") without enqueueing a lead item.
func (d DirectService) CreateTeamThread(ctx context.Context, repo, instruction, standingTeamID string) (store.Thread, error) {
	if repo == "" || instruction == "" {
		return store.Thread{}, errors.New("repo and instruction are required")
	}
	id := "t-" + randID(6)
	th := store.Thread{
		ID:             id,
		Kind:           "team",
		Contact:        "team",
		Repo:           repo,
		Instruction:    instruction,
		State:          "queued",
		PastGate:       "inherit",
		StandingTeamID: standingTeamID,
	}
	d.stamp(&th)
	if err := d.Store.CreateThread(ctx, th); err != nil {
		return store.Thread{}, err
	}
	return th, nil
}

// SubmitTeam creates a team job thread (kind="team") and enqueues its lead WorkItem.
func (d DirectService) SubmitTeam(ctx context.Context, repo, instruction, standingTeamID string) (store.Thread, error) {
	th, err := d.CreateTeamThread(ctx, repo, instruction, standingTeamID)
	if err != nil {
		return store.Thread{}, err
	}
	payload, _ := json.Marshal(map[string]any{"thread_id": th.ID, "instruction": instruction})
	if err := d.Store.EnqueueWorkItem(ctx, store.WorkItem{
		ID:          "team:" + th.ID,
		SourceKind:  "team",
		Repo:        repo,
		ExternalID:  th.ID,
		AgentID:     "local",
		Priority:    1,
		PayloadJSON: string(payload),
	}, d.now()); err != nil {
		return store.Thread{}, err
	}
	return th, nil
}

// GoalSpec defines a check- or metric-driven iterative goal loop.
type GoalSpec struct {
	Mode          string   `json:"mode"`      // "check" | "metric"
	Direction     string   `json:"direction"` // "min" | "max"
	Target        *float64 `json:"target,omitempty"`
	MaxIterations int      `json:"max_iterations"`
	Keep          string   `json:"keep"` // "all" | "best"
}

// GoalStepResult is the output of one evaluated iteration.
type GoalStepResult struct {
	Passed    bool
	Metric    float64
	CommitSHA string
}

// GoalOutcome summarizes the completed goal loop.
type GoalOutcome struct {
	Met        bool
	Iterations int
	BestMetric *float64
	BestSHA    string
	KeptSHAs   []string
}

// RunGoalLoop evaluates up to spec.MaxIterations iterations with keep=best/all semantics.
func RunGoalLoop(ctx context.Context, spec GoalSpec, step func(ctx context.Context, iter int) (GoalStepResult, error)) (GoalOutcome, error) {
	maxIter := spec.MaxIterations
	if maxIter <= 0 {
		maxIter = 5
	}
	var out GoalOutcome
	for i := 1; i <= maxIter; i++ {
		if ctx.Err() != nil {
			return out, ctx.Err()
		}
		res, err := step(ctx, i)
		if err != nil {
			return out, err
		}
		out.Iterations = i
		if spec.Mode == "check" {
			if res.Passed {
				out.Met = true
				out.BestSHA = res.CommitSHA
				out.KeptSHAs = append(out.KeptSHAs, res.CommitSHA)
				return out, nil
			}
			continue
		}
		improved := out.BestMetric == nil ||
			(spec.Direction == "min" && res.Metric < *out.BestMetric) ||
			(spec.Direction != "min" && res.Metric > *out.BestMetric)
		if improved {
			v := res.Metric
			out.BestMetric = &v
			out.BestSHA = res.CommitSHA
			out.KeptSHAs = append(out.KeptSHAs, res.CommitSHA)
		} else if spec.Keep != "best" {
			out.KeptSHAs = append(out.KeptSHAs, res.CommitSHA)
		}
		if spec.Target != nil {
			if (spec.Direction == "min" && res.Metric <= *spec.Target) ||
				(spec.Direction != "min" && res.Metric >= *spec.Target) {
				out.Met = true
				return out, nil
			}
		}
	}
	return out, nil
}

// PoolHost describes one registered vapula-runner compute host.
type PoolHost struct {
	Name       string
	RunnerURL  string
	Secret     string
	FreeSlots  int
	WarmSlots  map[string]bool
}

// ComputeRouter selects the best idle pool host (preferring warm-slot affinity)
// and issues signed v2 HMAC run tickets.
type ComputeRouter struct {
	mu    sync.RWMutex
	hosts map[string]*PoolHost
}

func NewComputeRouter() *ComputeRouter {
	return &ComputeRouter{hosts: make(map[string]*PoolHost)}
}

func (r *ComputeRouter) RegisterHost(h PoolHost) {
	r.mu.Lock()
	defer r.mu.Unlock()
	cp := h
	r.hosts[h.Name] = &cp
}

// Lease selects an idle host (preferring matching SlotKey) and returns a signed v2 ticket.
func (r *ComputeRouter) Lease(client, repo, tree string, rawReq []byte, now time.Time) (runID, hostName, runnerURL, ticket string, err error) {
	slot := ""
	if repo != "" && tree != "" {
		slot = runner.SlotKey(client, repo, tree)
	}
	r.mu.RLock()
	var chosen *PoolHost
	for _, h := range r.hosts {
		if h.FreeSlots <= 0 {
			continue
		}
		if slot != "" && h.WarmSlots[slot] {
			chosen = h
			break
		}
		if chosen == nil || h.FreeSlots > chosen.FreeSlots {
			chosen = h
		}
	}
	r.mu.RUnlock()
	if chosen == nil {
		return "", "", "", "", errors.New("no idle compute pool host available")
	}
	runID = "run-" + randID(6)
	tok, err := runner.SignTicket(chosen.Secret, runID, client, now.Unix()+runner.DefaultLifetime, rawReq, repo)
	if err != nil {
		return "", "", "", "", err
	}
	return runID, chosen.Name, chosen.RunnerURL, tok, nil
}

func randID(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}
