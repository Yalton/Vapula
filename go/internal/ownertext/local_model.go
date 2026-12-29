package ownertext

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// LocalModel drafts summaries on the fleet's own model server, an
// OpenAI-compatible chat completions endpoint (config ModelBaseURL). It is
// never pointed at a paid provider.
type LocalModel struct {
	BaseURL string
	APIKey  string
	Model   string
	HTTP    *http.Client // nil: a client with a three-minute timeout
}

// maxDetailChars bounds the report sent to the model.
const maxDetailChars = 4000

const systemPrompt = `You write the first lines the owner of a software agent fleet reads about a job that stopped.
Write at most three short sentences in plain English, each under 25 words, as one paragraph:
1. what the job was for, 2. what happened, 3. what the owner must do, or "Nothing for you to do."
Never write ids, ticket or bead names, hashes, commit or pull request numbers, process numbers, commands, file names, paths, links, code or markdown.
Do not quote the report. Do not add anything the report does not say. Reply with the sentences only.`

// Write asks the model for a draft.
func (m LocalModel) Write(ctx context.Context, f Facts) (string, error) {
	base := strings.TrimRight(strings.TrimSpace(m.BaseURL), "/")
	if base == "" {
		return "", errors.New("no local model endpoint")
	}
	model := strings.TrimSpace(m.Model)
	if model == "" {
		model = "deep"
	}
	detail := f.Detail
	if len(detail) > maxDetailChars {
		detail = strings.ToValidUTF8(detail[:maxDetailChars], "") + " …"
	}
	instruction := f.Instruction
	if len(instruction) > 1200 {
		instruction = strings.ToValidUTF8(instruction[:1200], "") + " …"
	}
	user := fmt.Sprintf("Project: %s\nJob title: %s\nWhat the job was asked to do: %s\nState: %s\nReport:\n%s",
		f.Repo, f.Title, instruction, f.State, detail)
	body, err := json.Marshal(map[string]any{
		"model": model,
		"messages": []map[string]string{
			{"role": "system", "content": systemPrompt},
			{"role": "user", "content": user},
		},
		"temperature": 0.1,
		"max_tokens":  2000, // room for a reasoning model to think before it answers
	})
	if err != nil {
		return "", err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, base+"/chat/completions", bytes.NewReader(body))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	if k := strings.TrimSpace(m.APIKey); k != "" {
		req.Header.Set("Authorization", "Bearer "+k)
	}
	client := m.HTTP
	if client == nil {
		client = &http.Client{Timeout: 3 * time.Minute}
	}
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return "", fmt.Errorf("model server HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(msg)))
	}
	var out struct {
		Choices []struct {
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
		} `json:"choices"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&out); err != nil {
		return "", err
	}
	if len(out.Choices) == 0 {
		return "", errors.New("model server returned no answer")
	}
	return stripThinking(out.Choices[0].Message.Content), nil
}

// stripThinking drops a reasoning block some local models put before
// their answer.
func stripThinking(s string) string {
	if i := strings.LastIndex(s, "</think>"); i >= 0 {
		s = s[i+len("</think>"):]
	}
	return strings.TrimSpace(s)
}
