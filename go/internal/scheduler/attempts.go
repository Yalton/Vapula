package scheduler

import (
	"context"
	"strings"
	"time"

	"vapula.dev/vapula/internal/store"
)

// A job's agent run is recorded in vap_attempts (vap-dqju.11), so the job
// page can show the model it runs on and, while its work is checked or
// published, how far that got.

// attemptStages maps a job stage to the stage the job page reads: "" while
// an agent works, "launched" while the work is checked, "pushed" while the
// PR is opened or merged.
var attemptStages = map[string]string{
	stageAgent: "", stageCIRepair: "", stageReview: "",
	stageAgentDone: "launched", stageVerify: "launched",
	stagePublish: "pushed",
}

// startAttempt records the job's run once; a restart keeps the run it
// recorded (jobState.AttemptID).
func (g GitPipelineExecutor) startAttempt(ctx context.Context, item *store.WorkItem, js *jobState, dir string) {
	if g.Store == nil || js.AttemptID != 0 {
		return
	}
	// A Review again run records the PR's writer (review_again.go), so the
	// next one finds the writer again.
	provider, model := js.writer()
	id, err := g.Store.StartAttempt(ctx, store.Attempt{
		ThreadID: js.ThreadID, WorkItemID: item.ID, Agent: item.AgentID,
		Runtime: js.Runtime, Provider: provider, Model: model,
	}, time.Now())
	if err != nil {
		return
	}
	js.AttemptID = id
	_ = js.save(dir)
}

func (g GitPipelineExecutor) attemptStage(ctx context.Context, js *jobState, vs *verifySession, stage string) {
	shown, ok := attemptStages[stage]
	if g.Store == nil || js.AttemptID == 0 || !ok {
		return
	}
	command := ""
	if shown == "launched" {
		if vs.pending != nil {
			command = shownCommand(vs.pending.Command)
		} else {
			command = shownCommand(vs.command())
		}
	}
	_ = g.Store.SetAttemptStage(ctx, js.AttemptID, shown, command)
}

func (g GitPipelineExecutor) finishAttempt(ctx context.Context, js *jobState, out ExecutionOutcome) {
	if g.Store == nil || js.AttemptID == 0 {
		return
	}
	end := store.AttemptEnd{Status: out.FinalState, Phase: out.Phase, Detail: out.ErrorDetail}
	if js.AgentResult != nil {
		end.Outcome = string(js.AgentResult.Outcome)
	}
	_ = g.Store.FinishAttempt(ctx, js.AttemptID, end, time.Now())
}

// shownCommand is a verify command as the owner wrote it: a shell script
// without its "sh -c" wrapper.
func shownCommand(argv []string) string {
	if len(argv) == 3 && (argv[0] == "sh" || argv[0] == "bash") && argv[1] == "-c" {
		return argv[2]
	}
	return strings.Join(argv, " ")
}
