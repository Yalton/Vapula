package scheduler

import (
	"context"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/store"
)

// alertGaveUp lists an alert for the owner when a job was given up for a
// fault outside the work itself: its worker never launched, or the forge,
// the model server or the credential broker kept failing (the "_exhausted"
// phases). The alert names the job's repo and thread, so the alerts panel
// opens the job (vap-wmv6); the Python controller alerted on launch
// failures the same way.
func (s *Scheduler) alertGaveUp(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome, now time.Time) {
	if outcome.FinalState != store.WorkStateNeedsOwner || !strings.HasSuffix(outcome.Phase, "_exhausted") {
		return
	}
	what := item.ExternalID
	if what == "" {
		what = item.ID
	}
	msg := fmt.Sprintf("%s %s: %s", item.Repo, what, outcome.ErrorDetail)
	if err := s.Store.RecordJobAlert(ctx, msg, item.Repo, itemThreadID(item), now); err != nil {
		fmt.Printf("vapulad alert failed item=%s err=%v\n", item.ID, err)
	}
}
