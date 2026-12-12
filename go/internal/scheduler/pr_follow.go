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
		direct := item.SourceKind == "direct"
		if direct && (namedBead(item) == "" || s.BeadsDirFor == nil) {
			continue // a direct job with no bead to settle
		}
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
		if direct {
			if !s.settleDirectPR(ctx, item, pr, number, url, nowFn()) {
				continue
			}
			settled++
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
			s.reportRedOwnerPR(ctx, item, db, target, pr, nowFn())
			continue
		}
		settled++
	}
	return settled, nil
}

// errKindOwnerPRRed marks an item whose PR, waiting for the owner, has red
// CI; its error detail is the red head commit, so each one is reported once.
const errKindOwnerPRRed = "owner_pr_ci_red"

// ciStatusReader is the CI part of a forge.
type ciStatusReader interface {
	GetCIStatus(ctx context.Context, owner, repo, sha string) (adapters.CIState, error)
}

// reportRedOwnerPR tells the owner when a PR handed over green turns red
// later, for example when CI re-runs after the base branch moved: a bead
// note with the failing lines and the label needs-owner, once per head
// commit (vap-ygek.25).
func (s *Scheduler) reportRedOwnerPR(ctx context.Context, item *store.WorkItem, db string, target adapters.RepoTarget, pr adapters.PullRequest, now time.Time) {
	ci, ok := s.PRs.(ciStatusReader)
	if !ok || pr.HeadSHA == "" || (item.ErrorKind == errKindOwnerPRRed && item.ErrorDetail == pr.HeadSHA) {
		return
	}
	state, err := ci.GetCIStatus(ctx, target.ForgeOwner(), target.Name, pr.HeadSHA)
	if err != nil || state != adapters.CIFailure {
		return
	}
	number := item.PRNumber
	if number == 0 {
		number = pr.Number
	}
	text := fmt.Sprintf("CI on PR #%d (%s) is now failing at %s, after it was handed over. %s",
		number, item.PRURL, shortSHA(pr.HeadSHA), ciFailureTextFrom(ctx, s.PRs, target.ForgeOwner(), target.Name, pr.HeadSHA))
	if noter, ok := s.Beads.(adapters.BeadNoter); ok {
		if err := noter.Note(ctx, db, item.ExternalID, text); err != nil {
			fmt.Printf("vapulad: red owner PR note failed bead=%s err=%v\n", item.ExternalID, err)
			return
		}
	}
	if lab, ok := s.Beads.(adapters.BeadLabeler); ok {
		_ = lab.AddLabel(ctx, db, item.ExternalID, "needs-owner")
	}
	_ = s.Store.TransitionWorkItem(ctx, item.ID, store.WorkStateDone, store.PhasePROpened, errKindOwnerPRRed, pr.HeadSHA, now)
	fmt.Printf("vapulad: owner PR #%d of %s is red at %s; bead noted\n", number, item.ExternalID, shortSHA(pr.HeadSHA))
}

func shortSHA(sha string) string {
	if len(sha) > 12 {
		return sha[:12]
	}
	return sha
}

// settleDirectPR settles the bead a direct job names once its PR is merged
// or closed, and reports whether the PR was settled. An open PR is left for
// the next pass.
func (s *Scheduler) settleDirectPR(ctx context.Context, item *store.WorkItem, pr adapters.PullRequest, number int, url string, now time.Time) bool {
	switch {
	case pr.Merged:
		if !s.settleNamedBead(ctx, item, true, number, url) {
			return false
		}
		_ = s.Store.TransitionWorkItem(ctx, item.ID, store.WorkStateDone, phasePRMerged, "", "", now)
	case strings.EqualFold(pr.State, "closed"):
		if !s.settleNamedBead(ctx, item, false, number, url) {
			return false
		}
		_ = s.Store.TransitionWorkItem(ctx, item.ID, store.WorkStateDone, phasePRClosed, "", "", now)
	default:
		return false
	}
	return true
}
