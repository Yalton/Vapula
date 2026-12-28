package projects

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os/exec"
	"regexp"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

// BreakdownBead mirrors controller/vapula-ui/src/api.ts BreakdownBead.
type BreakdownBead struct {
	Key         string   `json:"key"`
	Title       string   `json:"title"`
	Description string   `json:"description"`
	Acceptance  string   `json:"acceptance"`
	Priority    int      `json:"priority"`
	DependsOn   []string `json:"depends_on"`
}

// BreakdownEpic mirrors controller/vapula-ui/src/api.ts BreakdownEpic.
type BreakdownEpic struct {
	Key         string          `json:"key"`
	Title       string          `json:"title"`
	Description string          `json:"description"`
	Children    []BreakdownBead `json:"children"`
}

// Breakdown mirrors controller/vapula-ui/src/api.ts Breakdown.
type Breakdown struct {
	Summary   string          `json:"summary"`
	Questions []string        `json:"questions"`
	Epics     []BreakdownEpic `json:"epics"`
}

// PlanningMessage mirrors controller/vapula-ui/src/api.ts PlanningMessage.
type PlanningMessage struct {
	Role      string   `json:"role"`
	Text      string   `json:"text,omitempty"`
	Turn      int      `json:"turn,omitempty"`
	At        string   `json:"at"`
	Summary   string   `json:"summary,omitempty"`
	Questions []string `json:"questions,omitempty"`
	Note      string   `json:"note,omitempty"`
}

// PlanningChat mirrors controller/vapula-ui/src/api.ts PlanningChat.
type PlanningChat struct {
	ThreadID string            `json:"thread_id"`
	State    string            `json:"state"`
	Reason   string            `json:"reason"`
	ResumeAt string            `json:"resume_at"`
	Messages []PlanningMessage `json:"messages"`
}

const plannerSystemPrompt = `You are a software project planner for Vapula.
Break the owner's spec or concept into concrete epics and standalone child tasks (beads) that coding agents can execute one per PR.
Return ONLY valid JSON matching this exact schema (no prose outside JSON):
{
  "summary": "short 1-2 sentence plan summary",
  "questions": ["optional clarifying question if any"],
  "epics": [
    {
      "key": "epic-1",
      "title": "Short epic title",
      "description": "What the epic delivers",
      "children": [
        {
          "key": "task-1",
          "title": "Short imperative task title",
          "description": "What to change and which files/modules to touch",
          "acceptance": "Exact test command or verification proof",
          "priority": 1,
          "depends_on": []
        }
      ]
    }
  ]
}
Keep each task small enough for one focused PR. Use depends_on keys only when order truly matters.
IMPORTANT: If there is a repository scaffolding/setup task (creating package.json, go.mod, .fleet.json, etc.), every later epic's initial task(s) MUST include that setup task's key in depends_on so feature tasks never start against an empty repository.`

var reThinkBlock = regexp.MustCompile(`(?s)<think>.*?</think>`)

// ParseBreakdownJSON extracts and validates a Breakdown JSON object from LLM output.
func ParseBreakdownJSON(raw string) (*Breakdown, error) {
	cleaned := strings.TrimSpace(reThinkBlock.ReplaceAllString(raw, ""))
	if idx := strings.Index(cleaned, "{"); idx >= 0 {
		cleaned = cleaned[idx:]
	}
	if end := strings.LastIndex(cleaned, "}"); end >= 0 {
		cleaned = cleaned[:end+1]
	}
	var bd Breakdown
	if err := json.Unmarshal([]byte(cleaned), &bd); err != nil {
		return nil, fmt.Errorf("parse planner JSON: %w", err)
	}
	if bd.Questions == nil {
		bd.Questions = []string{}
	}
	if len(bd.Epics) == 0 {
		return nil, fmt.Errorf("planner returned zero epics")
	}
	for i := range bd.Epics {
		if bd.Epics[i].Key == "" {
			bd.Epics[i].Key = fmt.Sprintf("epic-%d", i+1)
		}
		if bd.Epics[i].Children == nil {
			bd.Epics[i].Children = []BreakdownBead{}
		}
		for j := range bd.Epics[i].Children {
			c := &bd.Epics[i].Children[j]
			if c.Key == "" {
				c.Key = fmt.Sprintf("%s-task-%d", bd.Epics[i].Key, j+1)
			}
			if c.DependsOn == nil {
				c.DependsOn = []string{}
			}
		}
	}
	return &bd, nil
}

// PlanBreakdown calls an OpenAI-compatible chat completions endpoint to turn a
// project spec/concept and conversation history into a structured Breakdown.
func PlanBreakdown(
	ctx context.Context,
	baseURL, apiKey, model, repo, kind, brief string,
	history []PlanningMessage,
) (*Breakdown, error) {
	base := strings.TrimRight(strings.TrimSpace(baseURL), "/")
	if base == "" {
		return nil, fmt.Errorf("model base URL not configured")
	}
	if strings.TrimSpace(model) == "" {
		model = "deep"
	}
	msgs := []map[string]string{
		{"role": "system", "content": plannerSystemPrompt},
		{"role": "user", "content": fmt.Sprintf("Repository: %s\nKind: %s\n\n%s", repo, kind, brief)},
	}
	for _, m := range history {
		if m.Role == "owner" && strings.TrimSpace(m.Text) != "" && m.Text != brief {
			msgs = append(msgs, map[string]string{"role": "user", "content": m.Text})
		} else if m.Role == "planner" && m.Summary != "" {
			msgs = append(msgs, map[string]string{"role": "assistant", "content": m.Summary})
		}
	}
	body, err := json.Marshal(map[string]any{
		"model":       model,
		"messages":    msgs,
		"temperature": 0.2,
	})
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, base+"/chat/completions", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	if strings.TrimSpace(apiKey) != "" {
		req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(apiKey))
	}
	resp, err := (&http.Client{Timeout: 3 * time.Minute}).Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
		return nil, fmt.Errorf("planner HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(msg)))
	}
	var out struct {
		Choices []struct {
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
		} `json:"choices"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, err
	}
	if len(out.Choices) == 0 {
		return nil, fmt.Errorf("planner returned empty choices")
	}
	return ParseBreakdownJSON(out.Choices[0].Message.Content)
}

// ApproveBeads removes the plan:pending label from materialized project beads.
func ApproveBeads(ctx context.Context, beadsDir string, beadIDs []string) error {
	if beadsDir == "" {
		return nil
	}
	for _, id := range beadIDs {
		if strings.TrimSpace(id) == "" {
			continue
		}
		cmd := exec.CommandContext(ctx, adapters.ResolveBDBinary(), "label", "remove", id, "plan:pending")
		cmd.Dir = beadsDir
		_ = cmd.Run()
	}
	return nil
}
