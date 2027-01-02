package scheduler

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/store"
)

// WorkExecutor runs one claimed WorkItem through harness -> verify -> PR/merge.
type WorkExecutor interface {
	ExecuteWorkItem(ctx context.Context, item *store.WorkItem) ExecutionOutcome
}

// ExecutionOutcome summarizes the result of running one WorkItem asynchronously.
type ExecutionOutcome struct {
	FinalState  string // store.WorkStateDone | WorkStateBlocked | WorkStateFailed | WorkStateNeedsOwner | WorkStateHeld | WorkStateQueued
	Phase       string
	ErrorKind   string
	ErrorDetail string
	PRNumber    int
	PRURL       string
	// Provider and Model are what a provider failure's agent ran on
	// (a usage limit, PhaseProviderFailed) or which provider a review's
	// refusal ended on (stage_review.go), "" for any other outcome.
	Provider string `json:",omitempty"`
	Model    string `json:",omitempty"`
	// Cause is the stable category of why a review could not finish (a
	// provider refusal, Vapula's own machinery, or no usable verdict;
	// stage_review.go), so the agent bead and the owner's paging can tell
	// one review failure's cause from another's rather than taking every
	// review_failed alike. "" for every other outcome.
	Cause string `json:",omitempty"`
	// Walk is a journey walk's judged result (stage_walk.go), nil for
	// every other job.
	Walk *intake.WalkResult `json:",omitempty"`
	// Kept says what was kept or lost of the job's unpublished work, as its
	// record stores it (held_work.go); "" when there was nothing to say.
	Kept string `json:",omitempty"`
	// Cleanup removes what the job kept for a restart (its directory,
	// container and grant). The scheduler calls it once the outcome is
	// recorded, so a vapulad stopped before then finds the job's outcome.
	Cleanup func(stored string) `json:"-"`
}

// Scheduler dispatches queued WorkItems asynchronously under unified per-agent
// slot limits and per-file resource locks without ever blocking on verification.
type Scheduler struct {
	OwnerID      string
	Store        *store.Store
	Beads        adapters.BeadsSource
	Executor     WorkExecutor
	AgentSlots   map[string]int
	ResolveSlots func() map[string]int
	// UsageHolds are the agents whose jobs wait for their provider's usage
	// (Server.UsageHolds, vap-dqju.1), read once per tick; nil holds none.
	UsageHolds func() store.UsageHolds
	// PreflightLabel is the label the bead of a job the pre-flight access
	// check refused gets (Server.HandsOnLabel); nil means
	// DefaultPreflightLabel, "" no label.
	PreflightLabel    func() string
	LeaseTTL          time.Duration
	MaxLaunchFailures int
	Now               func() time.Time
	// PRs reads pull requests left for the owner to merge (FollowOwnerPRs).
	PRs adapters.PRReader
	// BeadsDirFor is the beads database enrolled for a repository ("" for
	// none), where the bead a direct job names is closed (named_bead.go).
	BeadsDirFor func(repo string) string
	// settling are the jobs whose end is being stored and cleaned up after:
	// none is claimed meanwhile (settle.go).
	settling sync.Map
	// MaxStarts bounds how often one job is started, whatever queued it again
	// (start_cap.go).
	MaxStarts int
	// MaxInfraRequeues bounds how many times an item is requeued because the
	// model server stayed down; past it, the owner is told.
	// It, LeaseTTL and MaxLaunchFailures use config.DefaultLimits() when zero.
	MaxInfraRequeues int

	// NextAgent names the agent a job goes to when its agent's provider is
	// out of usage, or "" when there is none (Server.FallbackAgent).
	// localOK says the job is safe for the local model (store.SafeForLocal),
	// so the order may end there.
	NextAgent func(agentID string, localOK bool) string
	// HeldReviewAgent names an agent that can run on a frontier provider
	// now, to review PRs the local model wrote (ReviewHeldPRs); "" when
	// none can. nil: held PRs wait for the owner.
	HeldReviewAgent func() string
	// JobLink is the web page address of a job's thread for the owner's
	// page, or "" (Server.JobLink); nil links no job.
	JobLink func(threadID string) string
	// FileAgentFault files a bead for an agent about a job that stopped for
	// Vapula's own trouble, such as a review that could not finish, so the
	// owner is not paged for it (vap-i6ch; Server.FileAgentFault). nil
	// files nothing.
	FileAgentFault FaultFiler
	// SenderOf names the API client that sent a job when a blocked end goes
	// back to it: client (the thread's API client) is still a scoped client,
	// not one acting as the owner (Server.StopSender, vap-wulp). "" or a nil
	// func keeps such stops for agents and the owner.
	SenderOf func(client string) string
	// TellSender tells the sender of a blocked job about its end, best
	// effort: a mail to its standing mailbox when it holds one (Server.
	// TellSender). The sender reads the job through the API either way; nil
	// sends nothing.
	TellSender func(ctx context.Context, sender string, e notify.JobEnd) error
	// ProviderRefused is told the provider of each job its provider refused
	// for a usage limit, so it counts as out for a while (Server.
	// ProviderRefused); nil records nothing.
	ProviderRefused func(provider string)
	// ProviderSignedOut is told the provider of each job its provider
	// refused for its sign-in, so it counts as out until it is signed in
	// again (Server.ProviderSignedOut); nil records nothing.
	ProviderSignedOut func(provider string)
	// ModelRefused is told each model a provider refused on a job, so the
	// fleet runs its medium-tier substitute from then on
	// (ModelSubstitutes.Refused, vap-m8ue); nil records nothing.
	ModelRefused func(provider, model, detail string)
	// WaitsForSignIn reports whether every frontier provider of an agent is
	// out because its sign-in is missing or refused: its jobs wait for the
	// owner to sign in again instead of going to the owner (vap-m8ue).
	WaitsForSignIn func(agentID string) bool
	// WaitsForProviders reports whether every frontier provider of an agent
	// is out of usage or signed out, so its jobs wait queued and start by
	// themselves (Server.WaitsForProviders, vap-i6ch); nil: never.
	WaitsForProviders func(agentID string) bool

	// Stops lets the operator stop a running job by its thread (POST
	// /api/threads/{id}/stop).
	Stops *JobStops

	// Signals pages the owner and posts job outcomes to the feed
	// (vap-yk2y.3); nil sends nothing.
	Signals *notify.Signals

	// forgeOut is, by repository, the forgeWait of jobs queued again for it.
	forgeOut sync.Map

	wg     sync.WaitGroup
	active atomic.Int64
}

// ActiveCount reports how many worker goroutines are currently running.
func (s *Scheduler) ActiveCount() int64 {
	return s.active.Load()
}

// Tick claims up to maxBatch eligible WorkItems and launches each asynchronously.
// Source Dolt beads are claimed ONLY after store slot + resource locks are reserved.
func (s *Scheduler) Tick(ctx context.Context, maxBatch int) (int, error) {
	if maxBatch <= 0 {
		maxBatch = config.DefaultLimits().MaxBatch
	}
	leaseTTL := s.LeaseTTL
	if leaseTTL <= 0 {
		leaseTTL = config.DefaultLimits().LeaseTTL
	}
	nowFn := s.Now
	if nowFn == nil {
		nowFn = time.Now
	}

	slots := s.AgentSlots
	if s.ResolveSlots != nil {
		slots = s.ResolveSlots()
	}

	var holds store.UsageHolds
	if s.UsageHolds != nil {
		holds = s.UsageHolds()
	}
	s.moveUsageHeld(ctx, holds, nowFn())

	launched := 0
	for i := 0; i < maxBatch; i++ {
		item, ok, err := s.Store.ClaimNextWorkItemHolding(ctx, s.OwnerID, slots, holds, leaseTTL, nowFn(), s.skippedBySettling()...)
		if err != nil {
			return launched, err
		}
		if !ok {
			break
		}
		// A job claimed to run again whose PR merged or closed since it was
		// queued, before FollowOwnerPRs saw it, ends instead (vap-l19j).
		if item.PRNumber > 0 && s.settleWaitingPR(ctx, item, store.WorkStateClaimed, nowFn()) {
			continue
		}
		if item.SourceKind == "bead" && s.Beads != nil {
			db := extractDatabase(item.PayloadJSON)
			if err := s.Beads.Claim(ctx, db, item.ExternalID, s.OwnerID); err != nil {
				// Source claim failed (e.g. claimed elsewhere): immediately release store locks.
				s.settleClaimConflict(ctx, item, db, item.ExternalID, err, nowFn())
				continue
			}
		}
		if !s.claimNamedBead(ctx, item, nowFn()) {
			continue
		}
		launched++
		s.launch(ctx, item, leaseTTL, nowFn)
	}
	return launched, nil
}

// launch runs item in the background. A job is never cancelled by vapulad
// stopping: vapulad exits without waiting, the job's agent keeps working in
// its container, and the next vapulad reattaches it (ReattachInterrupted).
func (s *Scheduler) launch(ctx context.Context, item *store.WorkItem, leaseTTL time.Duration, nowFn func() time.Time) {
	s.active.Add(1)
	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		defer s.active.Add(-1)
		s.runAsync(context.WithoutCancel(ctx), item, leaseTTL, nowFn)
	}()
}

// Resumer is an executor whose jobs can outlive a vapulad process.
type Resumer interface {
	// ResumableWorker reports whether item's job is intact (its state and
	// its worker container), and the container's name.
	ResumableWorker(ctx context.Context, item *store.WorkItem) (string, bool)
	// SaveInterrupted saves the work of a job that cannot be resumed and
	// returns what its record says about it.
	SaveInterrupted(ctx context.Context, item *store.WorkItem) string
	// CleanupJobs removes the job directories of every job not in keep.
	CleanupJobs(keep []*store.WorkItem)
}

// ReattachInterrupted runs at startup, before the first Tick. Items the last
// vapulad was running continue where they are when their job is intact; the
// others go back to the queue. It returns the worker containers in use, which
// orphan cleanup must spare.
func (s *Scheduler) ReattachInterrupted(ctx context.Context) ([]string, error) {
	nowFn := s.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	leaseTTL := s.LeaseTTL
	if leaseTTL <= 0 {
		leaseTTL = config.DefaultLimits().LeaseTTL
	}
	items, err := s.Store.ListInterruptedWorkItems(ctx, s.OwnerID)
	if err != nil {
		return nil, err
	}
	res, canResume := s.Executor.(Resumer)
	var keep []*store.WorkItem
	var ids, workers []string
	for i := range items {
		it := &items[i]
		if !canResume {
			continue
		}
		if w, ok := res.ResumableWorker(ctx, it); ok {
			keep, ids, workers = append(keep, it), append(ids, it.ID), append(workers, w)
		} else if note := res.SaveInterrupted(ctx, it); note != "" {
			// Before it is queued again, so the next claim reads what was saved.
			fmt.Printf("vapulad: saved interrupted work item=%s %s\n", it.ID, note)
			_, _ = s.Store.TransitionWorkItem(ctx, it.ID, it.State, it.Phase, it.ErrorKind, note, nowFn())
		}
	}
	if _, err := s.Store.ReconcileInterruptedWorkItems(ctx, s.OwnerID, nowFn(), ids...); err != nil {
		return nil, err
	}
	if canResume {
		res.CleanupJobs(keep)
	}
	for _, it := range keep {
		// Renew the lease first: it may have run out while vapulad was down,
		// and the first Tick would otherwise expire it.
		_ = s.Store.HeartbeatWorkItem(ctx, it.ID, s.OwnerID, leaseTTL, nowFn())
		fmt.Printf("vapulad: reattaching %s (worker %s)\n", it.ID, workerOf(workers, keep, it))
		s.launch(withResume(ctx), it, leaseTTL, nowFn)
	}
	return workers, nil
}

func workerOf(workers []string, keep []*store.WorkItem, it *store.WorkItem) string {
	for i, k := range keep {
		if k == it {
			return workers[i]
		}
	}
	return ""
}

// Wait blocks until all launched worker goroutines have settled.
func (s *Scheduler) Wait() {
	s.wg.Wait()
}

func (s *Scheduler) runAsync(ctx context.Context, item *store.WorkItem, leaseTTL time.Duration, nowFn func() time.Time) {
	_, _ = s.Store.TransitionWorkItem(ctx, item.ID, store.WorkStateRunning, "running", "", "", nowFn())

	hbCtx, hbCancel := context.WithCancel(ctx)
	defer hbCancel()
	go func() {
		interval := leaseTTL / 3
		if interval < 50*time.Millisecond {
			interval = 50 * time.Millisecond
		}
		t := time.NewTicker(interval)
		defer t.Stop()
		for {
			select {
			case <-hbCtx.Done():
				return
			case <-t.C:
				_ = s.Store.HeartbeatWorkItem(hbCtx, item.ID, s.OwnerID, leaseTTL, nowFn())
			}
		}
	}()

	jobCtx, untrack := s.Stops.track(withForgeAwayReport(ctx, s.FileAgentFault), itemThreadID(item))
	outcome, held := s.holdBeforeStart(ctx, item)
	if !held {
		outcome = s.Executor.ExecuteWorkItem(jobCtx, item)
	}
	untrack()
	hbCancel()
	executorState := outcome.FinalState
	if held {
		executorState = "" // no executor ran, so none wrote the thread
	}

	maxLaunch := s.MaxLaunchFailures
	if maxLaunch <= 0 {
		maxLaunch = config.DefaultLimits().MaxLaunchFailures
	}
	isLaunchFailure := outcome.ErrorKind == string(harnesses.OutcomeStartupEnvError) || outcome.Phase == "launch_failed"
	if isLaunchFailure && item.Attempts >= maxLaunch {
		outcome.FinalState = store.WorkStateNeedsOwner
		outcome.Phase = "launch_failed_exhausted"
		if outcome.ErrorDetail == "" {
			outcome.ErrorDetail = fmt.Sprintf("worker launch failed %d consecutive times", item.Attempts)
		} else {
			outcome.ErrorDetail = fmt.Sprintf("launch failed after %d attempts: %s", item.Attempts, outcome.ErrorDetail)
		}
	}

	maxInfra := s.MaxInfraRequeues
	if maxInfra <= 0 {
		maxInfra = config.DefaultLimits().MaxInfraRequeues
	}
	if outcome.Phase == PhaseForgeUnavailable {
		_ = s.Store.UncountStart(ctx, item.ID)
		since, _ := s.forgeOut.LoadOrStore(item.Repo, forgeWait{})
		wait := since.(forgeWait)
		wait.note(withForgeAwayReport(ctx, s.FileAgentFault), errors.New(outcome.ErrorDetail))
		s.forgeOut.Store(item.Repo, wait)
	} else if !held {
		s.forgeOut.Delete(item.Repo)
	}

	if outcome.Phase == "model_unavailable" {
		// Counted apart from item.Attempts, which also counts restart requeues.
		n, err := s.Store.BumpInfraAttempts(ctx, item.ID)
		if err == nil && n >= maxInfra {
			outcome.FinalState = store.WorkStateNeedsOwner
			outcome.Phase = "model_unavailable_exhausted"
			outcome.ErrorDetail = fmt.Sprintf("model server kept failing across %d attempts: %s", n, outcome.ErrorDetail)
		}
	}

	if outcome.Phase == PhaseModelDegenerate && item.SourceKind != "bead" {
		s.moveOffDegenerateModel(ctx, item, &outcome, nowFn())
	}

	if outcome.Phase == PhaseBrokerRefused {
		n, err := s.Store.BumpInfraAttempts(ctx, item.ID)
		if err == nil && n >= maxInfra {
			outcome.FinalState = store.WorkStateNeedsOwner
			outcome.Phase = PhaseBrokerRefused + "_exhausted"
			outcome.ErrorDetail = fmt.Sprintf("the credential broker kept refusing across %d attempts: %s", n, outcome.ErrorDetail)
		}
	}

	if outcome.Phase == PhaseNoFrontier {
		s.waitForFrontier(ctx, item, &outcome, nowFn())
	}
	if outcome.ErrorKind == string(harnesses.OutcomeUsageLimit) && outcome.Provider != "" && s.ProviderRefused != nil {
		s.ProviderRefused(outcome.Provider)
	}
	if outcome.Phase == PhaseUsageLimit || outcome.Phase == PhaseProviderFailed {
		s.recordProviderFailure(ctx, item, &outcome, nowFn())
		s.fallBack(ctx, item, &outcome, nowFn())
	}
	if outcome.Phase == PhaseUsageHandover {
		// Not a refusal: the provider stays in for other jobs and is not
		// recorded against this one; the claim's usage gate keeps the job
		// off it (usage_handover.go).
		s.fallBack(ctx, item, &outcome, nowFn())
	}

	s.retryOrStepUp(ctx, item, &outcome, nowFn())

	if outcome.PRNumber > 0 {
		_ = s.Store.SetWorkItemPR(ctx, item.ID, outcome.PRNumber, outcome.PRURL, nowFn())
	}
	if outcome.FinalState == store.WorkStateDone && outcome.Phase == "merged" {
		s.settleNamedBead(ctx, item, true, outcome.PRNumber, outcome.PRURL)
	}
	// What is done about the end follows the state that will be stored.
	if stored := s.asStored(ctx, item, outcome); namedBeadEnded(stored) {
		s.releaseNamedBead(ctx, item, stored)
	}
	if outcome.Phase == PhasePreflightDenied {
		// The job was refused before its worker started: the bead it stands
		// for is labelled for the hands-on route and carries the missing access.
		// A labelled bead is work for a session with that access, so the job
		// is held and its bead released for that session, not left with the
		// owner (vap-9m7t).
		if s.markPreflightRefused(ctx, item, outcome, nowFn()) {
			outcome.FinalState = store.WorkStateHeld
			outcome.ErrorDetail += " The bead is labelled " + s.preflightLabel() + " for a session that has this access."
		}
	}
	stored := s.asStored(ctx, item, outcome)
	s.recordBeadOutcome(ctx, item, stored, nowFn)

	s.alertGaveUp(ctx, item, stored, nowFn())
	s.signalEnd(ctx, item, stored)
	s.settleWalk(ctx, item, stored)

	s.settle(ctx, item, outcome, executorState, nowFn())
}

// recordBeadOutcome records how a bead job ended on the bead itself: closed
// when merged, released when it goes back to the queue or fails, and always
// carrying the failure reason as a note. The owner reads Beads first, so this
// is where the outcome has to show up, not only in vapulad's state.
func (s *Scheduler) recordBeadOutcome(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome, nowFn func() time.Time) {
	if item.SourceKind != "bead" || s.Beads == nil {
		return
	}
	db := extractDatabase(item.PayloadJSON)
	switch {
	case outcome.FinalState == store.WorkStateDone && outcome.Phase == store.PhasePROpened:
		// The owner merges this PR: the bead stays claimed until then, and
		// FollowOwnerPRs closes or releases it.
		if noter, ok := s.Beads.(adapters.BeadNoter); ok {
			_ = noter.Note(ctx, db, item.ExternalID, fmt.Sprintf("PR #%d (%s) is open for the owner to merge; the bead closes when it is merged.", outcome.PRNumber, outcome.PRURL))
		}
	case outcome.FinalState == store.WorkStateDone:
		reason := "Merged"
		if outcome.PRNumber > 0 && outcome.PRURL != "" {
			reason = fmt.Sprintf("Merged in PR #%d (%s)", outcome.PRNumber, outcome.PRURL)
		} else if outcome.PRNumber > 0 {
			reason = fmt.Sprintf("Merged in PR #%d", outcome.PRNumber)
		}
		if cerr := s.Beads.Close(ctx, db, item.ExternalID, reason); cerr != nil {
			fmt.Printf("vapulad bead close failed bead=%s db=%s err=%v\n", item.ExternalID, db, cerr)
		}
	case outcome.FinalState == store.WorkStateQueued, outcome.FinalState == store.WorkStateHeld,
		outcome.FinalState == store.WorkStateFailed, outcome.FinalState == store.WorkStateNeedsOwner:
		_ = s.Beads.Release(ctx, db, item.ExternalID)
	}
	if note := failureNote(outcome, nowFn()); note != "" {
		if noter, ok := s.Beads.(adapters.BeadNoter); ok {
			if nerr := noter.Note(ctx, db, item.ExternalID, note); nerr != nil {
				fmt.Printf("vapulad bead note failed bead=%s db=%s err=%v\n", item.ExternalID, db, nerr)
			}
		}
	}
}

// failureNote is the bead note recorded when a work item stops without
// finishing, so the reason (for example running out of memory) is on the bead
// itself and not only in vapulad's state.
func failureNote(outcome ExecutionOutcome, now time.Time) string {
	if outcome.FinalState != store.WorkStateFailed && outcome.FinalState != store.WorkStateNeedsOwner {
		return ""
	}
	detail := outcome.ErrorDetail
	if len(detail) > 600 {
		detail = detail[:600] + "…"
	}
	reason := outcome.Phase
	if outcome.ErrorKind != "" {
		reason += " (" + outcome.ErrorKind + ")"
	}
	if outcome.ErrorKind == string(harnesses.OutcomeOOM) {
		reason = "worker ran out of memory (oom); handed back, not counted as a model failure"
	}
	note := fmt.Sprintf("%s Vapula: %s", now.UTC().Format("2006-01-02 15:04 UTC"), reason)
	if detail != "" {
		note += ": " + detail
	}
	if outcome.Kept != "" {
		note += " " + outcome.Kept
	}
	return note
}

func extractDatabase(payloadJSON string) string {
	var m map[string]any
	if err := json.Unmarshal([]byte(payloadJSON), &m); err != nil {
		return ""
	}
	db, _ := m["database"].(string)
	return db
}

// settleClaimConflict ends a job whose source bead could not be claimed
// (vap-kr0t). A bead already closed elsewhere leaves nothing to do, so the
// job stops on its own. Otherwise someone else holds the bead: the item is
// held, which is never retried on its own, and the job goes to the owner, so
// it does not show "queued" forever.
func (s *Scheduler) settleClaimConflict(ctx context.Context, item *store.WorkItem, db, bead string, claimErr error, now time.Time) {
	threadID := itemThreadID(item)
	if r, ok := s.Beads.(adapters.BeadReader); ok {
		if b, err := r.Get(ctx, db, bead); err == nil && strings.EqualFold(b.Status, "closed") {
			_, _ = s.Store.TransitionWorkItem(ctx, item.ID, store.WorkStateDone, "bead-closed", "", "", now, store.ThreadEnd{ID: threadID, State: "stopped",
				Reason: "Bead " + bead + " was closed outside Vapula before this job started, so there was nothing left to do.", PRNumber: item.PRNumber, PRURL: item.PRURL})
			return
		}
	}
	_, _ = s.Store.TransitionWorkItem(ctx, item.ID, store.WorkStateHeld, "claim-conflict", "claim_conflict", claimErr.Error(), now, store.ThreadEnd{ID: threadID, State: store.WorkStateNeedsOwner,
		Reason: "Vapula could not claim bead " + bead + ", so the job did not start: " + claimErr.Error(), PRNumber: item.PRNumber, PRURL: item.PRURL})
}
