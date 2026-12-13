package main

import (
	"context"
	"time"

	"vapula.dev/vapula/internal/store"
)

// seedSubagent: a finished job whose agent handed work to a subagent. The
// events have the shape the ACP harness records for OpenCode (live job
// d-dcfac771ea3e): the subagent call, then the subagent's own calls, run in
// session "ses_child", with parentCallId naming the subagent call. Tools
// carry the ACP kind (think, search, edit), as the harness records them.
func seedSubagent(ctx context.Context, st *store.Store) error {
	const id = "d-seeded-subagent"
	if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "direct", Contact: "local", Repo: repo,
		Title: "Seeded subagent task", Instruction: "Seeded subagent task", State: "done",
		CreatedAt: at.Format(time.RFC3339), UpdatedAt: at.Format(time.RFC3339)}); err != nil {
		return err
	}
	call := func(callID, session, parent, tool, title, status string, args any, output string) map[string]any {
		ev := map[string]any{"id": "tc-" + callID + "-" + status, "type": "tool_call", "tool": tool, "title": title,
			"callId": callID, "messageId": session, "status": status, "args": args, "output": output}
		if parent != "" {
			ev["parentCallId"] = parent
		}
		return ev
	}
	const sub = "call-subagent"
	child := func(callID, tool, name string, args map[string]any, output string) []map[string]any {
		return []map[string]any{
			call(callID, "ses_child", sub, tool, "Explore the repository: "+name, "pending", map[string]any{}, ""),
			call(callID, "ses_child", sub, tool, "Explore the repository: "+name, "in_progress", args, ""),
			call(callID, "ses_child", sub, "", "", "completed", nil, output),
		}
	}
	events := []map[string]any{
		with(message("agent", "I'll hand the look around to a subagent."), "id", "sub-msg-1"),
		call(sub, "ses_parent", "", "think", "subagent", "pending", map[string]any{}, ""),
		call(sub, "ses_parent", "", "think", "subagent", "in_progress",
			map[string]any{"agent": "explore", "description": "Explore the repository", "prompt": "List the top-level files, grep README for test, and add a note."}, ""),
		call(sub, "ses_parent", "", "", "", "completed", nil, "The subagent is working in the background (sessionID: ses_child)."),
	}
	events = append(events, child("child-glob", "search", "glob", map[string]any{"path": "/workspace", "pattern": "*"}, "/workspace/calc/ops.py\n/workspace/README.md")...)
	events = append(events, child("child-grep", "search", "grep", map[string]any{"path": "/workspace/README.md", "pattern": "test"}, "README.md:3: run the tests")...)
	events = append(events, child("child-write", "edit", "write", map[string]any{"filePath": "/workspace/NOTES.md"}, "Wrote file successfully.")...)
	events = append(events, with(message("agent", "calc/ops.py defines add and sub."), "id", "sub-msg-2"))
	return addEvents(ctx, st, id, events...)
}
