// Command vapula-uiseed fills a fresh store with the threads, events and
// records the web UI's Playwright specs read
// (controller/vapula-ui/scripts/playwright-backend.py runs it). Test only: it
// writes through the store package, so a schema change breaks its build
// instead of the specs.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"time"

	"vapula.dev/vapula/internal/store"
)

const repo = "acme/agent-integration-lab"

var at = time.Date(2026, 10, 1, 10, 0, 0, 0, time.UTC)

func main() {
	if len(os.Args) != 2 {
		fmt.Fprintln(os.Stderr, "usage: vapula-uiseed DB")
		os.Exit(2)
	}
	st, err := store.Open(os.Args[1])
	if err != nil {
		fmt.Fprintln(os.Stderr, "vapula-uiseed:", err)
		os.Exit(1)
	}
	defer st.Close()
	if err := seed(context.Background(), st); err != nil {
		fmt.Fprintln(os.Stderr, "vapula-uiseed:", err)
		os.Exit(1)
	}
}

func seed(ctx context.Context, st *store.Store) error {
	for _, step := range []func(context.Context, *store.Store) error{seedTrackRecord, seedDirectThread, seedAPIJob, seedBlockedJob, seedRoutedJobs, seedReviewFailedJob, seedCreatedRepo, seedTickets, seedSubagent, seedAlerts} {
		if err := step(ctx, st); err != nil {
			return err
		}
	}
	return nil
}

// seedTrackRecord: two settled fleet pull requests and one still open.
func seedTrackRecord(ctx context.Context, st *store.Store) error {
	for _, p := range []store.FleetPull{
		{Repo: repo, Number: 101, Source: "vapula-direct", Tier: "local", Model: "seed-local-model", Risk: "low",
			LinesChanged: 24, Evidence: true, FleetSHA: "seed"},
		{Repo: repo, Number: 102, Source: "vapula-direct", Tier: "frontier", Model: "seed-frontier-model", Risk: "high",
			LinesChanged: 24, FleetSHA: "seed"},
		{Repo: repo, Number: 103, Source: "vapula-direct", FleetSHA: "seed"},
	} {
		if err := st.NoteFleetPull(ctx, p, at); err != nil {
			return err
		}
	}
	merge := int64(45 * 60)
	for number, outcome := range map[int]string{101: "merged_unchanged", 102: "merged_owner_commits"} {
		if _, err := st.SettleFleetPull(ctx, repo, number, outcome, &merge, at.Add(45*time.Minute)); err != nil {
			return err
		}
	}
	return nil
}

func text(t string) []map[string]any { return []map[string]any{{"type": "text", "text": t}} }

func message(source, t string) map[string]any {
	role := "assistant"
	if source == "user" {
		role = "user"
	}
	return map[string]any{"source": source, "kind": "MessageEvent",
		"llm_message": map[string]any{"role": role, "content": text(t)}, "activated_skills": []any{}, "extended_content": []any{}}
}

func addEvents(ctx context.Context, st *store.Store, thread string, events ...map[string]any) error {
	for i, ev := range events {
		id, _ := ev["id"].(string)
		if id == "" {
			id = fmt.Sprintf("%s-ev-%d", thread, i)
			ev["id"] = id
		}
		if _, ok := ev["timestamp"]; !ok {
			ev["timestamp"] = at.Add(time.Duration(i+1) * time.Second).Format(time.RFC3339)
		}
		body, err := json.Marshal(ev)
		if err != nil {
			return err
		}
		if _, err := st.AddEvent(ctx, store.ThreadEvent{ThreadID: thread, EventID: id, BodyJSON: string(body),
			CreatedAt: ev["timestamp"].(string)}); err != nil {
			return err
		}
	}
	return nil
}

func with(ev map[string]any, kv ...any) map[string]any {
	for i := 0; i+1 < len(kv); i += 2 {
		ev[kv[i].(string)] = kv[i+1]
	}
	return ev
}

// seedDirectThread: a stalled direct thread whose events cover every renderer.
func seedDirectThread(ctx context.Context, st *store.Store) error {
	const id = "d-seeded"
	if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "direct", Contact: "local", Repo: repo,
		Title: "Seeded direct task", Instruction: "Seeded direct task", State: "stalled", Reason: "seeded stall reason",
		CreatedAt: at.Format(time.RFC3339), UpdatedAt: at.Format(time.RFC3339)}); err != nil {
		return err
	}
	if err := addEvents(ctx, st, id,
		with(message("agent", "seeded-agent-text"), "id", "ev-msg"),
		map[string]any{"id": "ev-act", "source": "agent", "kind": "ActionEvent", "thought": text("run it"),
			"thinking_blocks": []any{}, "tool_name": "terminal", "tool_call_id": "call-1",
			"action": map[string]any{"kind": "TerminalAction", "command": "echo seeded-command", "is_input": false},
			"tool_call": map[string]any{"id": "call-1", "name": "terminal",
				"arguments": `{"command": "echo seeded-command"}`, "origin": "completion"},
			"llm_response_id": "resp-1", "security_risk": "LOW"},
		map[string]any{"id": "ev-obs", "source": "environment", "kind": "ObservationEvent", "tool_name": "terminal",
			"tool_call_id": "call-1", "action_id": "ev-act",
			"observation": map[string]any{"kind": "TerminalObservation", "content": text("seeded-output"),
				"command": "echo seeded-command", "exit_code": 0, "is_error": false, "timeout": false, "metadata": map[string]any{}}},
		map[string]any{"id": "ev-fallback", "source": "agent", "kind": "ActionEvent", "thought": []any{},
			"thinking_blocks": []any{}, "tool_name": "finish", "tool_call_id": "call-fallback",
			"action": map[string]any{"kind": "FinishAction", "message": "Warning: Falling back from WebSockets to HTTPS transport. " +
				"unexpected status 403 Forbidden: protocol upgrade not allowed, " +
				"url: ws://broker.invalid:8790/v1/responses\n\nPlanner finished safely."},
			"tool_call":       map[string]any{"id": "call-fallback", "name": "finish", "arguments": "{}", "origin": "completion"},
			"llm_response_id": "resp-fallback", "security_risk": "LOW"},
		map[string]any{"id": "ev-opencode-error", "source": "agent", "type": "error", "error": "seeded-opencode-error"},
		map[string]any{"id": "ev-agent-error", "source": "agent", "kind": "AgentErrorEvent", "error": "seeded-agent-error"},
		map[string]any{"id": "ev-stream", "source": "agent", "kind": "StreamingDeltaEvent", "content": "seeded-streaming-text"},
		map[string]any{"id": "ev-rich", "source": "agent", "kind": "MessageEvent", "activated_skills": []any{},
			"extended_content": []any{}, "llm_message": map[string]any{"role": "assistant", "content": []any{
				map[string]any{"type": "text", "text": "seeded-image-caption"},
				map[string]any{"type": "image", "image_urls": []string{"data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lAAAAABJRU5ErkJggg=="}},
			}}},
		with(message("user", "seeded-user-event"), "id", "ev-user"),
		// The owner's delivered message, then the agent's echo of it.
		with(message("user", "seeded-delivered-message"), "id", "owner-seeded", "delivery", "delivered"),
		with(message("user", "seeded-delivered-message"), "id", "ev-echo"),
	); err != nil {
		return err
	}
	// Parked for the owner, so a message to it queues as a follow-up and the
	// scheduler does not start it.
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:" + id, SourceKind: "direct", Repo: repo,
		ExternalID: id, AgentID: "local", PayloadJSON: `{"thread_id":"d-seeded","instruction":"Seeded direct task"}`}, at); err != nil {
		return err
	}
	_, err := st.TransitionWorkItem(ctx, "direct:"+id, store.WorkStateNeedsOwner, "seeded", "seeded", "seeded stall reason", at)
	return err
}

// seedAPIJob: a job an API client submitted; stalled so the engine leaves it alone.
func seedAPIJob(ctx context.Context, st *store.Store) error {
	return st.CreateThread(ctx, store.Thread{ID: "d-seeded-api", Kind: "direct", Contact: "local", Repo: repo,
		Title: "Seeded API job", Instruction: "Seeded API job", State: "stalled", Reason: "seeded api stall",
		Client: "cibot", CreatedAt: at.Format(time.RFC3339), UpdatedAt: at.Format(time.RFC3339)})
}

// seedBlockedJob: a direct job whose worker changed nothing and left no pull
// request ends blocked with the worker's answer, not done (CIT-215). The job
// page shows the state and the reason, and offers Retry.
func seedBlockedJob(ctx context.Context, st *store.Store) error {
	const id = "d-seeded-blocked"
	const reason = "No change made: the seeded answer says no change is needed."
	if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "direct", Contact: "local", Repo: repo,
		Title: "Seeded blocked task", Instruction: "Seeded blocked task", State: store.WorkStateBlocked, Reason: reason,
		CreatedAt: at.Format(time.RFC3339), UpdatedAt: at.Format(time.RFC3339)}); err != nil {
		return err
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:" + id, SourceKind: "direct", Repo: repo,
		ExternalID: id, AgentID: "local", PayloadJSON: `{"thread_id":"` + id + `","instruction":"Seeded blocked task"}`}, at); err != nil {
		return err
	}
	_, err := st.TransitionWorkItem(ctx, "direct:"+id, store.WorkStateBlocked, "no_change_needed", "", reason, at)
	return err
}

// seedRoutedJobs: two blocked jobs whose stops went elsewhere than the
// owner's Inbox (vap-wulp): one missing a token went to an agent, one an API
// client sent went back to it. Their pages say where; the Inbox lists neither.
func seedRoutedJobs(ctx context.Context, st *store.Store) error {
	for _, j := range []struct{ id, title, client, reason, route, lacking string }{
		{"d-seeded-to-agent", "Seeded job missing a token", "", "No change made: blocked, there is no token for the package registry (401).", "agent", "a token or login"},
		{"d-seeded-to-sender", "Seeded job from an API client", "cibot", "No change made: the leg is blocked on the next one; a status report is on its beads.", "sender", ""},
	} {
		if err := st.CreateThread(ctx, store.Thread{ID: j.id, Kind: "direct", Contact: "local", Repo: repo, Title: j.title,
			Instruction: j.title, State: store.WorkStateBlocked, Reason: j.reason, Client: j.client,
			CreatedAt: at.Format(time.RFC3339), UpdatedAt: at.Format(time.RFC3339)}); err != nil {
			return err
		}
		if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:" + j.id, SourceKind: "direct", Repo: repo,
			ExternalID: j.id, AgentID: "local", PayloadJSON: `{"thread_id":"` + j.id + `","instruction":"` + j.title + `"}`}, at); err != nil {
			return err
		}
		if _, err := st.TransitionWorkItem(ctx, "direct:"+j.id, store.WorkStateBlocked, "no_change_needed", "", j.reason, at); err != nil {
			return err
		}
		if err := st.SetThreadStopRoute(ctx, j.id, store.ThreadStopRoute{Route: j.route, Target: j.client, Lacking: j.lacking,
			State: store.WorkStateBlocked}, at); err != nil {
			return err
		}
	}
	return nil
}

// seedReviewFailedJob: a job whose pull request is open but whose review
// did not finish, so the job waits for the owner. Its page offers Review
// again beside Retry (vap-iu4c).
func seedReviewFailedJob(ctx context.Context, st *store.Store) error {
	const id = "d-seeded-review"
	const reason = "The reviewer did not finish, so the pull request is not merged unreviewed."
	const prURL = "https://forge.invalid/acme/agent-integration-lab/pulls/7"
	if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "direct", Contact: "local", Repo: repo,
		Title: "Seeded review task", Instruction: "Seeded review task", State: "pr", Reason: reason,
		PRNumber: 7, PRURL: prURL, CreatedAt: at.Format(time.RFC3339), UpdatedAt: at.Format(time.RFC3339)}); err != nil {
		return err
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:" + id, SourceKind: "direct", Repo: repo,
		ExternalID: id, AgentID: "local", PayloadJSON: `{"thread_id":"` + id + `","instruction":"Seeded review task"}`}, at); err != nil {
		return err
	}
	if err := st.SetWorkItemPR(ctx, "direct:"+id, 7, prURL, at); err != nil {
		return err
	}
	_, err := st.TransitionWorkItem(ctx, "direct:"+id, store.WorkStateNeedsOwner, "review_failed", "review_failed", reason, at)
	return err
}

// seedCreatedRepo: a merged job that created its own repository, which the
// job page links by its final name.
func seedCreatedRepo(ctx context.Context, st *store.Store) error {
	const id = "d-seeded-created"
	if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "direct", Contact: "local", Repo: "fleet/kindling-dating-app",
		Title: "Seeded created repository", Instruction: "Seeded created repository", State: "merged",
		CreatedAt: at.Format(time.RFC3339), UpdatedAt: at.Format(time.RFC3339)}); err != nil {
		return err
	}
	return st.MarkRepoCreated(ctx, id, "fleet/kindling-dating-app")
}

// seedAlerts: controller alerts, one about the lab-7 ticket, which the UI
// links to (vap-wmv6).
func seedAlerts(ctx context.Context, st *store.Store) error {
	if err := st.RecordJobAlert(ctx, "Could not publish "+repo+" lab-7: seeded-push-rejected", repo, store.BeadThreadID("lab-7"), at.Add(-20*time.Minute)); err != nil {
		return err
	}
	return st.RecordAlert(ctx, "Watchdog could not publish to Gitea (seeded-alert)", at.Add(-15*time.Minute))
}
