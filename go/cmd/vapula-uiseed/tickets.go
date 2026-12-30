package main

import (
	"context"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/store"
)

// A bead ticket as the scheduler makes it (ensureBeadThread): kind ticket,
// id from store.BeadThreadID, title "<bead>: <title>", the prompt as its
// instruction and, for a run that started, a fleet.prompt kickoff event
// (recordPromptEvent).
type ticket struct {
	bead, title, state, prompt string
	events                     []map[string]any
}

var longPrompt = "Work on bead lab-9 in " + repo + ": Add Public Holidays capability\n" +
	func() string {
		var b strings.Builder
		for n := 1; n <= 24; n++ {
			fmt.Fprintf(&b, "%d. seeded fleet instruction %d\n", n, n)
		}
		return b.String()
	}() + "Report when done.\nprompt-final-line"

var tickets = []ticket{
	{bead: "lab-7", title: "Seeded ticket", state: "done", prompt: "Seeded ticket"},
	// Running, with no work item, so the scheduler leaves it running.
	{bead: "lab-8", title: "Live usage ticket", state: "running", prompt: "Live usage ticket", events: []map[string]any{
		// A check-in line Vapula writes on a running job (vap-bzdl).
		{"id": "checkin-lab-8-1", "type": "fleet.checkin", "text": "Check-in: in the last 30 min the agent ran 12 commands, edited 5 files and read 3 files; last action 2 min ago."}}},
	{bead: "lab-9", title: "Add Public Holidays capability", state: "done", prompt: longPrompt,
		events: []map[string]any{{"id": "prompted-token", "source": "agent", "type": "token",
			"messageId": "turn-1", "partId": "p1", "content": "I'll start by exploring the workspace."}}},
	{bead: "lab-10", title: "Short prompt ticket", state: "done", prompt: "Fix the typo in README.md, then run the tests."},
	// Deleted by its own spec, so it must not be one another spec opens.
	{bead: "lab-11", title: "Deletable finished ticket", state: "done", prompt: "Deletable finished ticket"},
}

// seedTickets: bead tickets for the ticket, prompt and delete specs.
func seedTickets(ctx context.Context, st *store.Store) error {
	for i, tk := range tickets {
		id := store.BeadThreadID(tk.bead)
		started := at.Add(-time.Duration(len(tickets)-i) * time.Hour)
		if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "ticket", Contact: "local", Repo: repo,
			Title: tk.bead + ": " + tk.title, Instruction: tk.prompt, State: tk.state,
			CreatedAt: started.Format(time.RFC3339), UpdatedAt: started.Add(30 * time.Minute).Format(time.RFC3339)}); err != nil {
			return err
		}
		kickoff := map[string]any{"id": "prompt-" + tk.bead + "-a1", "type": "fleet.prompt", "text": tk.prompt,
			"timestamp": started.Format(time.RFC3339)}
		if err := addEvents(ctx, st, id, append([]map[string]any{kickoff}, tk.events...)...); err != nil {
			return err
		}
	}
	return seedStagedTicket(ctx, st)
}

// seedStagedTicket: a bead run three times, which stays one ticket thread
// whose runs the job page lists (vap-ukce, ticket-stages.spec). Its first
// run on Forge failed its checks and ran again on Forge, which gave up;
// the step up to Clio finished it.
func seedStagedTicket(ctx context.Context, st *store.Store) error {
	id := store.BeadThreadID("lab-21")
	started := at.Add(-12 * time.Hour)
	if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "ticket", Contact: "claude", Repo: repo,
		Title: "lab-21: Staged ticket", Instruction: "Staged ticket", State: "done",
		CreatedAt: started.Format(time.RFC3339), UpdatedAt: started.Add(3 * time.Hour).Format(time.RFC3339)}); err != nil {
		return err
	}
	runs := []struct{ agent, provider, model, status, detail string }{
		{"local", "local", "test-local-model", "queued", "verify failed: 2 tests fail"},
		{"local", "local", "test-local-model", "failed", "verify failed again"},
		{"claude", "claude", "opus", "done", ""},
	}
	for i, r := range runs {
		begin := started.Add(time.Duration(i) * time.Hour)
		aid, err := st.StartAttempt(ctx, store.Attempt{ThreadID: id, WorkItemID: "bead:" + repo + ":lab-21",
			Agent: r.agent, Runtime: "opencode", Provider: r.provider, Model: r.model}, begin)
		if err != nil {
			return err
		}
		if err := st.FinishAttempt(ctx, aid, store.AttemptEnd{Status: r.status, Detail: r.detail}, begin.Add(40*time.Minute)); err != nil {
			return err
		}
	}
	return addEvents(ctx, st, id, map[string]any{"id": "prompt-lab-21-a1", "type": "fleet.prompt", "text": "Staged ticket",
		"timestamp": started.Format(time.RFC3339)})
}
