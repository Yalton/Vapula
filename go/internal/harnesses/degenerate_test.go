package harnesses

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"
)

// feed streams text to g in chunks of n characters and reports whether it
// tripped.
func feed(g *noveltyGuard, text string, n int) bool {
	tripped := false
	for len(text) > 0 {
		k := min(n, len(text))
		if g.text(text[:k]) {
			tripped = true
		}
		text = text[k:]
	}
	return tripped
}

func TestNoveltyGuardTripsOnTextThatRepeatsItself(t *testing.T) {
	for name, text := range map[string]string{
		"sentence":  strings.Repeat("I need to check the file first. ", 600),
		"paragraph": strings.Repeat("Let me re-read the task. It says to fix the parser bug. I will look at parser.go now. ", 250),
		"slashes":   strings.Repeat("/ // ///// ", 3000),
	} {
		var g noveltyGuard
		if !feed(&g, text, 7) {
			t.Errorf("%s: not tripped", name)
			continue
		}
		if !strings.Contains(g.reason(), "no tool call") {
			t.Errorf("%s: reason %q", name, g.reason())
		}
	}
}

// Normal output, however long, never trips: this package's own source, a
// long generated JSON list and a markdown table stand in for what a model
// writes between tool calls.
func TestNoveltyGuardLeavesNormalOutputAlone(t *testing.T) {
	src, err := os.ReadFile("acp_client.go")
	if err != nil {
		t.Fatal(err)
	}
	var list, table strings.Builder
	for i := 0; i < 600; i++ {
		fmt.Fprintf(&list, "  {\"id\": %d, \"name\": \"item%d\", \"enabled\": true},\n", i, i)
		fmt.Fprintf(&table, "| row %d | value %d | ok |\n", i, i*7)
	}
	for name, text := range map[string]string{"go source": string(src), "json list": list.String(), "table": table.String()} {
		var g noveltyGuard
		if feed(&g, text, 5) {
			t.Errorf("%s tripped the guard: %s", name, g.reason())
		}
	}
}

// A model that acts between its repeats is not stuck: each tool call starts
// the window over.
func TestNoveltyGuardStartsOverAtEachToolCall(t *testing.T) {
	var g noveltyGuard
	chunk := strings.Repeat("I need to check the file first. ", 200) // under the window
	for i := 0; i < 20; i++ {
		if feed(&g, chunk, 9) {
			t.Fatalf("tripped after %d tool calls", i)
		}
		g.toolCall()
	}
}

// A loop of different chunks (which the identical-chunk rule never sees) is
// caught by the novelty rule: the first time a fresh session takes over, the
// second time the run ends as degenerate output (vap-39xd).
func TestACPSessionStopsALoopOfDifferentChunks(t *testing.T) {
	words := strings.Fields("I should check the parser file before I change anything in it .")
	for i := range words {
		words[i] += " "
	}
	f, events, err := runLoopingSession(t, []fakeTurn{{chunks: []string{"Thinking. "}, loops: true, cycle: words}}, time.Hour)
	if !errors.Is(err, ErrModelDegenerate) {
		t.Fatalf("err = %v, want ErrModelDegenerate", err)
	}
	if f.news != 2 {
		t.Fatalf("session/new = %d, want 2 (one fresh session, then the stop)", f.news)
	}
	if got := count(events, "model_retry"); got != 1 {
		t.Fatalf("model_retry events = %d, want 1", got)
	}
	if !strings.Contains(err.Error(), "no tool call") {
		t.Fatalf("err = %v, want the novelty reason", err)
	}
}

// A Claude Code or Antigravity turn (stream-json, one text block per
// message) whose text keeps repeating with no tool call is stopped as
// degenerate output; one with tool calls between its messages is not.
func TestStreamJSONTurnStopsOnDegenerateText(t *testing.T) {
	dir := t.TempDir()
	docker := dir + "/docker"
	calls := dir + "/docker.calls"
	if err := os.WriteFile(docker, []byte("#!/bin/sh\necho \"$*\" >> "+calls+"\nexit 0\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	msg := `{"type":"assistant","message":{"content":[{"type":"text","text":"I need to check the parser file before I change it. "}]}}`
	tool := `{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t","name":"Read","input":{}}]}}`
	for name, tc := range map[string]struct {
		lines      []string
		degenerate bool
	}{
		"looping": {lines: repeat(msg, 400), degenerate: true},
		"with tools": {lines: func() []string {
			var out []string
			for i := 0; i < 400; i++ {
				out = append(out, msg)
				if i%50 == 49 {
					out = append(out, tool)
				}
			}
			return out
		}()},
	} {
		run := agentRun{hostDir: dir, name: "turn-" + strings.ReplaceAll(name, " ", "-")}
		if err := os.WriteFile(run.host("out"), []byte(strings.Join(tc.lines, "\n")+"\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		if !tc.degenerate {
			if err := os.WriteFile(run.host("exit"), []byte("0\n"), 0o644); err != nil {
				t.Fatal(err)
			}
		}
		_ = os.Remove(calls)
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		_, err := DockerCLIBackend{DockerBin: docker}.followTurn(ctx, docker, "fleet-worker-test", run, nil)
		cancel()
		if got := errors.Is(err, ErrModelDegenerate); got != tc.degenerate {
			t.Errorf("%s: err = %v, degenerate %v want %v", name, err, got, tc.degenerate)
		}
		if tc.degenerate {
			if raw, _ := os.ReadFile(calls); !strings.Contains(string(raw), "exec") {
				t.Errorf("%s: the agent was not stopped (docker calls: %q)", name, raw)
			}
			if got := failedRunResult(err).Outcome; got != OutcomeModelDegenerate {
				t.Errorf("%s: outcome %s", name, got)
			}
		}
	}
}
