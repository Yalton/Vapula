package scheduler

import (
	"context"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/ownertext"
	"vapula.dev/vapula/internal/store"
)

// What the scheduler adds to a report stays ahead of the kept-work sentence.
func TestTheDegenerateModelSentenceStaysInTheReport(t *testing.T) {
	out := ExecutionOutcome{ErrorDetail: "repeated itself " + ownertext.KeptMarker + " kept in x."}
	(&Scheduler{}).moveOffDegenerateModel(context.Background(), &store.WorkItem{AgentID: "a"}, &out, time.Now())
	if !strings.HasSuffix(out.ErrorDetail, "not run again on this model "+ownertext.KeptMarker+" kept in x.") {
		t.Fatalf("record %q", out.ErrorDetail)
	}
}
