package harnesses

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"time"
)

// WorkerMemoryLimit is the docker --memory cap for every worker container.
// OpenCode alone grows to 3-4 GB over a long session, so a 4 GB cap left no
// room for the builds and renders a worker runs and the kernel OOM-killed
// opencode mid-run (reported as "EOF"; vap-tilr).
const WorkerMemoryLimit = "8g"

// BuildOpenCodeConfig builds headless OPENCODE_CONFIG_CONTENT JSON for an
// OpenAI-compatible model endpoint, querying GET {baseURL}/models for context/output
// limits with fallback to 131072/16384.
func BuildOpenCodeConfig(modelID, baseURL, apiKey string) string {
	ctxLen, outLen := ResolveModelLimits(context.Background(), baseURL, apiKey, modelID)
	opts := map[string]any{"baseURL": strings.TrimRight(baseURL, "/")}
	if apiKey != "" {
		opts["apiKey"] = apiKey
	}
	cfg := map[string]any{
		"model": "fleet/" + modelID,
		"provider": map[string]any{
			"fleet": map[string]any{
				"npm":     "@ai-sdk/openai-compatible",
				"name":    "Local fleet",
				"options": opts,
				"models": map[string]any{
					modelID: map[string]any{
						"name":  modelID,
						"limit": map[string]int{"context": ctxLen, "output": outLen},
					},
				},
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

// RunCLI executes the containerized agent CLI, streaming output lines to onEvent
// so every emitted log line resets the idle-activity timer.
func (b DockerCLIBackend) RunCLI(ctx context.Context, spec RunSpec, onEvent func(Event)) (string, error) {
	bin := b.DockerBin
	if bin == "" {
		bin = "docker"
	}
	cmd := exec.CommandContext(ctx, bin, BuildWorkerDockerArgs(spec, false)...)
	cmd.Env = os.Environ()
	if (spec.Runtime == "claude-code" || spec.Runtime == "claude") && spec.BrokerURL != "" && spec.BrokerToken != "" {
		cmd.Env = append(cmd.Env,
			"ANTHROPIC_BASE_URL="+spec.BrokerURL,
			"ANTHROPIC_AUTH_TOKEN="+spec.BrokerToken,
		)
	}
	if (spec.Runtime == "opencode" || spec.Runtime == "") && b.ModelBaseURL != "" {
		modelID := spec.Model
		if modelID == "" {
			modelID = b.ModelID
		}
		if modelID == "" {
			modelID = "deep"
		}
		cmd.Env = append(cmd.Env, "OPENCODE_CONFIG_CONTENT="+BuildOpenCodeConfig(modelID, b.ModelBaseURL, b.ModelAPIKey))
	}

	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return "", fmt.Errorf("%w: stdout pipe: %v", ErrStartupEnv, err)
	}
	cmd.Stderr = cmd.Stdout
	forceRemoveContainer(bin, spec.WorkerName)
	if err := cmd.Start(); err != nil {
		return "", fmt.Errorf("%w: docker start: %v", ErrStartupEnv, err)
	}
	defer forceRemoveContainer(bin, spec.WorkerName)

	var lastLine string
	var tail []string
	sc := bufio.NewScanner(stdout)
	sc.Buffer(make([]byte, 0, 64*1024), 512*1024)
	seq := 0
	for sc.Scan() {
		line := sc.Text()
		lastLine = line
		tail = append(tail, line)
		if len(tail) > 20 {
			tail = tail[1:]
		}
		if onEvent != nil {
			for _, ev := range parseStreamJSONLine(line, &seq) {
				onEvent(ev)
			}
		}
	}
	if err := cmd.Wait(); err != nil {
		return strings.Join(tail, "\n"), workerExitError(err, bin, spec.WorkerName, strings.Join(tail, "\n"))
	}
	return lastLine, nil
}

// workerExitError wraps a worker's failure with the container's exit state.
// A memory-cgroup OOM kill is returned as ErrWorkerOOM so callers report it
// as running out of memory instead of a bare "EOF" or exit status.
func workerExitError(err error, dockerBin, workerName, logTail string) error {
	diag, oom := collectContainerDiagnostics(dockerBin, workerName, logTail)
	if oom {
		return fmt.Errorf("%w: the kernel killed the agent process at the container's %s memory limit (%v; %s)", ErrWorkerOOM, WorkerMemoryLimit, err, diag)
	}
	if diag != "" {
		return fmt.Errorf("%w (%s)", err, diag)
	}
	return err
}

// collectContainerDiagnostics inspects a failed worker container before teardown
// and combines its exit state with the bounded tail of its log output. oom is
// true when docker saw the container OOM-killed or, for a container that is
// still running, its memory cgroup recorded an OOM kill of a process inside it.
func collectContainerDiagnostics(dockerBin, workerName, logTail string) (diag string, oom bool) {
	var parts []string
	if workerName != "" && dockerBin != "" {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		out, err := exec.CommandContext(ctx, dockerBin, "inspect", "--format",
			"status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} err={{.State.Error}} finished={{.State.FinishedAt}}",
			workerName).CombinedOutput()
		if err != nil {
			// Never leave an exit unexplained: say that the state was unreadable.
			parts = append(parts, fmt.Sprintf("container state unavailable: %v %s", err, strings.TrimSpace(string(out))))
		} else {
			if s := strings.TrimSpace(string(out)); s != "" {
				parts = append(parts, "container: "+s)
				if reason := exitCodeReason(s); reason != "" {
					parts = append(parts, reason)
				}
				oom = strings.Contains(s, "oom=true")
				if strings.Contains(s, "status=running") {
					events, _ := exec.CommandContext(ctx, dockerBin, "exec", workerName, "cat", "/sys/fs/cgroup/memory.events").Output()
					if n := parseOOMKills(string(events)); n > 0 {
						oom = true
						parts = append(parts, fmt.Sprintf("memory cgroup oom_kill=%d", n))
					}
				}
			}
		}
	}
	if tail := strings.TrimSpace(logTail); tail != "" {
		if len(tail) > 500 {
			tail = tail[len(tail)-500:]
		}
		parts = append(parts, "log: "+tail)
	}
	return strings.Join(parts, "; "), oom
}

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

func forceRemoveContainer(dockerBin, name string) {
	if name == "" {
		return
	}
	rmCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_ = exec.CommandContext(rmCtx, dockerBin, "rm", "-f", name).Run()
}

// CleanupOrphanWorkers removes worker containers left over from prior runs.
// Workers are not started with --rm, so a crash of vapulad can leave stopped
// fleet-worker-* containers behind.
func CleanupOrphanWorkers(dockerBin string) {
	if dockerBin == "" {
		dockerBin = "docker"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	for _, prefix := range []string{"vapula-worker-", "fleet-worker-"} {
		out, err := exec.CommandContext(ctx, dockerBin, "ps", "-aq", "--filter", "name=^"+prefix).Output()
		if err != nil {
			continue
		}
		for _, id := range strings.Fields(string(out)) {
			_ = exec.CommandContext(ctx, dockerBin, "rm", "-f", id).Run()
		}
	}
}

// exitCodeReason explains a docker inspect state line's exit code in words.
func exitCodeReason(state string) string {
	if strings.Contains(state, "status=running") {
		return "the agent closed its stream while its container was still running"
	}
	switch {
	case strings.Contains(state, "exit=137"):
		return "the agent was killed with SIGKILL (exit 137: out of memory or killed from outside)"
	case strings.Contains(state, "exit=143"):
		return "the agent was stopped with SIGTERM (exit 143)"
	case strings.Contains(state, "exit=139"):
		return "the agent crashed with a segmentation fault (exit 139)"
	case strings.Contains(state, "exit=0 "):
		return "the agent process exited normally before finishing its turn"
	}
	return ""
}

// waitForClientExit waits up to d for the docker client to exit and returns
// its error, or nil when it is still running.
func waitForClientExit(waitCh chan error, d time.Duration) error {
	select {
	case err := <-waitCh:
		waitCh <- err // the deferred cleanup still receives it
		if err == nil {
			return errors.New("docker client exited 0")
		}
		return err
	case <-time.After(d):
		return nil
	}
}

// withClientExit adds the docker client's exit to a stream error.
func withClientExit(err, clientErr error) error {
	if clientErr == nil {
		return err
	}
	return fmt.Errorf("%w (docker client: %v)", err, clientErr)
}
