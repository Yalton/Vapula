package harnesses

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// WorkerMemoryLimit is the docker --memory cap for every worker container.
// OpenCode alone grows to 3-4 GB over a long session, so a 4 GB cap left no
// room for the builds and renders a worker runs and the kernel OOM-killed
// opencode mid-run (reported as "EOF"; vap-tilr).
const WorkerMemoryLimit = "8g"

// localPresencePenalty is sent with every request to the local model. With
// no penalty a quantised thinking model (qwen4-35b-a3b Q4_K_M on agentbox)
// fell into reasoning made of nothing but "/" chunks and went straight back
// into it after each cancel; Qwen recommends 1-1.5 against such loops
// (vap-8w9i). OpenCode passes a model's options into the request body.
const localPresencePenalty = 1.5

// BuildOpenCodeConfig builds headless OPENCODE_CONFIG_CONTENT JSON for an
// OpenAI-compatible model endpoint, querying GET {baseURL}/models for context/output
// limits with fallback to 131072/16384.
func BuildOpenCodeConfig(modelID, baseURL, apiKey string) string {
	ctxLen, outLen := ResolveModelLimits(context.Background(), baseURL, apiKey, modelID)
	opts := map[string]any{"baseURL": strings.TrimRight(baseURL, "/")}
	if apiKey != "" {
		opts["apiKey"] = apiKey
	}
	models := map[string]any{
		modelID: map[string]any{
			"name":    modelID,
			"limit":   map[string]int{"context": ctxLen, "output": outLen},
			"options": map[string]any{"presence_penalty": localPresencePenalty},
		},
	}
	cfg := map[string]any{
		"model": "fleet/" + modelID,
		"provider": map[string]any{
			"fleet": map[string]any{
				"npm":     "@ai-sdk/openai-compatible",
				"name":    "Local fleet",
				"options": opts,
				"models":  models,
			},
		},
		"permission": map[string]string{
			"read":               "allow",
			"edit":               "allow",
			"bash":               "allow",
			"doom_loop":          "deny",
			"external_directory": "deny",
		},
	}
	// OpenCode sends its title and summary requests to small_model; unset,
	// they go to the job's model (vap-3dfu).
	if small := strings.TrimSpace(os.Getenv("FLEET_OPENCODE_SMALL_MODEL")); small != "" && small != modelID {
		sctx, sout := ResolveModelLimits(context.Background(), baseURL, apiKey, small)
		models[small] = map[string]any{
			"name":  small,
			"limit": map[string]int{"context": sctx, "output": sout},
		}
		cfg["small_model"] = "fleet/" + small
	}
	raw, _ := json.Marshal(cfg)
	return string(raw)
}

// DockerCLIBackend runs a containerized coding-agent CLI (OpenCode, Claude, Antigravity)
// with non-root UID mapping, dropped Linux capabilities, and broker-only credentials.
type DockerCLIBackend struct {
	DockerBin    string
	ModelBaseURL string
	ModelID      string
	ModelAPIKey  string
}

// RunCLI runs the agent CLI inside the job's worker container, streaming
// output lines to onEvent so every line resets the idle-activity timer. A
// one-shot CLI ends its turn by exiting; when spec.AfterTurn returns a
// follow-up prompt, the CLI runs again in the same container (Claude Code
// with --continue, so it keeps its conversation).
func (b DockerCLIBackend) RunCLI(ctx context.Context, spec RunSpec, onEvent func(Event)) (string, error) {
	bin := dockerOrDefault(b.DockerBin)
	if err := EnsureWorkerContainer(ctx, bin, spec); err != nil {
		return "", err
	}
	env := os.Environ()
	var envNames []string
	if (spec.Runtime == "claude-code" || spec.Runtime == "claude") && spec.BrokerURL != "" && spec.BrokerToken != "" {
		env = append(env, "ANTHROPIC_BASE_URL="+spec.BrokerURL, "ANTHROPIC_AUTH_TOKEN="+spec.BrokerToken)
		envNames = append(envNames, "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN")
	}
	if err := PrepareControlDir(spec.ControlDir); err != nil {
		return "", err
	}
	defer reapWorkerProcesses(bin, spec.WorkerName)
	// Each turn is its own CLI process with files turn-<n>.*. Turns already
	// started (before vapulad last stopped) are not started again: the last
	// one is followed to its end, the earlier ones are replayed for events.
	turn := 0
	for agentRunExists(spec.ControlDir, spec.RunName, turn+1) {
		turn++
	}
	for t := 0; t < turn; t++ {
		replayTurn(agentRun{hostDir: spec.ControlDir, name: turnName(spec.RunName, t)}, onEvent)
	}
	prompt := spec.Prompt
	var last string
	for ; ; turn++ {
		run := agentRun{hostDir: spec.ControlDir, name: turnName(spec.RunName, turn)}
		if !run.started() {
			argv := BuildRuntimeCommand(spec.Runtime, spec.Model, prompt)
			if (turn > 0 || (spec.RunName != "" && !spec.FreshSession)) && (spec.Runtime == "claude-code" || spec.Runtime == "claude") {
				argv = append(argv, "--continue")
			}
			if err := startAgent(ctx, bin, spec.WorkerName, run, env, envNames, false, argv); err != nil {
				return "", err
			}
		}
		msg, err := b.followTurn(ctx, bin, spec.WorkerName, run, onEvent)
		if err != nil {
			return msg, err
		}
		last = msg
		if spec.AfterTurn == nil {
			return last, nil
		}
		next := spec.AfterTurn(ctx, onEvent)
		if next == "" || ctx.Err() != nil {
			return last, ctx.Err()
		}
		prompt = next
	}
}

// turnName names turn n's files; a later run's turns carry its name first.
func turnName(runName string, n int) string {
	if runName != "" {
		return fmt.Sprintf("%s-turn-%d", runName, n)
	}
	return fmt.Sprintf("turn-%d", n)
}

// agentRunExists reports whether turn n of the named run was ever started.
func agentRunExists(dir, runName string, n int) bool {
	return agentRun{hostDir: dir, name: turnName(runName, n)}.started()
}

// replayTurn re-emits a finished turn's events (their ids are stable, so
// events recorded before are not recorded twice).
func replayTurn(run agentRun, onEvent func(Event)) {
	if onEvent == nil {
		return
	}
	raw, _ := os.ReadFile(run.host("out"))
	seq := 0
	for _, line := range strings.Split(string(raw), "\n") {
		for _, ev := range parseStreamJSONLine(line, &seq) {
			ev.ID = prefixEventID(run.name, ev.ID)
			onEvent(ev)
		}
	}
}

func prefixEventID(run, id string) string {
	if id == "" {
		return ""
	}
	return run + "-" + id
}

// followTurn reads one CLI turn's output until the process exits.
func (b DockerCLIBackend) followTurn(ctx context.Context, bin, name string, run agentRun, onEvent func(Event)) (string, error) {
	stop := context.AfterFunc(ctx, func() { stopAgent(bin, name, run) })
	defer stop()
	out, err := newOutFollower(ctx, run, func() bool { return agentAlive(bin, name, run) })
	if err != nil {
		return "", err
	}
	defer out.Close()

	var lastLine, result string
	var tail []string
	sc := bufio.NewScanner(out)
	sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	seq := 0
	// The same degenerate-output rule as the ACP session (vap-39xd): text
	// that stops bringing anything new between tool calls ends the turn.
	var novelty noveltyGuard
	degenerate := false
	for !degenerate && sc.Scan() {
		line := sc.Text()
		lastLine = line
		if r, ok := streamResultText(line); ok {
			result = r
		}
		tail = append(tail, line)
		if len(tail) > 20 {
			tail = tail[1:]
		}
		for _, ev := range parseStreamJSONLine(line, &seq) {
			switch ev.Kind {
			case "acp_tool_call":
				novelty.toolCall()
			case "log":
				degenerate = novelty.text(ev.Text) || degenerate
			}
			if onEvent != nil {
				ev.ID = prefixEventID(run.name, ev.ID)
				onEvent(ev)
			}
		}
	}
	if ctx.Err() != nil {
		return lastLine, ctx.Err()
	}
	if degenerate {
		stopAgent(bin, name, run)
		return lastLine, fmt.Errorf("%w: %s", ErrModelDegenerate, novelty.reason())
	}
	code, known := waitForExit(run, 10*time.Second)
	if streamErr := sc.Err(); streamErr != nil || !known || code != 0 {
		logTail := strings.Join(tail, "\n")
		if e := run.errTail(1000); e != "" {
			logTail += "\nstderr: " + e
		}
		cause := errors.New("agent CLI failed")
		if streamErr != nil {
			cause = streamErr
		}
		return logTail, workerExitError(cause, agentExit{code: code, known: known}, bin, name, logTail, run.oomBaseline())
	}
	if result != "" {
		return result, nil
	}
	return lastLine, nil
}

// streamResultText is the answer text of a stream-json "result" event, the
// CLI's final message. A turn's last line is that whole event, so callers
// that read the final message (the review verdict, vap-wvlb) need its text.
// Claude Code writes {"type":"result","result":"<text>"}; Antigravity writes
// {"event":"result","result":{"response":"<text>"}} (vap-tbsm).
func streamResultText(line string) (string, bool) {
	trimmed := strings.TrimSpace(line)
	if !strings.HasPrefix(trimmed, "{") {
		return "", false
	}
	var msg struct {
		Type   string          `json:"type"`
		Event  string          `json:"event"`
		Result json.RawMessage `json:"result"`
	}
	if json.Unmarshal([]byte(trimmed), &msg) != nil || (msg.Type != "result" && msg.Event != "result") {
		return "", false
	}
	var text string
	if json.Unmarshal(msg.Result, &text) != nil {
		var agy struct {
			Response string `json:"response"`
		}
		if json.Unmarshal(msg.Result, &agy) != nil {
			return "", false
		}
		text = agy.Response
	}
	if strings.TrimSpace(text) == "" {
		return "", false
	}
	return text, true
}

// agentExit is an agent process's exit code, if it recorded one.
type agentExit struct {
	code  int
	known bool
}

func workerExitError(err error, exit agentExit, dockerBin, workerName, logTail string, oomBefore int) error {
	var parts []string
	if exit.known {
		parts = append(parts, execExitReason(exit.code))
	} else {
		parts = append(parts, "the agent recorded no exit code (its process is still running, or was killed with its wrapper)")
	}
	oom, endedItself := false, false
	if workerName != "" {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		out, ierr := exec.CommandContext(ctx, dockerOrDefault(dockerBin), "inspect", "--format",
			"status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} err={{.State.Error}} finished={{.State.FinishedAt}}",
			workerName).CombinedOutput()
		state := strings.TrimSpace(string(out))
		switch {
		case ierr != nil && strings.Contains(strings.ToLower(state), "no such"):
			// Docker keeps no record of who removed it; vapulad itself removes
			// only its own leftover workers at startup (vap-rv2y).
			parts = append(parts, "the worker container was removed while the job ran, by something else on the Docker host (a docker rm or prune, or a host restart)")
		case ierr != nil:
			// Never leave an exit unexplained: say that the state was unreadable.
			parts = append(parts, fmt.Sprintf("container state unavailable: %v %s", ierr, state))
		case strings.Contains(state, "status=running"):
			if n := oomKillCount(dockerBin, workerName) - oomBefore; n > 0 {
				oom = true
				parts = append(parts, fmt.Sprintf("memory cgroup oom_kill +%d during this run", n))
			}
			// Not a signal, nor a command that could not start.
			endedItself = !oom && exit.known && exit.code > 0 && exit.code < 126
		default:
			parts = append(parts, "the worker container itself stopped: "+state)
			oom = strings.Contains(state, "oom=true")
		}
	}
	if tail := strings.TrimSpace(logTail); tail != "" {
		if len(tail) > 500 {
			tail = tail[len(tail)-500:]
		}
		parts = append(parts, "log: "+tail)
	}
	diag := strings.Join(parts, "; ")
	if oom {
		return fmt.Errorf("%w: the kernel killed a process at the container's %s memory limit (%v; %s)", ErrWorkerOOM, WorkerMemoryLimit, err, diag)
	}
	if endedItself {
		return selfExit{fmt.Errorf("%w (%s)", err, diag)}
	}
	return fmt.Errorf("%w (%s)", err, diag)
}

// selfExit marks the error of an agent that ended by itself while its
// container kept running, with memory not the cause.
type selfExit struct{ error }

func (e selfExit) Unwrap() error { return e.error }

// parseOOMKills reads the oom_kill counter from a cgroup v2 memory.events file.
func parseOOMKills(memoryEvents string) int {
	for _, line := range strings.Split(memoryEvents, "\n") {
		f := strings.Fields(line)
		if len(f) == 2 && f[0] == "oom_kill" {
			n, _ := strconv.Atoi(f[1])
			return n
		}
	}
	return 0
}

// parseStreamJSONLine decodes Claude/Antigravity NDJSON stream-json events into
// structured worker events so tool calls and text stream live to the UI.
func parseStreamJSONLine(line string, seq *int) []Event {
	trimmed := strings.TrimSpace(line)
	if trimmed == "" {
		return nil
	}
	now := time.Now()
	if !strings.HasPrefix(trimmed, "{") {
		*seq++
		return []Event{{ID: fmt.Sprintf("log-%d", *seq), Kind: "log", Text: line, Timestamp: now}}
	}
	var msg struct {
		Type       string `json:"type"`
		Event      string `json:"event"`
		Result     string `json:"result"`
		StepUpdate *struct {
			StepIndex int    `json:"step_index"`
			State     string `json:"state"`
			StepType  string `json:"step_type"`
			ToolName  string `json:"tool_name"`
			ToolInfo  *struct {
				Name       string          `json:"name"`
				Parameters json.RawMessage `json:"parameters"`
			} `json:"tool_info"`
		} `json:"step_update"`
		Message struct {
			Content []struct {
				Type      string          `json:"type"`
				ID        string          `json:"id"`
				Name      string          `json:"name"`
				Text      string          `json:"text"`
				Input     json.RawMessage `json:"input"`
				ToolUseID string          `json:"tool_use_id"`
				Content   any             `json:"content"`
			} `json:"content"`
		} `json:"message"`
	}
	if err := json.Unmarshal([]byte(trimmed), &msg); err != nil || (msg.Type == "" && msg.Event == "") {
		*seq++
		return []Event{{ID: fmt.Sprintf("log-%d", *seq), Kind: "log", Text: line, Timestamp: now}}
	}
	if msg.Event == "step_update" && msg.StepUpdate != nil {
		su := msg.StepUpdate
		if su.StepType == "tool" {
			*seq++
			status := "running"
			if strings.EqualFold(su.State, "DONE") {
				status = "completed"
			}
			tool := su.ToolName
			var params string
			if su.ToolInfo != nil {
				if tool == "" {
					tool = su.ToolInfo.Name
				}
				params = string(su.ToolInfo.Parameters)
				if len(params) > 300 {
					params = params[:300] + "…"
				}
			}
			id := fmt.Sprintf("step-%d-%s", su.StepIndex, status)
			payload, _ := json.Marshal(map[string]any{
				"id":        id,
				"type":      "tool_call",
				"tool":      tool,
				"title":     tool,
				"status":    status,
				"input":     params,
				"timestamp": now.UTC().UnixMilli(),
			})
			return []Event{{ID: id, Kind: "acp_tool_call", Text: string(payload), Timestamp: now}}
		}
		return []Event{{ID: "", Kind: "acp_thought", Timestamp: now}}
	}
	var out []Event
	switch msg.Type {
	case "assistant":
		for _, blk := range msg.Message.Content {
			switch blk.Type {
			case "text":
				if t := strings.TrimSpace(blk.Text); t != "" {
					*seq++
					out = append(out, Event{ID: fmt.Sprintf("log-%d", *seq), Kind: "log", Text: t, Timestamp: now})
				}
			case "tool_use":
				*seq++
				id := blk.ID
				if id == "" {
					id = fmt.Sprintf("tc-%d", *seq)
				}
				payload, _ := json.Marshal(map[string]any{
					"id":        id,
					"type":      "tool_call",
					"tool":      blk.Name,
					"title":     blk.Name,
					"status":    "running",
					"input":     string(blk.Input),
					"timestamp": now.UTC().UnixMilli(),
				})
				out = append(out, Event{ID: id, Kind: "acp_tool_call", Text: string(payload), Timestamp: now})
			}
		}
	case "user":
		for _, blk := range msg.Message.Content {
			if blk.Type != "tool_result" {
				continue
			}
			*seq++
			id := blk.ToolUseID
			if id == "" {
				id = fmt.Sprintf("tr-%d", *seq)
			}
			outStr := fmt.Sprintf("%v", blk.Content)
			if len(outStr) > 600 {
				outStr = outStr[:600] + "…"
			}
			payload, _ := json.Marshal(map[string]any{
				"id":        id + "-done",
				"type":      "tool_call",
				"tool":      "tool_result",
				"status":    "completed",
				"output":    outStr,
				"timestamp": now.UTC().UnixMilli(),
			})
			out = append(out, Event{ID: id + "-done", Kind: "acp_tool_call", Text: string(payload), Timestamp: now})
		}
	case "result":
		if t := strings.TrimSpace(msg.Result); t != "" {
			*seq++
			out = append(out, Event{ID: fmt.Sprintf("log-%d", *seq), Kind: "log", Text: t, Timestamp: now})
		}
	default:
		// Keep activity timer alive for system/init/heartbeat events without flooding UI.
		out = append(out, Event{ID: "", Kind: "acp_thought", Timestamp: now})
	}
	return out
}

// removeClientTimeout bounds one docker rm -f client; removeWait bounds how
// long a worker start waits for a leftover container's name to come free.
var (
	removeClientTimeout = 5 * time.Second
	removeWait          = 60 * time.Second
)

func forceRemoveContainer(dockerBin, name string) {
	if name == "" {
		return
	}
	rmCtx, cancel := context.WithTimeout(context.Background(), removeClientTimeout)
	defer cancel()
	_ = exec.CommandContext(rmCtx, dockerBin, "rm", "-f", name).Run()
}

// CleanupOrphanWorkers removes worker containers left over from this
// vapulad's prior runs, except those named in keep (workers being reattached
// after a restart). Workers are not started with --rm, so they outlive
// vapulad. A worker is this vapulad's when the job directory it mounts at
// /workspace is under jobsDir: another vapulad on the same Docker host (a
// second install, a test or scratch instance) has its own jobs directory, and
// its live workers are left alone (vap-rv2y).
func CleanupOrphanWorkers(dockerBin, jobsDir string, keep ...string) {
	dockerBin = dockerOrDefault(dockerBin)
	if jobsDir == "" {
		return
	}
	spare := map[string]bool{}
	for _, k := range keep {
		spare[k] = true
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	for _, prefix := range []string{"vapula-worker-", "fleet-worker-"} {
		out, err := exec.CommandContext(ctx, dockerBin, "ps", "-a", "--format", "{{.Names}}", "--filter", "name=^"+prefix).Output()
		if err != nil {
			continue
		}
		for _, name := range strings.Fields(string(out)) {
			if spare[name] || !workerUnder(ctx, dockerBin, name, jobsDir) {
				continue
			}
			_ = exec.CommandContext(ctx, dockerBin, "rm", "-f", name).Run()
		}
	}
}

// workerUnder reports whether container name mounts a directory under
// jobsDir at /workspace.
func workerUnder(ctx context.Context, dockerBin, name, jobsDir string) bool {
	out, err := exec.CommandContext(ctx, dockerBin, "inspect", "--format",
		`{{range .Mounts}}{{if eq .Destination "/workspace"}}{{.Source}}{{end}}{{end}}`, name).Output()
	if err != nil {
		return false
	}
	src := strings.TrimSpace(string(out))
	if src == "" {
		return false
	}
	rel, err := filepath.Rel(filepath.Clean(jobsDir), filepath.Clean(src))
	return err == nil && rel != "." && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}
