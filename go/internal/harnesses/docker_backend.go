package harnesses

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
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

// BuildHarnessDockerArgs builds hardened docker run arguments for spec.
func BuildHarnessDockerArgs(spec RunSpec) []string {
	image := spec.Image
	if image == "" {
		image = "fleet-worker:latest"
	}
	args := []string{
		"run", "--rm",
		"--name", spec.WorkerName,
		"--user", fmt.Sprintf("%d:%d", os.Getuid(), os.Getgid()),
		"--cap-drop=ALL",
		"--security-opt=no-new-privileges",
		"--memory=" + WorkerMemoryLimit,
		"--cpus=2",
		"--pids-limit=512",
		"--workdir", "/workspace",
		"--env", "HOME=/tmp",
		"--mount", fmt.Sprintf("type=bind,src=%s,dst=/workspace", spec.WorkspaceDir),
	}
	if spec.BrokerURL != "" {
		args = append(args, "--env", "VAPULA_BROKER_URL="+spec.BrokerURL)
	}
	if spec.BrokerToken != "" {
		args = append(args, "--env", "VAPULA_BROKER_TOKEN="+spec.BrokerToken)
	}
	if spec.Runtime == "opencode" || spec.Runtime == "" {
		// Pass OPENCODE_CONFIG_CONTENT via process env (-e without =value) so secrets never appear in argv.
		args = append(args,
			"-e", "OPENCODE_CONFIG_CONTENT",
			"--env", "OPENCODE_DISABLE_PROJECT_CONFIG=1",
			"--env", "OPENCODE_DISABLE_DEFAULT_PLUGINS=1",
			"--env", "OPENCODE_DISABLE_AUTOUPDATE=1",
		)
	}
	for k, v := range spec.Env {
		if k != "" && !strings.Contains(k, "=") {
			args = append(args, "--env", k+"="+v)
		}
	}
	args = append(args, image)
	switch spec.Runtime {
	case "antigravity":
		args = append(args, "agy", "--print-timeout", "0s", "--output-format", "stream-json", "-p", spec.Prompt)
	case "claude":
		args = append(args, "claude", "--output-format", "stream-json", "--verbose", "-p", spec.Prompt)
	default:
		args = append(args, "opencode", "run", "--format", "json", spec.Prompt)
	}
	return args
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
		diag := collectContainerDiagnostics(bin, spec.WorkerName, strings.Join(tail, "\n"))
		if diag != "" {
			return strings.Join(tail, "\n"), fmt.Errorf("%v (%s)", err, diag)
		}
		return strings.Join(tail, "\n"), fmt.Errorf("%v: %s", err, strings.Join(tail, " | "))
	}
	return lastLine, nil
}

// collectContainerDiagnostics inspects a failed worker container before teardown
// and combines its exit state with the bounded tail of its log output.
func collectContainerDiagnostics(dockerBin, workerName, logTail string) string {
	var parts []string
	if workerName != "" && dockerBin != "" {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		out, err := exec.CommandContext(ctx, dockerBin, "inspect", "--format",
			"status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} err={{.State.Error}}",
			workerName).CombinedOutput()
		if err == nil {
			if s := strings.TrimSpace(string(out)); s != "" {
				parts = append(parts, "container: "+s)
			}
		}
	}
	if tail := strings.TrimSpace(logTail); tail != "" {
		if len(tail) > 500 {
			tail = tail[len(tail)-500:]
		}
		parts = append(parts, "log: "+tail)
	}
	return strings.Join(parts, "; ")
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

// CleanupOrphanWorkers removes any leftover vapula-worker-* containers from prior runs.
func CleanupOrphanWorkers(dockerBin string) {
	if dockerBin == "" {
		dockerBin = "docker"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, dockerBin, "ps", "-aq", "--filter", "name=vapula-worker-").Output()
	if err != nil {
		return
	}
	for _, id := range strings.Fields(string(out)) {
		_ = exec.CommandContext(ctx, dockerBin, "rm", "-f", id).Run()
	}
}
