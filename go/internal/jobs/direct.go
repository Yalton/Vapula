package jobs

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"time"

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
	return d.SubmitDirectJob(ctx, DirectJob{Contact: contact, Repo: repo, Instruction: instruction, PastGate: pastGate, Client: client})
}

// DirectJob is a direct job submission. ClientRef, BaseBranch, Handoff and
// ReplacesThread come from the job API (vap-ygek.10): see store.Thread.
type DirectJob struct {
	Contact, Repo, Instruction, PastGate, Client string
	ClientRef, BaseBranch, ReplacesThread        string
	// OwnerAsked is why the owner asked for the job; Basic marks basic work
	// (store.UsageMark).
	OwnerAsked string
	Basic      bool
	// StartFrom is a branch of Repo the job starts from (store.StartFromKey).
	StartFrom string
	Handoff   bool
	// Drill marks a test run (store.DrillKey).
	Drill  bool
	Repair bool // the watcher's repair; no API or MCP caller sets it
}

// SubmitDirectJob is SubmitDirect with the job API's fields. A BaseBranch
// travels in the work item's payload, where the scheduler starts from it.
func (d DirectService) SubmitDirectJob(ctx context.Context, j DirectJob) (store.Thread, error) {
	if j.Contact == "" || j.Repo == "" || j.Instruction == "" {
		return store.Thread{}, errors.New("contact, repo, and instruction are required")
	}
	id := "d-" + randID(6)
	th := store.Thread{
		ID:             id,
		Kind:           "direct",
		Contact:        j.Contact,
		Repo:           j.Repo,
		Instruction:    j.Instruction,
		State:          "queued",
		PastGate:       j.PastGate,
		Client:         j.Client,
		ClientRef:      j.ClientRef,
		BaseBranch:     j.BaseBranch,
		Handoff:        j.Handoff,
		ReplacesThread: j.ReplacesThread,
	}
	d.stamp(&th)
	if err := d.Store.CreateThread(ctx, th); err != nil {
		return store.Thread{}, err
	}
	body := map[string]any{"thread_id": id, "instruction": j.Instruction, "red_repair": j.Repair}
	if j.BaseBranch != "" {
		body["base_branch"] = j.BaseBranch
	}
	if j.StartFrom != "" {
		body[store.StartFromKey] = j.StartFrom
	}
	if j.OwnerAsked != "" {
		body[store.OwnerAskedKey] = j.OwnerAsked
	}
	if j.Basic {
		body[store.BasicKey] = true
	}
	if j.Drill {
		body[store.DrillKey] = true
	}
	payload, _ := json.Marshal(body)
	if err := d.Store.EnqueueWorkItem(ctx, store.WorkItem{
		ID:          "direct:" + id,
		SourceKind:  "direct",
		Repo:        j.Repo,
		ExternalID:  id,
		AgentID:     j.Contact,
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

func randID(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}
