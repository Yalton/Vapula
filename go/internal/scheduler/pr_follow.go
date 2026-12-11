package scheduler

import (
	"context"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// Phases a pr_opened work item moves to once its pull request is settled.
const (
	phasePRMerged = "pr_merged"
	phasePRClosed = "pr_closed"
)

// FollowOwnerPRs settles the beads of jobs that left a pull request for the
// owner to merge. A merged PR closes its bead; a PR closed without merging
// hands the bead back marked needs-owner, so the fleet does not redo work the
// owner turned down. An open PR, or one that cannot be read, is left for the
// next pass.
func (s *Scheduler) FollowOwnerPRs(ctx context.Context) (settled int, err error) {
	if s.PRs == nil || s.Beads == nil {
		return 0, nil
	}
	nowFn := s.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	items, err := s.Store.ListAwaitingOwnerMerge(ctx)
	if err != nil {
		return 0, err
	}
	for i := range items {
		item := &items[i]
		number, url := item.PRNumber, item.PRURL
		if number == 0 {
			// Items finished before the work item carried its PR: the thread has it.
			if threadID := itemThreadID(item); threadID != "" {
				if th, terr := s.Store.GetThread(ctx, threadID); terr == nil && th != nil {
					number, url = th.PRNumber, th.PRURL
				}
			}
			if number == 0 {
				continue
			}
			_ = s.Store.SetWorkItemPR(ctx, item.ID, number, url, nowFn())
		}
		target, terr := adapters.ParseRepoTarget(item.Repo, "", "", "")
		if terr != nil {
			fmt.Printf("vapulad: owner PR check failed item=%s repo=%s err=%v\n", item.ID, item.Repo, terr)
			continue
		}
		pr, perr := s.PRs.GetPR(ctx, target.ForgeOwner(), target.Name, number)
		if perr != nil {
			fmt.Printf("vapulad: owner PR check failed item=%s pr=%d err=%v\n", item.ID, number, perr)
			continue
		}
		db := extractDatabase(item.PayloadJSON)
		switch {
		case pr.Merged:
			if cerr := s.Beads.Close(ctx, db, item.ExternalID, fmt.Sprintf("Merged in PR #%d (%s)", number, url)); cerr != nil {
				fmt.Printf("vapulad bead close failed bead=%s db=%s err=%v\n", item.ExternalID, db, cerr)
				continue
			}
			_ = s.Store.TransitionWorkItem(ctx, item.ID, store.WorkStateDone, phasePRMerged, "", "", nowFn())
		case strings.EqualFold(pr.State, "closed"):
			if lab, ok := s.Beads.(adapters.BeadLabeler); ok {
				_ = lab.AddLabel(ctx, db, item.ExternalID, "needs-owner")
			}
			if noter, ok := s.Beads.(adapters.BeadNoter); ok {
				_ = noter.Note(ctx, db, item.ExternalID, fmt.Sprintf("PR #%d (%s) was closed without merging; handed back for the owner (label needs-owner).", number, url))
			}
			if rerr := s.Beads.Release(ctx, db, item.ExternalID); rerr != nil {
				continue
			}
			_ = s.Store.TransitionWorkItem(ctx, item.ID, store.WorkStateDone, phasePRClosed, "", "", nowFn())
		default:
			continue
		}
		settled++
	}
	return settled, nil
}
